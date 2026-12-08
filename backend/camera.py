"""相机控制 (F1, F2).

提供统一的 CameraController 接口。在树莓派上使用 picamera2 (libcamera);
在没有相机的开发机 (Windows/Mac) 上自动回退到 MockCamera,生成合成的
96 孔板图像,这样整个后端可以在 VS Code 本地完整跑通再 SSH 部署到 Pi。

后端代码只依赖 CameraController,不直接碰具体后端实现。
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time

import numpy as np


def _log(msg: str) -> None:
    """编码安全的 stdout 输出。

    Windows 控制台默认 cp1252,直接 print 中文会抛 UnicodeEncodeError 把程序带崩。
    这里按 stdout 实际编码做有损回退,保证日志永远不会让相机初始化失败。
    """
    enc = (getattr(sys.stdout, "encoding", None) or "utf-8")
    try:
        sys.stdout.write(msg + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(msg.encode(enc, errors="replace").decode(enc) + "\n")

try:
    import cv2
except ImportError:  # pragma: no cover - cv2 缺失时给出清晰报错
    raise ImportError(
        "opencv-python 未安装。请运行: pip install -r requirements.txt"
    )

# 全分辨率 (IMX477) 与预览分辨率
FULL_SIZE = (4056, 3040)
PREVIEW_SIZE = (1014, 760)  # 1/4 分辨率,降低串流带宽

# 静帧输出分辨率。默认 2028x1520 —— IMX477 的「全视场 binned」模式:数据率约为
# 全分辨率 4056x3040 (12MP) 的一半。在信号裕度不足的排线上,12MP 会 "Camera
# frontend has timed out",而 2028x1520 (3MP) 能稳定串流,且足够分辨 16 孔。
# 好硬件 (短排线 / Pi4+) 想要 12MP 时用环境变量覆盖:PLATESCOPE_STILL_W/H=4056/3040。
STILL_SIZE = (
    int(os.environ.get("PLATESCOPE_STILL_W", 2028)),
    int(os.environ.get("PLATESCOPE_STILL_H", 1520)),
)

# 12MP 全分辨率静帧 (capture_full):临时切到全分辨率传感器模式拍一张再切回。切过去后先丢掉
# 几帧,让自动曝光/白平衡在新模式下稳定 (libcamera 会把上一模式的曝光带过去,丢帧只是保险)。
FULL_SKIP_FRAMES = 2

# 单孔 ROI 相对孔大小的倍数。1.0 = ROI 恰好等于孔 (跳动检测测试用);
# 之前是 1.6 (带余量便于检视取景)。改这一个值即可还原。
ROI_PADDING = 1.0


# ── 曝光 / 白平衡 / ISP 设置 ──
# 默认全自动 (和以前一样)。"fixed" 把曝光时间、模拟增益 (和给了的话白平衡增益) 定死,
# 定时拍摄的每一张亮度和颜色才可比;denoise / sharpness 控制 ISP 的降噪和锐化,
# 关掉后照片更接近传感器原始信号 (比较光圈、光源时不会被 ISP 处理盖住)。
AUTO_EXPOSURE = {"mode": "auto", "denoise": "auto", "sharpness": None}
DENOISE_MODES = {"off": 0, "fast": 1, "high_quality": 2}   # libcamera NoiseReductionMode
VIDEO_FRAME_US = 33333          # 常驻 (视频) 配置的帧时长;更长的固定曝光要把帧时长放宽


def normalize_exposure(s: dict | None) -> dict:
    """校验并补全曝光设置;不合法抛 ValueError (接口层转成 400)。"""
    s = dict(s or {})
    mode = s.get("mode", "auto")
    if mode not in ("auto", "fixed"):
        raise ValueError(f"mode must be 'auto' or 'fixed', not {mode!r}")
    out = {"mode": mode}
    if mode == "fixed":
        try:
            exp = int(round(float(s["exposure_us"])))
            gain = float(s["gain"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("fixed exposure needs exposure_us and gain")
        mult = s.get("exposure_multiple_us")
        if mult:
            mult = int(mult)
            if not 1 <= mult <= 100000:
                raise ValueError("exposure_multiple_us must be 1..100000")
            exp = max(mult, int(round(exp / mult)) * mult)   # 曝光取 LED 帧周期的整数倍 → 无卷帘条纹
            out["exposure_multiple_us"] = mult
        if not 50 <= exp <= 1_000_000:
            raise ValueError("exposure_us must be 50..1000000 (1 s)")
        if not 1.0 <= gain <= 16.0:
            raise ValueError("gain must be 1.0..16.0")
        out["exposure_us"], out["gain"] = exp, round(gain, 4)
        cg = s.get("colour_gains")
        if cg is not None:
            if len(cg) != 2 or not all(0.3 <= float(v) <= 10.0 for v in cg):
                raise ValueError("colour_gains must be [red, blue], each 0.3..10")
            out["colour_gains"] = [round(float(cg[0]), 4), round(float(cg[1]), 4)]
        else:
            out["colour_gains"] = None      # 曝光固定、白平衡仍自动
    dn = s.get("denoise", "auto")
    if dn not in ("auto", *DENOISE_MODES):
        raise ValueError(f"denoise must be auto/off/fast/high_quality, not {dn!r}")
    out["denoise"] = dn
    sh = s.get("sharpness")
    if sh is not None:
        sh = float(sh)
        if not 0.0 <= sh <= 16.0:
            raise ValueError("sharpness must be 0..16 (1 = libcamera default)")
    out["sharpness"] = sh
    return out


def exposure_controls(s: dict, video: bool = True) -> tuple[dict, dict]:
    """设置 → (核心控件, 可选控件)。可选控件 (降噪/锐化) 个别 libcamera 版本可能不支持,单独下发。

    video=True 是常驻双流配置:denoise=auto 时显式恢复视频默认 (fast),否则之前设过的 off 会一直留着;
    12MP 静帧配置每次 configure 都会带回它自己的默认 (high_quality),auto 时不用管。
    """
    core: dict = {}
    if s["mode"] == "fixed":
        exp = int(s["exposure_us"])
        core.update(AeEnable=False, ExposureTime=exp, AnalogueGain=float(s["gain"]))
        if s.get("colour_gains"):
            core.update(AwbEnable=False, ColourGains=tuple(s["colour_gains"]))
        else:
            core["AwbEnable"] = True
        if video:
            frame = max(VIDEO_FRAME_US, exp + 2000)
            core["FrameDurationLimits"] = (frame, frame)
    else:
        core.update(AeEnable=True, AwbEnable=True)
        if video:
            core["FrameDurationLimits"] = (VIDEO_FRAME_US, VIDEO_FRAME_US)
    opt: dict = {}
    if s.get("denoise", "auto") != "auto":
        opt["NoiseReductionMode"] = DENOISE_MODES[s["denoise"]]
    elif video:
        opt["NoiseReductionMode"] = DENOISE_MODES["fast"]
    # Sharpness 不在任何配置的默认控件里,不显式下发就沿用上一次设的值 (实测 2026-12-08:
    # 设过 16 再改回默认,12MP 照片仍是 16)。所以两种配置都总是下发,默认 1.0。
    opt["Sharpness"] = float(s["sharpness"]) if s.get("sharpness") is not None else 1.0
    return core, opt


def summarize_metadata(md: dict | None, settings: dict | None = None) -> dict:
    """libcamera 帧元数据 → 记录用的精简字典 (曝光 µs、增益、白平衡增益、色温、照度…)。"""
    md = md or {}
    out: dict = {}
    if "ExposureTime" in md:
        out["exposure_us"] = int(md["ExposureTime"])
    if "AnalogueGain" in md:
        out["gain"] = round(float(md["AnalogueGain"]), 3)
    if "DigitalGain" in md:
        out["digital_gain"] = round(float(md["DigitalGain"]), 3)
    if md.get("ColourGains"):
        out["colour_gains"] = [round(float(v), 3) for v in md["ColourGains"]]
    if "ColourTemperature" in md:
        out["colour_temp_k"] = int(md["ColourTemperature"])
    if "Lux" in md:
        out["lux"] = round(float(md["Lux"]), 1)
    if "FrameDuration" in md:
        out["frame_us"] = int(md["FrameDuration"])
    if "SensorTimestamp" in md:
        out["sensor_ts_ns"] = int(md["SensorTimestamp"])
    if settings:
        out["exposure_mode"] = settings.get("mode", "auto")
        if settings.get("denoise", "auto") != "auto":
            out["denoise"] = settings["denoise"]
        if settings.get("sharpness") is not None:
            out["sharpness"] = settings["sharpness"]
    return out


class _Backend:
    """相机后端的抽象基类。"""

    # 最近一次静帧 (main 流 / 12MP) 的 libcamera 元数据;类属性给默认值,测试里的假后端不用初始化
    last_metadata: dict = {}
    exposure: dict = AUTO_EXPOSURE

    def configure_still(self) -> None: ...
    def configure_preview(self) -> None: ...
    def capture_array(self, preview: bool = False) -> np.ndarray: ...
    def capture_full(self) -> np.ndarray: ...
    def capture_raw_dng(self, path: str) -> dict: ...
    def set_exposure(self, settings: dict) -> None: ...
    def set_roi(self, cx: float, cy: float, r: float) -> None: ...
    def clear_roi(self) -> None: ...
    def lock_exposure(self) -> None: ...
    def unlock_exposure(self) -> None: ...
    def close(self) -> None: ...


class PiCameraBackend(_Backend):
    """真·树莓派后端,基于 picamera2 / libcamera。"""

    def __init__(self) -> None:
        from picamera2 import Picamera2  # 延迟导入,开发机上没有也不报错

        self._cam = Picamera2()
        # 关键:相机只配置一次、永不再 reconfigure。
        # 旧实现让静帧/预览用不同配置,每次拍照都 stop()->configure()->start() 切模式;
        # 在临界 CSI 上只要有一次切换 hang 住(且持锁),整台相机就永久卡死 —— 这正是
        # "跑几小时后相机彻底不出图" 的根因。改成单一配置 + 双流,之后再也不切模式:
        #   main  = 静帧分辨率 (2028x1520 RGB),定时拍摄/快照/自动对焦取这个;
        #   lores = 预览分辨率 (1014x760 YUV420),实时预览取这个,ISP 直接产出、省 CPU。
        # 两条流共用同一 binned 传感器模式 (raw 2028x1520),视场一致,网格/ROI 坐标不变。
        self._lores = True
        try:
            self._cfg = self._cam.create_video_configuration(
                main={"size": STILL_SIZE, "format": "RGB888"},
                lores={"size": PREVIEW_SIZE, "format": "YUV420"},
                raw={"size": (2028, 1520)},
            )
        except Exception as e:  # noqa: BLE001 —— 个别 picamera2 版本无 lores,退回单主流
            _log(f"[camera] lores 配置不可用 ({e!r}),回退单主流 + 软件缩放预览")
            self._lores = False
            self._cfg = self._cam.create_video_configuration(
                main={"size": STILL_SIZE, "format": "RGB888"},
                raw={"size": (2028, 1520)},
            )
        # 全传感器像素阵列尺寸 (ScalerCrop 的坐标系)
        self._full = tuple(
            self._cam.camera_properties.get("PixelArraySize", FULL_SIZE)
        )
        self._cam.configure(self._cfg)
        self._cam.start()  # 常驻配置只 start 一次 (capture_full 临时切走后会切回)
        self._full_cfg = None  # 12MP 静帧配置,第一次 capture_full 时才建

    # 单一配置:configure_* 仅保留以兼容旧接口,不再做任何模式切换 (故意留空)。
    def configure_still(self) -> None:
        pass

    def configure_preview(self) -> None:
        pass

    def capture_array(self, preview: bool = False) -> np.ndarray:
        # 预览抓 lores (YUV420 -> BGR);静帧抓 main (已是 BGR)。全程不 reconfigure。
        # 颜色顺序踩过坑 (2026-11 前红蓝一直是反的):
        #   - picamera2 的 YUV420 是 I420 (Y,U,V 平面);OpenCV 的 COLOR_YUV420p2BGR 其实是
        #     YV12 (Y,V,U),会把 U/V 用反,所以必须用 COLOR_YUV2BGR_I420;
        #   - picamera2 的 "RGB888" 每像素内存顺序是 [B,G,R],正好就是 OpenCV 的 BGR,不用转。
        if preview and self._lores:
            try:
                yuv = self._cam.capture_array("lores")
                bgr = cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)
                # lores 宽度可能被硬件对齐补齐 (stride padding):归一化回预览尺寸
                if (bgr.shape[1], bgr.shape[0]) != PREVIEW_SIZE:
                    bgr = cv2.resize(
                        bgr[:, : PREVIEW_SIZE[0]], PREVIEW_SIZE,
                        interpolation=cv2.INTER_AREA,
                    )
                return bgr
            except Exception as e:  # noqa: BLE001 —— lores 有问题就永久退回主流缩放,不影响定时拍摄
                _log(f"[camera] lores 预览失败 ({e!r}),永久改用主流缩放预览")
                self._lores = False
        if preview:  # 无 lores 时的回退:抓主流再缩小到预览尺寸
            bgr = np.ascontiguousarray(self._cam.capture_array("main"))
            return cv2.resize(bgr, PREVIEW_SIZE, interpolation=cv2.INTER_AREA)
        bgr, self.last_metadata = self._grab_main()
        return bgr

    def _grab_main(self, md_fallback: dict | None = None) -> tuple[np.ndarray, dict]:
        """抓一帧 main (RGB888 = [B,G,R]) 并拿到这一帧自己的元数据 (同一个 request,不会错帧)。"""
        if hasattr(self._cam, "capture_request"):
            req = self._cam.capture_request()
            try:
                return np.ascontiguousarray(req.make_array("main")), dict(req.get_metadata() or {})
            finally:
                req.release()
        return np.ascontiguousarray(self._cam.capture_array("main")), dict(md_fallback or {})

    def _custom_exposure(self) -> bool:
        return self.exposure != AUTO_EXPOSURE

    def _apply_exposure(self, video: bool = True) -> None:
        """把当前曝光设置下发给相机。可选控件 (降噪/锐化) 不支持时只记日志,不影响拍照。"""
        core, opt = exposure_controls(self.exposure, video=video)
        self._cam.set_controls(core)
        for k, v in opt.items():
            try:
                self._cam.set_controls({k: v})
            except Exception as e:  # noqa: BLE001
                _log(f"[camera] control {k}={v} not applied: {e!r}")

    def set_exposure(self, settings: dict) -> None:
        self.exposure = normalize_exposure(settings)
        self._apply_exposure(video=True)

    def _full_config(self):
        if self._full_cfg is None:
            self._full_cfg = self._cam.create_still_configuration(
                main={"size": FULL_SIZE, "format": "RGB888"},
                raw={"size": FULL_SIZE},
                buffer_count=1,
            )
        return self._full_cfg

    def _in_full_mode(self, fn):
        """临时切到 12MP 配置执行 fn(),无论成败都切回常驻配置 (并恢复曝光设置)。"""
        cfg = self._full_config()
        custom = self._custom_exposure()
        self._cam.stop()
        try:
            self._cam.configure(cfg)
            if custom:   # configure 会带回静帧配置自己的默认控件,固定曝光要在 start 前重新下发
                self._apply_exposure(video=False)
            self._cam.start()
            md = {}
            for _ in range(FULL_SKIP_FRAMES):
                md = self._cam.capture_metadata()
            return fn(md)
        finally:
            self._cam.stop()
            self._cam.configure(self._cfg)
            if custom:
                self._apply_exposure(video=True)
            self._cam.start()

    def capture_full(self) -> np.ndarray:
        """临时切到 12MP 全分辨率 (raw 4056x3040) 拍一张,再切回常驻的双流配置。

        这是唯一会切模式的地方 —— 旧排线上切模式曾卡死相机 (见类开头的注释);换成 HDMI
        延长线后 12MP 连拍 + 切模式实测通过 (2026-11-22)。只给「拍全板」的最终照片用,
        预览/对正/对焦仍走常驻配置。无论成败都切回常驻配置;切回失败就抛错,由上层重建相机。
        视场和常驻配置相同 (都是全传感器),只是像素多 4 倍。
        """
        def grab(md):
            frame, self.last_metadata = self._grab_main(md)
            return frame
        return self._in_full_mode(grab)

    def capture_raw_dng(self, path: str) -> dict:
        """12MP 拍一张,把传感器原始数据 (Bayer,未经 ISP) 存成 DNG。返回这帧的元数据。

        需要 Pi 上的 picamera2 带 DNG 支持 (python3-pidng);不支持时抛错,接口层报 501。
        """
        def grab(md):
            req = self._cam.capture_request()
            try:
                req.save_dng(path)
                self.last_metadata = dict(req.get_metadata() or {})
                return self.last_metadata
            finally:
                req.release()
        return self._in_full_mode(grab)

    def _max_crop(self) -> tuple[int, int, int, int]:
        """有效裁剪范围 (x_off, y_off, w, h);用 ScalerCropMaximum,回退到全阵列。"""
        mc = self._cam.camera_properties.get("ScalerCropMaximum")
        if mc and len(mc) == 4 and mc[2] > 0 and mc[3] > 0:
            return tuple(int(v) for v in mc)
        return (0, 0, int(self._full[0]), int(self._full[1]))

    def set_roi(self, cx: float, cy: float, r: float) -> None:
        """硬件数字变焦:让 ISP 只读出该孔区域并放大到输出尺寸。

        ScalerCrop 用传感器像素坐标 (相对 ScalerCropMaximum,含偏移)。
        裁剪框保持输出宽高比避免拉伸,并夹在有效范围内。出错不能弄崩预览流。
        """
        try:
            mx, my, mw, mh = self._max_crop()
            aspect = PREVIEW_SIZE[1] / PREVIEW_SIZE[0]
            # ROI 高度 = 孔直径 × ROI_PADDING (恰好覆盖整个孔),宽度按输出宽高比补足
            diam = 2 * r * mw * ROI_PADDING
            h = int(max(48, min(mh, diam)))
            w = int(max(64, min(mw, h / aspect)))
            x = int(mx + min(max(0, cx * mw - w / 2), mw - w))
            y = int(my + min(max(0, cy * mh - h / 2), mh - h))
            _log(f"[roi] set ScalerCrop=({x},{y},{w},{h}) within max=({mx},{my},{mw},{mh})")
            self._cam.set_controls({"ScalerCrop": (x, y, w, h)})
        except Exception as e:  # noqa: BLE001
            _log(f"[roi] set failed: {e!r}")

    def clear_roi(self) -> None:
        try:
            self._cam.set_controls({"ScalerCrop": self._max_crop()})
        except Exception as e:  # noqa: BLE001
            _log(f"[roi] clear failed: {e!r}")

    def lock_exposure(self) -> None:
        """锁定当前 (全画面测光的) 曝光/白平衡。

        跳动检测裁到小孔区域时,自动曝光会重新测光,产生一个亮度阶跃 (被误判成
        慢频跳动),还会让之后的全幅快照发暗。锁死曝光后基线才平,只剩真实跳动。
        """
        try:
            md = self._cam.capture_metadata()
            ctrls = {"AeEnable": False, "AwbEnable": False}
            if "ExposureTime" in md:
                ctrls["ExposureTime"] = int(md["ExposureTime"])
            if "AnalogueGain" in md:
                ctrls["AnalogueGain"] = float(md["AnalogueGain"])
            self._cam.set_controls(ctrls)
        except Exception as e:  # noqa: BLE001
            _log(f"[beat] lock_exposure failed: {e!r}")

    def unlock_exposure(self) -> None:
        """跳动检测结束:回到用户设定的曝光模式 (固定曝光时不能变回自动)。"""
        try:
            if self._custom_exposure():
                self._apply_exposure(video=True)
            else:
                self._cam.set_controls({"AeEnable": True, "AwbEnable": True})
        except Exception as e:  # noqa: BLE001
            _log(f"[beat] unlock_exposure failed: {e!r}")

    def close(self) -> None:
        try:
            self._cam.stop()
            self._cam.close()
        except Exception:
            pass


class MockCamera(_Backend):
    """开发机后端:合成一张逼真的 96 孔板图像。

    用已知的 ANSI/SLAS 几何渲染 8x12 网格,孔内随机点缀一些 "organoid",
    让孔位检测和前端 UI 可以在没有硬件时联调。
    """

    ROWS, COLS = 8, 12

    def __init__(self) -> None:
        self._bases: dict[tuple[int, int], np.ndarray] = {}
        self._roi: tuple[float, float, float] | None = None

    def _base_for(self, size: tuple[int, int]) -> np.ndarray:
        if size not in self._bases:
            self._bases[size] = self._render_plate(size)
        return self._bases[size]

    # 单一配置语义:configure_* 留空,尺寸由 capture_array(preview) 决定。
    def configure_still(self) -> None:
        pass

    def configure_preview(self) -> None:
        pass

    def _render_plate(self, size: tuple[int, int]) -> np.ndarray:
        w, h = size
        img = np.full((h, w, 3), 40, dtype=np.uint8)  # 深色灯箱背景

        margin_x = w * 0.06
        margin_y = h * 0.08
        pitch_x = (w - 2 * margin_x) / (self.COLS - 1)
        pitch_y = (h - 2 * margin_y) / (self.ROWS - 1)
        r = int(min(pitch_x, pitch_y) * 0.42)

        rng = np.random.default_rng(42)
        for row in range(self.ROWS):
            for col in range(self.COLS):
                cx = int(margin_x + col * pitch_x)
                cy = int(margin_y + row * pitch_y)
                # 培养基:亮圆
                cv2.circle(img, (cx, cy), r, (200, 205, 210), -1, cv2.LINE_AA)
                cv2.circle(img, (cx, cy), r, (120, 125, 130), 2, cv2.LINE_AA)
                # 随机 organoid:暗团
                n = int(rng.integers(0, 4))
                for _ in range(n):
                    ox = cx + int(rng.integers(-r // 2, r // 2))
                    oy = cy + int(rng.integers(-r // 2, r // 2))
                    orad = int(rng.integers(r // 8, r // 3))
                    cv2.circle(img, (ox, oy), orad, (90, 95, 100), -1, cv2.LINE_AA)
        return img

    def set_roi(self, cx: float, cy: float, r: float) -> None:
        self._roi = (cx, cy, r)

    def clear_roi(self) -> None:
        self._roi = None

    def capture_array(self, preview: bool = False) -> np.ndarray:
        base = self._base_for(PREVIEW_SIZE if preview else FULL_SIZE)
        # 加一点噪声,让每帧略有不同 (预览串流看起来是 "活" 的)
        noise = np.random.default_rng().integers(-6, 6, base.shape, dtype=np.int16)
        frame = np.clip(base.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        if self._roi:
            # 模拟硬件 ROI:裁出该区域并放大回输出尺寸。
            # 半高 = 孔半径 × ROI_PADDING (恰好覆盖孔),半宽按输出宽高比补足。
            h, w = frame.shape[:2]
            cx, cy, r = self._roi
            half_h = max(1, int(r * w * ROI_PADDING))
            half_w = max(1, int(half_h * w / h))
            x = int(min(max(0, cx * w - half_w), w - 2 * half_w)) if w > 2 * half_w else 0
            y = int(min(max(0, cy * h - half_h), h - 2 * half_h)) if h > 2 * half_h else 0
            crop = frame[y : y + 2 * half_h, x : x + 2 * half_w]
            if crop.size:
                frame = cv2.resize(crop, (w, h), interpolation=cv2.INTER_LINEAR)
            # 模拟跳动:ROI 下整体亮度按 ~1.5Hz (90 bpm) 起伏,供跳动检测联调
            mod = 1.0 + 0.08 * math.sin(2 * math.pi * 1.5 * time.time())
            frame = np.clip(frame.astype(np.float32) * mod, 0, 255).astype(np.uint8)
        return frame

    def capture_full(self) -> np.ndarray:
        frame = self.capture_array(preview=False)  # 合成图本来就是全分辨率
        e = self.exposure
        fixed = e["mode"] == "fixed"
        self.last_metadata = {
            "ExposureTime": e["exposure_us"] if fixed else 10000,
            "AnalogueGain": e["gain"] if fixed else 1.0,
            "ColourGains": tuple(e["colour_gains"]) if fixed and e.get("colour_gains") else (1.8, 1.6),
            "ColourTemperature": 5000,
        }
        return frame

    def capture_raw_dng(self, path: str) -> dict:
        raise NotImplementedError("mock camera has no raw sensor data")

    def set_exposure(self, settings: dict) -> None:
        self.exposure = normalize_exposure(settings)

    def close(self) -> None:  # pragma: no cover - 无资源可释放
        pass


def _make_backend() -> _Backend:
    """优先真相机,失败则回退到 MockCamera。

    设 PLATESCOPE_FORCE_MOCK=1 可强制用 MockCamera —— 相机坏了/没接时,照样能用
    合成帧干跑运动 (如巡扫 timelapse 的空跑验证),不被真相机的超时拖住。
    """
    if os.environ.get("PLATESCOPE_FORCE_MOCK"):
        _log("[camera] PLATESCOPE_FORCE_MOCK 已设置 → 使用 MockCamera")
        return MockCamera()
    try:
        return PiCameraBackend()
    except Exception as exc:  # picamera2 缺失 / 无相机硬件
        _log(f"[camera] picamera2 不可用 ({exc.__class__.__name__}), 使用 MockCamera")
        return MockCamera()


class CameraController:
    """线程安全的相机封装。

    捕获和模式切换都加锁:预览串流和 REST 拍照可能并发访问同一个相机,
    libcamera 不允许并发 reconfigure。
    """

    def __init__(self, backend: _Backend | None = None) -> None:
        self._backend = backend if backend is not None else _make_backend()
        self._lock = threading.Lock()
        self.is_mock = isinstance(self._backend, MockCamera)
        # 有意的模拟 (PLATESCOPE_FORCE_MOCK 空跑) 和「真相机起不来被动回退」要区分开:
        # 前者的帧可以存,后者的帧是假数据,timelapse 必须拒存。
        self.forced_mock = (
            self.is_mock and backend is None and bool(os.environ.get("PLATESCOPE_FORCE_MOCK"))
        )
        self.roi_active = False
        self._fails = 0  # 连续抓取失败计数,用于软性自愈

    @property
    def kind(self) -> str:
        """picamera2 / mock (被动回退,帧不可信) / mock-forced (有意空跑)。"""
        if not self.is_mock:
            return "picamera2"
        return "mock-forced" if self.forced_mock else "mock"

    def capture_array(self, preview: bool = False) -> np.ndarray:
        """拍一帧返回 BGR numpy array。preview=True 用低分辨率 (lores)。

        单一相机配置,不再切模式。若连续多次抓取失败 (相机返回错误的软卡死),
        自动重建相机后端自愈;真正的 C 层 hang 由 systemd 的 Restart 兜底。
        """
        with self._lock:
            try:
                frame = self._backend.capture_array(preview)
                self._fails = 0
                return frame
            except Exception:
                self._fails += 1
                if not self.is_mock and self._fails >= 3:
                    _log(f"[camera] 连续 {self._fails} 次抓取失败,重建相机后端自愈…")
                    exp = getattr(self._backend, "exposure", AUTO_EXPOSURE)
                    try:
                        self._backend.close()
                    except Exception:
                        pass
                    # 运行中只重建真相机,绝不退回 MockCamera:否则之后每帧都「成功」返回
                    # 合成图,timelapse 会把假图当真实数据存下来,看门狗也看不出异常。
                    # 重建失败就继续报错,交给看门狗 / systemd 重启服务。
                    try:
                        self._backend = PiCameraBackend()
                        self._restore_exposure(exp)
                    except Exception as exc:
                        _log(f"[camera] 重建真相机失败 ({exc.__class__.__name__}),继续报错等待重启")
                    self._fails = 0
                raise

    def capture_full(self) -> np.ndarray:
        """12MP 全分辨率静帧 (临时切传感器模式,拍完切回)。BGR。

        切模式中途出错时相机处在未知配置,不等连续 3 次失败,立刻重建真相机再抛错。
        切模式会把硬件 ROI 复位成全画面。
        """
        with self._lock:
            try:
                frame = self._backend.capture_full()
                self._fails = 0
                return frame
            except Exception:
                if not self.is_mock:
                    _log("[camera] 12MP 拍摄失败,重建相机后端…")
                    exp = getattr(self._backend, "exposure", AUTO_EXPOSURE)
                    try:
                        self._backend.close()
                    except Exception:
                        pass
                    try:
                        self._backend = PiCameraBackend()
                        self._restore_exposure(exp)
                    except Exception as exc:
                        _log(f"[camera] 重建真相机失败 ({exc.__class__.__name__}),继续报错等待重启")
                raise
            finally:
                self.roi_active = False

    # ── 曝光设置 ──
    def _restore_exposure(self, exp: dict) -> None:
        """重建相机后把用户的曝光设置带过去 (新后端默认是全自动)。失败只记日志。"""
        if exp and exp != AUTO_EXPOSURE:
            try:
                self._backend.set_exposure(exp)
            except Exception as e:  # noqa: BLE001
                _log(f"[camera] 重建后恢复曝光设置失败 ({e!r})")

    @property
    def exposure(self) -> dict:
        return dict(getattr(self._backend, "exposure", AUTO_EXPOSURE))

    @property
    def last_capture(self) -> dict:
        """最近一次静帧 (3MP main / 12MP) 的曝光、增益、白平衡等,写进拍摄记录用。"""
        return summarize_metadata(getattr(self._backend, "last_metadata", {}), self.exposure)

    def set_exposure(self, settings: dict) -> dict:
        """设置曝光模式;不合法抛 ValueError。返回规范化后的设置。"""
        s = normalize_exposure(settings)
        with self._lock:
            self._backend.set_exposure(s)
        return dict(s)

    def meter_and_lock(self, exposure_multiple_us: int | None = None, settle_frames: int = 15) -> dict:
        """先用自动曝光/白平衡测一次光 (拍一张 12MP),再把测到的值固定下来。

        降噪/锐化设置保持不变。返回新的 (固定) 设置;出错时恢复原设置再抛错。
        """
        with self._lock:
            prev = dict(self._backend.exposure)
            try:
                self._backend.set_exposure({"mode": "auto", "denoise": prev.get("denoise", "auto"),
                                            "sharpness": prev.get("sharpness")})
                for _ in range(settle_frames):        # 让自动曝光/白平衡收敛
                    self._backend.capture_array(preview=True)
                self._backend.capture_full()
                md = self._backend.last_metadata or {}
                if "ExposureTime" not in md or "AnalogueGain" not in md:
                    raise RuntimeError("camera returned no exposure metadata")
                s = normalize_exposure({
                    "mode": "fixed",
                    "exposure_us": md["ExposureTime"],
                    "gain": min(16.0, max(1.0, float(md["AnalogueGain"]))),
                    "colour_gains": list(md["ColourGains"]) if md.get("ColourGains") else None,
                    "exposure_multiple_us": exposure_multiple_us,
                    "denoise": prev.get("denoise", "auto"),
                    "sharpness": prev.get("sharpness"),
                })
                self._backend.set_exposure(s)
                return dict(s)
            except Exception:
                try:
                    self._backend.set_exposure(prev)
                except Exception:  # noqa: BLE001
                    pass
                raise
            finally:
                self.roi_active = False

    def capture_raw_dng(self, path: str) -> dict:
        """12MP 原始 Bayer 数据存成 DNG (不经 ISP)。返回这帧的精简元数据。"""
        with self._lock:
            try:
                self._backend.capture_raw_dng(path)
                return self.last_capture
            finally:
                self.roi_active = False

    def set_roi(self, cx: float, cy: float, r: float) -> None:
        """硬件数字变焦到某个孔 (供实时高清单孔检视)。"""
        with self._lock:
            self._backend.set_roi(cx, cy, r)
            self.roi_active = True

    def clear_roi(self) -> None:
        with self._lock:
            self._backend.clear_roi()
            self.roi_active = False

    def measure_motion(
        self, cx: float, cy: float, r: float, duration: float = 8.0
    ) -> tuple[list[float], "np.ndarray", "np.ndarray | None"]:
        """对某个孔抓一段高帧率序列,返回 (times, 下采样灰度帧堆叠, 代表帧).

        全程持锁独占相机 (预览会暂停几秒),保证帧率均匀。先切到预览(ROI)模式、
        锁死曝光、丢掉过渡帧,再尽快连续抓帧。返回每帧的小灰度图 (~100x75) 供
        beat.analyze 做 PCA/运动分析;代表帧供前端显示「实际测量的区域」。
        """
        times: list[float] = []
        frames: list[np.ndarray] = []
        patch: np.ndarray | None = None
        with self._lock:
            self._backend.configure_preview()
            # 全画面先曝光稳定几帧,再锁死曝光 (避免裁孔后自动测光的亮度阶跃)
            for _ in range(4):
                self._backend.capture_array(True)
            self._backend.lock_exposure()
            self._backend.set_roi(cx, cy, r)
            self.roi_active = True
            try:
                # 丢掉 ROI 刚生效后的过渡帧 (~0.6s)
                t_settle = time.perf_counter()
                while time.perf_counter() - t_settle < 0.6:
                    self._backend.capture_array(True)
                t0 = time.perf_counter()
                while time.perf_counter() - t0 < duration:
                    frame = self._backend.capture_array(True)
                    if patch is None:
                        patch = frame.copy()  # 代表帧:实际测量的孔区域
                    small = cv2.resize(frame, (100, 75))
                    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                    times.append(time.perf_counter() - t0)
                    frames.append(gray)
            finally:
                self._backend.clear_roi()
                self._backend.unlock_exposure()
                self.roi_active = False
        return times, np.array(frames, dtype=np.float32), patch

    def capture(self, path: str, preview: bool = False) -> str:
        """拍一帧并写到指定路径 (JPEG/TIFF 由扩展名决定)。"""
        frame = self.capture_array(preview=preview)
        if not cv2.imwrite(path, frame):
            raise IOError(f"无法写入图像: {path}")
        return path

    def close(self) -> None:
        with self._lock:
            self._backend.close()
