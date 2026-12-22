"""FastAPI 主入口 (F7).

Pi 是服务器,浏览器只是显示端。提供 REST API + WebSocket 预览,
并托管打包后的 React 前端静态文件。
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import time
from datetime import datetime
from pathlib import Path

import os
import tempfile

import cv2
from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

import autofocus
import beat
import wellgrid
from align import AlignError, Aligner
from camera import CameraController, _log
from platefind import FORMATS as PLATE_FORMATS, PlateFinder
from scan import ScanError, Shooter
from image_store import BASE_DIR, ImageStore
from plate_detector import PlateDetector
from scheduler import Scheduler
from stage import StageController, StageError

app = FastAPI(title="PlateScope")

# 开发期前端跑在 Vite (5173),允许跨域;生产时前端由本服务静态托管,同源无需 CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    # 跨域 (Electron 渲染层) 读得到相机类型 / 拍摄信息 / 曝光参数
    expose_headers=["X-Camera", "X-Shot", "X-Capture"],
)

camera = CameraController()
detector = PlateDetector()
store = ImageStore()
scheduler = Scheduler(camera, store)
stage = StageController()
aligner = Aligner(camera, stage)
finder = PlateFinder(aligner)
shooter = Shooter(camera, stage, aligner)

# 曝光设置存在 Pi 上,服务重启后照旧 (定时拍摄跨天跑,中途重启不能悄悄变回自动曝光)
EXPOSURE_FILE = Path(BASE_DIR) / "camera_exposure.json"


def _load_exposure() -> None:
    try:
        if EXPOSURE_FILE.exists():
            camera.set_exposure(json.loads(EXPOSURE_FILE.read_text(encoding="utf-8")))
            _log(f"[camera] exposure settings loaded: {camera.exposure}")
    except Exception as e:  # noqa: BLE001 —— 设置文件坏了不能让服务起不来
        _log(f"[camera] exposure settings not loaded ({e!r}), using auto")


def _save_exposure(settings: dict) -> None:
    EXPOSURE_FILE.parent.mkdir(parents=True, exist_ok=True)
    EXPOSURE_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")


_load_exposure()

# 实时预览参数。PREVIEW_FPS 设得很高 = 实际不限速,跑多快取决于相机/编码/网络。
PREVIEW_FPS = 120
PREVIEW_QUALITY = 65


def _encode_jpeg(image, quality: int = 90) -> bytes:
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise HTTPException(500, "JPEG 编码失败")
    return buf.tobytes()


# ── REST API ──


@app.get("/api/status")
async def status():
    """系统状态:相机类型 + 运行中的定时任务。"""
    return {
        "camera": "mock" if camera.is_mock else "picamera2",
        "exposure": camera.exposure,
        "jobs": scheduler.list_jobs(),
        "time": datetime.now().isoformat(),
    }


@app.get("/api/capture")
async def capture_now():
    """手动触发拍照 — 只缓存到内存/tmp,不写正式目录。

    拍照和孔位检测都很重 (全分辨率 + HoughCircles),必须放到线程里跑,
    否则会阻塞事件循环,让整个服务器 (包括本请求的响应) 卡死。
    """
    t0 = time.perf_counter()
    image = await asyncio.to_thread(camera.capture_array)
    t1 = time.perf_counter()
    wells = await asyncio.to_thread(detector.detect_wells, image)
    t2 = time.perf_counter()
    store.buffer_frame(image, meta={"wells": len(wells), "camera": camera.kind})
    store.latest_wells = wells  # 缓存检测结果,标注时直接复用,不重复检测
    _log(f"[capture] grab={t1 - t0:.2f}s detect={t2 - t1:.2f}s wells={len(wells)}")
    return {
        "wells": wells,
        "total": len(wells),
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/api/wells")
async def get_wells():
    """获取当前帧的所有孔位 (基于一次新拍摄)。"""
    image = await asyncio.to_thread(camera.capture_array)
    store.buffer_frame(image, meta={"camera": camera.kind})
    wells = await asyncio.to_thread(detector.detect_wells, image)
    return {"wells": wells, "total": len(wells)}


@app.get("/api/plate/image")
async def get_plate_image(annotate: bool = False, fresh: bool = False, full: bool = False,
                          buffer: bool = True):
    """获取当前全板图像。

    默认复用最近一次 /api/capture 缓存的帧 (不重新拍摄),这样点一次「拍摄」
    只拍一张,而且显示的就是刚分析过的那一帧。fresh=True 时强制重新拍摄。
    full=True:新拍一张 12MP (临时切相机模式;也用于 12MP 切换的压力测试),不进缓存。
    buffer=False:新拍的帧不进缓存 —— 看门狗探测、定时拍摄用,免得覆盖用户刚拍、
    还没保存的那一帧 (手动保存读的是缓存帧)。
    """
    kind = camera.kind
    capture = None   # 新拍的帧才有自己的曝光参数
    if full:
        image = await asyncio.to_thread(camera.capture_full)
        capture = camera.last_capture
    elif fresh or store.latest_frame is None:
        image = await asyncio.to_thread(camera.capture_array)
        capture = camera.last_capture
        if buffer:
            store.buffer_frame(image, meta={"camera": kind})
    else:
        image = store.latest_frame
        kind = store.latest_meta.get("camera", kind)
    if annotate and not full:  # 缓存的孔位属于缓存帧,和 12MP 新帧对不上
        # 复用 /api/capture 已检测好的孔位,避免对同一帧重复跑 HoughCircles;
        # 没进缓存的新帧 (buffer=False) 不能用缓存帧的孔位
        wells = store.latest_wells if image is store.latest_frame else None
        if wells is None:
            wells = await asyncio.to_thread(detector.detect_wells, image)
        image = await asyncio.to_thread(detector.annotate, image, wells)
    jpeg = await asyncio.to_thread(_encode_jpeg, image)
    # X-Camera: 让 timelapse / 看门狗分辨这帧是不是真相机拍的 (mock = 假数据)
    headers = {"X-Camera": kind}
    if capture:  # X-Capture: 这一帧的曝光时间、增益、白平衡增益等 (JSON)
        headers["X-Capture"] = json.dumps(capture, separators=(",", ":"))
    return Response(content=jpeg, media_type="image/jpeg", headers=headers)


@app.get("/api/plate/raw")
async def get_plate_raw():
    """拍一张 12MP 原始 Bayer 数据 (DNG,不经 ISP 的降噪/锐化/色彩处理),供定量比较。

    曝光按当前设置 (固定曝光时用固定值)。这台 Pi 的 picamera2 不支持 DNG 时返回 501。
    """
    _require_real_camera()
    fd, path = tempfile.mkstemp(suffix=".dng")
    os.close(fd)
    try:
        try:
            capture = await asyncio.to_thread(camera.capture_raw_dng, path)
        except (ImportError, AttributeError, NotImplementedError) as e:
            raise HTTPException(501, f"raw (DNG) capture not supported on this camera: {e!r}")
        except Exception as e:  # noqa: BLE001 —— 例如 DNG 写入不支持这种原始格式;相机已切回常驻配置
            _log(f"[camera] raw capture failed: {e!r}")
            raise HTTPException(500, f"raw (DNG) capture failed: {e!r}")
        data = Path(path).read_bytes()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    name = datetime.now().strftime("raw_%Y-%m-%d_%H-%M-%S.dng")
    return Response(content=data, media_type="image/x-adobe-dng", headers={
        "X-Camera": camera.kind,
        "X-Capture": json.dumps(capture, separators=(",", ":")),
        "Content-Disposition": f'attachment; filename="{name}"',
    })


# ── 曝光 / 白平衡 ──


@app.get("/api/camera/exposure")
async def get_exposure():
    """当前曝光设置 + 最近一次静帧实际用的曝光参数。"""
    return {"settings": camera.exposure, "last_capture": camera.last_capture}


@app.post("/api/camera/exposure")
async def set_exposure(settings: dict = Body(...)):
    """设置曝光。body (JSON):
      {"mode": "auto"} —— 自动曝光和白平衡 (默认);
      {"mode": "fixed", "exposure_us": 20000, "gain": 1.0, "colour_gains": [2.1, 1.7]}
        —— 固定曝光;colour_gains 省略或 null = 白平衡仍自动;
      可选 "exposure_multiple_us": 1000 —— 曝光取它的整数倍 (等于 LED 板帧周期时没有卷帘条纹);
      可选 "denoise": "auto"|"off"|"fast"|"high_quality", "sharpness": 0..16 (1 = 默认,null = 默认)。
    设置存在 Pi 上,重启后仍然有效。
    """
    try:
        s = await asyncio.to_thread(camera.set_exposure, settings)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _save_exposure(s)
    _log(f"[camera] exposure set: {s}")
    return {"settings": s}


@app.post("/api/camera/exposure/lock")
async def lock_exposure_now(exposure_multiple_us: int | None = None):
    """用自动曝光/白平衡对当前画面测一次光 (拍一张 12MP),然后把测到的值固定下来。

    开始延时拍摄前,把灯和板子放好、调到要拍的位置,点一次即可。降噪/锐化设置不变。
    """
    _require_real_camera()
    try:
        s = await asyncio.to_thread(camera.meter_and_lock, exposure_multiple_us)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _save_exposure(s)
    _log(f"[camera] exposure locked: {s}")
    return {"settings": s, "last_capture": camera.last_capture}


@app.get("/api/well/{label}/image")
async def get_well_image(label: str):
    """获取指定孔的裁剪放大图。优先用缓存帧,避免重复拍摄。"""
    image = store.latest_frame
    if image is None:
        image = await asyncio.to_thread(camera.capture_array)
        store.buffer_frame(image, meta={"camera": camera.kind})
    wells = await asyncio.to_thread(detector.detect_wells, image)
    well = next((w for w in wells if w["label"] == label.upper()), None)
    if not well:
        raise HTTPException(404, f"Well {label} not found")
    crop = detector.crop_well(image, well)
    jpeg = await asyncio.to_thread(_encode_jpeg, crop)
    return Response(content=jpeg, media_type="image/jpeg")


@app.get("/api/frame/latest")
async def get_latest_frame():
    """返回最近一次拍摄缓存的原始帧 (全质量, 不重新拍摄)。

    供前端保存到用户的 PC —— 保存的正是刚分析过的那一帧。X-Camera 是拍这帧时的相机类型
    (mock = 真相机没起来时的合成图,前端拒存)。
    """
    if store.latest_frame is None:
        raise HTTPException(404, "没有缓存帧,请先 /api/capture")
    kind = store.latest_meta.get("camera", "unknown")
    return Response(content=_encode_jpeg(store.latest_frame, 95), media_type="image/jpeg",
                    headers={"X-Camera": kind})


@app.get("/api/crop")
async def crop_region(cx: float, cy: float, r: float):
    """按归一化坐标裁剪缓存帧 (供手动网格的单孔放大)。

    cx, cy 是相对整图宽/高的比例 (0..1);r 是相对宽度的比例。
    """
    image = store.latest_frame
    if image is None:
        raise HTTPException(404, "没有缓存帧,请先拍摄")
    h, w = image.shape[:2]
    px, py = int(cx * w), int(cy * h)
    pr = max(1, int(r * w))
    x1, y1 = max(0, px - pr), max(0, py - pr)
    x2, y2 = min(w, px + pr), min(h, py + pr)
    if x2 <= x1 or y2 <= y1:
        raise HTTPException(400, "裁剪区域为空")
    crop = image[y1:y2, x1:x2]
    jpeg = await asyncio.to_thread(_encode_jpeg, crop)
    return Response(content=jpeg, media_type="image/jpeg")


@app.get("/api/well/snapshot")
async def well_snapshot(cx: float, cy: float, r: float):
    """拍一张全分辨率静帧并裁剪该孔 (分支 B:最高清晰度,较慢 ~1-2s/张)。"""
    image = await asyncio.to_thread(camera.capture_array)  # 全分辨率静帧
    h, w = image.shape[:2]
    px, py = int(cx * w), int(cy * h)
    pr = max(1, int(r * 1.3 * w))
    x1, y1 = max(0, px - pr), max(0, py - pr)
    x2, y2 = min(w, px + pr), min(h, py + pr)
    if x2 <= x1 or y2 <= y1:
        raise HTTPException(400, "裁剪区域为空")
    crop = image[y1:y2, x1:x2]
    jpeg = await asyncio.to_thread(_encode_jpeg, crop, 92)
    return Response(content=jpeg, media_type="image/jpeg")


@app.post("/api/well/beat")
async def detect_beat(cx: float, cy: float, r: float, duration: float = 8.0):
    """跳动检测 (F16):对该孔抓一段高帧率序列,分析收缩频率。

    抓帧期间相机被独占,实时预览会暂停几秒。真相机没起来 (被动退回 MockCamera) 时拒绝:
    合成图在 ROI 里故意带 1.5 Hz 亮度起伏,会被报成「在跳」。
    """
    _require_real_camera()
    duration = max(2.0, min(60.0, duration))
    times, frames, patch = await asyncio.to_thread(
        camera.measure_motion, cx, cy, r, duration
    )
    result = await asyncio.to_thread(beat.analyze, times, frames)
    result["camera"] = camera.kind
    # 把「实际测量的孔区域」缩略图一并返回 (去黑盒:用户能看清测的是不是 organoid)
    if patch is not None:
        ok, buf = cv2.imencode(".jpg", patch, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if ok:
            result["patch"] = "data:image/jpeg;base64," + base64.b64encode(
                buf.tobytes()
            ).decode("ascii")
    _log(
        f"[beat] n={result.get('n')} fps={result.get('fps')} "
        f"bpm={result.get('bpm')} conf={result.get('confidence')} method={result.get('method')}"
    )
    return result


@app.post("/api/preview/roi")
async def set_preview_roi(cx: float, cy: float, r: float):
    """硬件数字变焦:让实时预览只读出该孔区域并放大 (单孔高清检视)。"""
    camera.set_roi(cx, cy, r)
    return {"roi": True}


@app.post("/api/preview/roi/clear")
async def clear_preview_roi():
    camera.clear_roi()
    return {"roi": False}


@app.post("/api/save")
async def save_frame(experiment: str):
    """用户确认保存当前缓存帧到磁盘 (Pi 端)。"""
    path = store.save_frame(experiment)
    if not path:
        raise HTTPException(400, "没有可保存的帧,请先 /api/capture")
    return {"saved": path}


@app.post("/api/timelapse/start")
async def start_timelapse(experiment: str, interval: int = 30):
    """开始定时拍摄 (确认后自动写盘)。"""
    try:
        scheduler.start_timelapse(experiment, interval)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "started", "experiment": experiment, "interval": interval}


@app.post("/api/timelapse/stop")
async def stop_timelapse(experiment: str):
    """停止定时拍摄。"""
    stopped = scheduler.stop_timelapse(experiment)
    return {"status": "stopped" if stopped else "not_found", "experiment": experiment}


@app.get("/api/experiments")
async def list_experiments():
    return {"experiments": store.list_experiments()}


@app.get("/api/experiments/{name}/frames")
async def list_frames(name: str):
    return {"frames": store.list_frames(name)}


@app.get("/api/experiments/{name}/frames/{frame}")
async def get_frame(name: str, frame: str):
    path = store.frame_path(name, frame)
    if not path:
        raise HTTPException(404, "帧不存在")
    return FileResponse(str(path), media_type="image/jpeg")


# ── 运动平台 (CoreXY + Z, 通过 Moonraker/Klipper) ──


@app.get("/api/stage/status")
async def stage_status():
    """平台连接状态 + 当前坐标 + 已 home 轴。Moonraker 不可达时 connected=False。"""
    return await asyncio.to_thread(stage.status)


@app.post("/api/stage/jog")
async def stage_jog(axis: str, distance: float, feed: float = 600):
    """手动步进单轴 (相对移动)。未 home 时 Klipper 会拒绝并返回提示。"""
    try:
        await asyncio.to_thread(stage.jog, axis, distance, feed)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/move")
async def stage_move(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    feed: float = 1200,
):
    """绝对移动到坐标 (只给要动的轴)。"""
    try:
        await asyncio.to_thread(stage.move, x, y, z, feed)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/force_position")
async def stage_force_position(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
):
    """不 home 也能动:假定当前位置为给定坐标 (X/Y 默认量程中点;Z 不给时沿用 Klipper
    记住的位置,见 stage.force_position) 并标记为已 home,之后普通 jog/前往即可用
    (CoreXY 正确)。仅用于手动挪台/救援。"""
    try:
        await asyncio.to_thread(stage.force_position, x, y, z)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/home")
async def stage_home(axes: str = "XYZ"):
    """回零。sensorless XY homing 由 printer.cfg 配置。"""
    try:
        await asyncio.to_thread(stage.home, axes)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/wait")
async def stage_wait():
    """阻塞直到运动队列清空 (M400)。巡扫时每步移动后等停稳再拍。"""
    try:
        await asyncio.to_thread(stage.wait_moves)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/stop")
async def stage_stop():
    """急停 (需之后 firmware_restart 恢复)。"""
    try:
        await asyncio.to_thread(stage.stop)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/stage/firmware_restart")
async def stage_firmware_restart():
    """急停/报错后重启 Klipper 固件,恢复 Ready。"""
    try:
        await asyncio.to_thread(stage.firmware_restart)
    except StageError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/autofocus")
async def run_autofocus(
    z_range: float = 1.0,
    step: float = 0.1,
    feed: float = 120,
    settle: float = 0.2,
    cx: float | None = None,
    cy: float | None = None,
    r: float | None = None,
):
    """自动对焦:以当前 Z 为中心 ±z_range 小步扫描,取清晰度峰值并移到该 Z。

    需要平台在线且 Z 已 home (用 G1 绝对移动,越界会被 Klipper 拒绝 —— 板不会
    撞镜头)。给 cx,cy,r 则只对该孔区域对焦。相机为 mock 时仍会跑完流程,只是
    找不到真实焦点。
    """
    st = await asyncio.to_thread(stage.status)
    if not st.get("connected"):
        raise HTTPException(400, "运动平台离线")
    if "z" not in (st.get("homed") or "").lower():
        raise HTTPException(400, "Z 轴未回零,请先 Home Z")
    z0 = float((st.get("position") or {}).get("z", 0.0))
    amin = (st.get("axis_minimum") or [None, None, None])[2]
    amax = (st.get("axis_maximum") or [None, None, None])[2]
    zs = autofocus.sweep_positions(z0, z_range, step, amin, amax)

    def _measure(z: float) -> float:
        stage.move(z=z, feed=feed)
        stage.wait_moves()
        if settle > 0:
            time.sleep(settle)
        frame = camera.capture_array(preview=True)
        return autofocus.sharpness(autofocus.to_gray(frame, cx, cy, r))

    curve: list[dict] = []
    for z in zs:
        try:
            s = await asyncio.to_thread(_measure, z)
        except StageError as e:
            raise HTTPException(400, f"Z 移动失败: {e}")
        curve.append({"z": z, "sharp": round(s, 2)})

    best = autofocus.best_z(curve)
    if best is not None:
        try:
            await asyncio.to_thread(stage.move, None, None, best["z"], feed)
            await asyncio.to_thread(stage.wait_moves)
        except StageError as e:
            raise HTTPException(400, f"移回焦点失败: {e}")
    _log(
        f"[autofocus] n={len(curve)} best_z={best and best['z']} "
        f"z0={z0:.2f} step={step} mock={camera.is_mock}"
    )
    return {"best_z": best and best["z"], "curve": curve, "z0": z0}


# ── 自动对准 (相机↔平台标定 + 局部孔阵识别) ──


def _require_real_camera() -> None:
    if camera.kind == "mock":
        raise HTTPException(400, "相机不可用 (退回了 MockCamera),无法对准")


# 标定/对准/找板都会连续移动平台,同一时间只允许一个在跑
_motion_job = asyncio.Lock()


async def _motion(fn, *args):
    if _motion_job.locked():
        raise HTTPException(409, "another alignment job is running")
    async with _motion_job:
        try:
            return await asyncio.to_thread(fn, *args)
        except (AlignError, StageError, ScanError) as e:
            raise HTTPException(400, str(e))


@app.post("/api/align/calibrate")
async def align_calibrate(step_mm: float = 2.0, focus: bool = True, fmt: int | None = None):
    """一次性标定:先在原地把 Z 全行程扫一遍找焦点 (focus=false 跳过),再让平台沿 X/Y
    各走几小步,测画面平移,保存像素↔毫米矩阵。需板子在画面里。约 1.5–2 分钟。

    fmt:板型 (24/48/96)。给了就用它的标准孔距核对画面里的孔距,认错周期的标定会被拒绝。
    """
    _require_real_camera()
    step_mm = max(0.5, min(4.0, step_mm))  # 必须小于半个孔距 (96 孔板 4.5 mm)
    pitch_mm = PLATE_FORMATS[fmt][2] if fmt in PLATE_FORMATS else None
    res = await _motion(functools.partial(aligner.calibrate, step_mm, focus=focus, pitch_mm=pitch_mm))
    foc = res.get("focus") or {}
    _log(f"[align] calibrated px/mm={res.get('px_per_mm')} pitch_mm={res.get('plate_pitch_mm')} "
         f"focus_z={foc.get('z')} gain={foc.get('gain')}")
    return res


@app.get("/api/align/calibration")
async def align_calibration():
    return aligner.cal or {}


@app.get("/api/align/view")
async def align_view(pitch_mm: float = 9.0, overlay: bool = False):
    """只分析当前画面 (不动平台):孔阵、离中心最近的孔偏了多少。overlay=true 返回标注图。"""
    _require_real_camera()
    frame = await asyncio.to_thread(aligner.grab)
    res = await asyncio.to_thread(aligner.analyze, frame, pitch_mm)
    if overlay:
        jpeg = await asyncio.to_thread(_encode_jpeg, wellgrid.draw_overlay(frame, res), 85)
        return Response(content=jpeg, media_type="image/jpeg")
    return res


@app.post("/api/align/center")
async def align_center(pitch_mm: float = 9.0, tol_mm: float = 0.15, max_iter: int = 4):
    """把离画面中心最近的孔对准到中心 (平台小步移动,最多 max_iter 次)。"""
    _require_real_camera()
    res = await _motion(aligner.center_on_well, pitch_mm, tol_mm, max_iter)
    _log(f"[align] centered at {res['position']} residual={res['residual_mm']}mm moves={res['moves']}")
    return res


@app.post("/api/plate/find")
async def plate_find(fmt: int = 96):
    """自动找板:相机从 A1 附近出发 (A1 要在画面里),定位 A1/A12/H1,返回板面地图的三个角。

    约 1–2 分钟。结束时停在 A1,方便在预览里确认。只支持 24/48/96 孔板。
    """
    _require_real_camera()
    res = await _motion(finder.find, fmt)
    _log(f"[plate] found {fmt}-well: ref={res['ref']} pitch={res['pitch_mm']} angle={res['angle_deg']}")
    return res


# ── 一键拍全板 (App 编排全板顺序/保存/重试;这里是自检 + 单格) ──


@app.post("/api/scan/preflight")
async def scan_preflight(home: bool = True):
    """开拍前自检:相机是真相机、Klipper 就绪、已标定、画面不黑;没回零就回零
    (Z 是相机滑台,「回零」只是取回记住的位置,滑台不动;位置不可信时报错)。"""
    return await _motion(shooter.preflight, home)


@app.post("/api/scan/verify_corner")
async def scan_verify_corner(
    x: float,
    y: float,
    z: float,
    rows_dx: float,
    rows_dy: float,
    cols_dx: float,
    cols_dy: float,
    plate_rows: int = 8,
    plate_cols: int = 12,
    pitch_mm: float = 9.0,
):
    """每圈开拍前的板角核验:走到地图上的 A1 (x, y),看 A1 外侧两个方向是不是板外。

    ok=false 说明地图和板子对不上 (多半整体错开了整行/整列),这一圈的照片 App 会标 UNVERIFIED,
    也不会拿它修正地图。a1_error_mm = A1 实际位置 − 地图位置。
    """
    _require_real_camera()
    res = await _motion(functools.partial(
        shooter.verify_corner, x, y, z, rows_dir=(rows_dx, rows_dy), cols_dir=(cols_dx, cols_dy),
        plate_dims=(plate_rows, plate_cols), pitch_mm=pitch_mm,
    ))
    _log(f"[scan] corner check ok={res.get('ok')} a1_error={res.get('a1_error_mm')} {res.get('reason')}")
    return res


@app.post("/api/scan/shot")
async def scan_shot(
    x: float,
    y: float,
    z: float,
    rows_dx: float = 1.0,
    rows_dy: float = 0.0,
    row_half: bool = True,
    col_half: bool = True,
    pitch_mm: float = 9.0,
    af: bool = True,
    af_range: float = 3.0,
    af_extend: bool = True,
    ref_sharp: float | None = None,
    full_res: bool = False,
    cols_dx: float | None = None,
    cols_dy: float | None = None,
    plate_rows: int | None = None,
    plate_cols: int | None = None,
    r0: int | None = None,
    r1: int | None = None,
    c0: int | None = None,
    c1: int | None = None,
    align: bool = True,
):
    """拍一格:移过去 → 对正 → 按需对焦 → 全分辨率照片。

    照片在 body (JPEG);对正/对焦/最终高度等过程信息在 X-Shot 头 (JSON)。
    (x,y) 是格子中心,z 是预测的对焦高度;rows_dx/dy 是板上「往下一行」的平台方向,
    row_half/col_half 表示这格在行/列方向的孔数是偶数 (中心在两孔正中)。
    af_extend=false:对焦只在 z ± af_range 里找,不往外扩 (板子已有对焦记忆时)。
    full_res=true:最终照片拍 12MP (4056x3040,临时切相机模式),否则 3MP (2028x1520)。
    cols_dx/dy (板上「往下一列」的平台方向) + plate_rows/cols + 这格覆盖的孔 r0..r1, c0..c1
    都给了才做板边核验;X-Shot 里的 position / focus 是这张照片的验收结果 (见 scan.py)。
    align=false:只按地图拍 (不对正、不对焦、不做画面核验) —— 6/12 孔板用。
    """
    _require_real_camera()
    layout = {}
    if None not in (cols_dx, cols_dy, plate_rows, plate_cols, r0, r1, c0, c1):
        layout = {"cols_dir": (cols_dx, cols_dy), "block": (r0, r1, c0, c1),
                  "plate_dims": (plate_rows, plate_cols)}
    img, info = await _motion(functools.partial(
        shooter.shoot, x, y, z, rows_dir=(rows_dx, rows_dy), row_half=row_half,
        col_half=col_half, pitch_mm=pitch_mm, autofocus=af, af_range=af_range,
        af_extend=af_extend, ref_sharp=ref_sharp, full_res=full_res, align=align, **layout,
    ))
    jpeg = await asyncio.to_thread(_encode_jpeg, img, 92)
    info["camera"] = camera.kind
    _log(f"[scan] shot ({x:.1f},{y:.1f}) z={info.get('z')} af={info.get('af', {}).get('ran')} "
         f"align={info.get('align_error_mm')} content={info.get('content_wells')} "
         f"position={info.get('position')} focus={info.get('focus')}")
    return Response(content=jpeg, media_type="image/jpeg", headers={
        "X-Camera": camera.kind,
        "X-Shot": json.dumps(info, separators=(",", ":")),
    })


# ── WebSocket 实时预览 (F2) ──

# 只允许一条活跃预览流:新连接进来,旧循环下一轮检测到代次变化就退出并释放相机。
# 防止网络抖动(如以太网抖动)引发的重连风暴把多条 capture_array 循环叠在一起,
# 争抢同一个相机、慢慢拖垮 Pi 的相机管线。
_preview_gen = 0


@app.websocket("/ws/preview")
async def preview(ws: WebSocket):
    """低分辨率连续帧推送到浏览器。

    帧率提升:
    - 自适应节流——只补足目标帧间隔剩下的时间,而不是固定 sleep(0.1) 死锁在 10fps;
    - 流水线——在发送上一帧的同时,后台线程已经在抓下一帧 (抓帧和编码/网络发送重叠);
    - 预览质量 65,体积更小、编码更快。
    """
    global _preview_gen
    await ws.accept()
    _preview_gen += 1
    my_gen = _preview_gen
    loop = asyncio.get_event_loop()
    interval = 1.0 / PREVIEW_FPS
    next_frame: asyncio.Task | None = None
    fps_t0 = loop.time()
    fps_n = 0
    try:
        # 先抓第一帧,之后边发边抓下一帧
        next_frame = asyncio.create_task(asyncio.to_thread(camera.capture_array, True))
        while True:
            # 有更新的预览连接接管了 -> 退出,把相机让给它 (杜绝重连叠加)
            if my_gen != _preview_gen:
                break
            t0 = loop.time()
            frame = await next_frame
            if my_gen != _preview_gen:
                break
            # 立刻安排下一帧的抓取,与本帧的编码/发送并行
            next_frame = asyncio.create_task(
                asyncio.to_thread(camera.capture_array, True)
            )
            # 单帧抓取/编码失败 (例如刚切 ROI 的瞬间) 不应弄断整条流:跳过这帧
            if frame is None or getattr(frame, "size", 0) == 0:
                await asyncio.sleep(0.05)
                continue
            try:
                jpeg = await asyncio.to_thread(_encode_jpeg, frame, PREVIEW_QUALITY)
            except Exception as exc:  # noqa: BLE001
                _log(f"[preview] 跳过一帧: {exc!r}")
                await asyncio.sleep(0.05)
                continue
            await ws.send_bytes(jpeg)
            # 每 ~5 秒打印一次实际预览帧率,便于调优
            fps_n += 1
            if loop.time() - fps_t0 >= 5.0:
                _log(f"[preview] {fps_n / (loop.time() - fps_t0):.1f} fps")
                fps_t0 = loop.time()
                fps_n = 0
            # 只睡剩余时间;若处理已超过一帧预算就不睡
            await asyncio.sleep(max(0.0, interval - (loop.time() - t0)))
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:  # 串流出错时优雅关闭
        _log(f"[preview] 串流结束: {exc!r}")
    finally:
        # 取消可能仍在跑的预抓取任务,避免悬挂
        if next_frame is not None and not next_frame.done():
            next_frame.cancel()
        # 预览结束时清掉 ROI,避免之后的全板拍摄被意外裁剪
        if camera.roi_active:
            camera.clear_roi()


# ── 前端静态文件 ──
# 打包后的前端放在 frontend/dist;不存在 (还没 build) 时跳过,API 仍可用。

_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _FRONTEND_DIST.is_dir():
    app.mount("/", StaticFiles(directory=str(_FRONTEND_DIST), html=True), name="frontend")
else:
    @app.get("/")
    async def _no_frontend():
        return {
            "message": "PlateScope API 运行中。前端尚未构建 (frontend/dist 不存在)。",
            "docs": "/docs",
        }


@app.on_event("shutdown")
def _shutdown():
    scheduler.shutdown()
    camera.close()
