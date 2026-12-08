// 后端 API 封装。
//
// API 目标地址是可配置的:
//   - 浏览器从 Pi 提供页面时:base = ""(同源,相对路径)。
//   - Electron 桌面 App 里:页面是本地加载的,必须用绝对地址指到 Pi,
//     例如 http://raspberrypi.local:8000 —— 存在 localStorage,可在设置里改。

export function apiBase() {
  if (typeof window !== "undefined") {
    // Electron preload 可注入默认地址
    if (window.desktop && window.desktop.defaultApiBase && !localStorage.getItem("platescope_api_base")) {
      return window.desktop.defaultApiBase.replace(/\/+$/, "");
    }
    const saved = localStorage.getItem("platescope_api_base");
    if (saved) return saved.replace(/\/+$/, "");
  }
  return "";
}

export function setApiBase(url) {
  const clean = (url || "").replace(/\/+$/, "");
  localStorage.setItem("platescope_api_base", clean);
  // 桌面 App:同时持久化到主进程,重启后自动用同一地址(不依赖 localStorage 存活)
  if (typeof window !== "undefined" && window.desktop && window.desktop.setApiBase) {
    window.desktop.setApiBase(clean);
  }
}

export function isDesktop() {
  return typeof window !== "undefined" && !!window.desktop;
}

const u = (path) => apiBase() + path;

export async function getStatus() {
  const r = await fetch(u("/api/status"));
  return r.json();
}

// 曝光设置 (Pi 端保存,重启后照旧)。settings: {mode:"auto"} 或 {mode:"fixed", exposure_us, gain, colour_gains}
export async function getExposure() {
  const r = await fetch(u("/api/camera/exposure"));
  if (!r.ok) throw new Error(`exposure unavailable (HTTP ${r.status})`);
  return r.json();
}

export async function setExposure(settings) {
  const r = await fetch(u("/api/camera/exposure"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(settings),
  });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
  return r.json();
}

// 自动测一次光 (拍一张 12MP) 再把曝光和白平衡固定下来
export async function lockExposure(multipleUs) {
  const qs = multipleUs ? `?exposure_multiple_us=${multipleUs}` : "";
  const r = await fetch(u(`/api/camera/exposure/lock${qs}`), { method: "POST" });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
  return r.json();
}

export async function capture() {
  const r = await fetch(u("/api/capture"));
  if (!r.ok) throw new Error("capture failed");
  return r.json();
}

export async function getWells() {
  const r = await fetch(u("/api/wells"));
  return r.json();
}

export async function saveFrame(experiment) {
  const r = await fetch(u(`/api/save?experiment=${encodeURIComponent(experiment)}`), {
    method: "POST",
  });
  if (!r.ok) throw new Error((await r.json()).detail || "save failed");
  return r.json();
}

export async function startTimelapse(experiment, interval) {
  const r = await fetch(
    u(`/api/timelapse/start?experiment=${encodeURIComponent(experiment)}&interval=${interval}`),
    { method: "POST" }
  );
  return r.json();
}

export async function stopTimelapse(experiment) {
  const r = await fetch(
    u(`/api/timelapse/stop?experiment=${encodeURIComponent(experiment)}`),
    { method: "POST" }
  );
  return r.json();
}

// 全分辨率单孔静帧 (分支 B:轮询刷新,最高清晰度)
export const wellSnapshotUrl = (cx, cy, r) =>
  u(`/api/well/snapshot?cx=${cx.toFixed(5)}&cy=${cy.toFixed(5)}&r=${r.toFixed(5)}&t=${Date.now()}`);

// 跳动检测 (F16):抓一段高帧率序列分析收缩频率。期间相机独占,预览暂停。
export async function detectBeat(cx, cy, r, duration = 8) {
  const res = await fetch(
    u(`/api/well/beat?cx=${cx.toFixed(5)}&cy=${cy.toFixed(5)}&r=${r.toFixed(5)}&duration=${duration}`),
    { method: "POST" }
  );
  if (!res.ok) {
    let detail = "beat detection failed";
    try {
      detail = (await res.json()).detail || detail;
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new Error(detail);
  }
  return res.json();
}

// 实时预览硬件数字变焦 (单孔高清检视)
export async function setPreviewRoi(cx, cy, r) {
  await fetch(
    u(`/api/preview/roi?cx=${cx.toFixed(5)}&cy=${cy.toFixed(5)}&r=${r.toFixed(5)}`),
    { method: "POST" }
  );
}

export async function clearPreviewRoi() {
  await fetch(u("/api/preview/roi/clear"), { method: "POST" });
}

export async function listExperiments() {
  const r = await fetch(u("/api/experiments"));
  return r.json();
}

export async function listFrames(name) {
  const r = await fetch(u(`/api/experiments/${encodeURIComponent(name)}/frames`));
  return r.json();
}

// 最近一帧的原始图 (用于保存到 PC,不重新拍摄)
export const frameLatestUrl = () => u(`/api/frame/latest?t=${Date.now()}`);

// 返回 { blob, camera }:camera 是拍这帧时的相机 (X-Camera;旧版后端没有 → null)。
export async function fetchLatestFrameBlob() {
  const r = await fetch(frameLatestUrl());
  if (!r.ok) throw new Error("no buffered frame");
  return { blob: await r.blob(), camera: r.headers.get("X-Camera") };
}

// 强制新拍一帧 (fresh=true,不做孔位检测) —— 供定时拍摄用。返回 { blob, camera }。
// camera 来自响应头 X-Camera:picamera2 / mock-forced (有意空跑) / mock (真相机没起来,
// 后端被动回退成合成图)。mock 直接抛错 —— 绝不能把合成图当实验数据存下来。
// 旧版后端没有这个头 → camera 为 null,照常放行。
// 带超时:相机卡死时不让这次抓取无限挂起(否则会拖住整个定时任务)。
// buffer=false:这帧不进 Pi 的缓存,不覆盖用户刚拍、还没保存的那一帧。
export async function freshFrame(timeoutMs = 30000) {
  const ctrl = new AbortController();
  const to = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(
      u(`/api/plate/image?annotate=false&fresh=true&buffer=false&t=${Date.now()}`),
      { signal: ctrl.signal }
    );
    if (!r.ok) throw new Error("capture failed");
    const camera = r.headers.get("X-Camera");
    if (camera === "mock") {
      throw new Error(
        "camera fell back to MockCamera (real camera not working) — frame NOT saved"
      );
    }
    return { blob: await r.blob(), camera };
  } catch (e) {
    // 把 AbortController 那句难懂的 "signal is aborted without reason" 换成人话:
    // 这次抓取超过 timeoutMs 没回来(多半是网络抖动/相机卡了一下),本帧跳过、下轮继续。
    if (e && e.name === "AbortError") {
      throw new Error(
        `capture timed out (>${Math.round(timeoutMs / 1000)}s) — network or camera stalled; skipped this frame`
      );
    }
    throw e;
  } finally {
    clearTimeout(to);
  }
}

// 图像 URL (带 cache-buster)
export const plateImageUrl = (annotate = false) =>
  u(`/api/plate/image?annotate=${annotate}&t=${Date.now()}`);
export const wellImageUrl = (label) =>
  u(`/api/well/${encodeURIComponent(label)}/image?t=${Date.now()}`);

// 按归一化坐标裁剪 (手动网格的单孔放大)。r 放大一点带点余量。
export const cropUrl = (cx, cy, r) =>
  u(`/api/crop?cx=${cx.toFixed(5)}&cy=${cy.toFixed(5)}&r=${(r * 1.3).toFixed(5)}&t=${Date.now()}`);
export const frameUrl = (exp, frame) =>
  u(`/api/experiments/${encodeURIComponent(exp)}/frames/${encodeURIComponent(frame)}`);

// ── 运动平台 (CoreXY + Z, 通过 Moonraker) ──

export async function stageStatus() {
  const r = await fetch(u("/api/stage/status"));
  return r.json();
}

async function stagePost(path) {
  const r = await fetch(u(path), { method: "POST" });
  if (!r.ok) {
    let detail = "stage command failed";
    try {
      detail = (await r.json()).detail || detail;
    } catch {
      /* 非 JSON 错误体忽略 */
    }
    throw new Error(detail);
  }
  return r.json();
}

export const stageJog = (axis, distance, feed = 600) =>
  stagePost(`/api/stage/jog?axis=${axis}&distance=${distance}&feed=${feed}`);

export function stageMove({ x, y, z, feed = 1200 }) {
  const p = new URLSearchParams();
  if (x != null) p.set("x", x);
  if (y != null) p.set("y", y);
  if (z != null) p.set("z", z);
  p.set("feed", feed);
  return stagePost(`/api/stage/move?${p.toString()}`);
}

// 不 home 也能动:把当前位置声明为已知坐标 (默认量程中点) 并标记已 home,之后 jog 即可用。
export function stageForcePosition({ x, y, z } = {}) {
  const p = new URLSearchParams();
  if (x != null) p.set("x", x);
  if (y != null) p.set("y", y);
  if (z != null) p.set("z", z);
  const qs = p.toString();
  return stagePost(`/api/stage/force_position${qs ? "?" + qs : ""}`);
}

export const stageHome = (axes = "XYZ") =>
  stagePost(`/api/stage/home?axes=${axes}`);
// 等待运动队列清空 (M400) —— 巡扫每步移动后等停稳再拍。
export const stageWait = () => stagePost("/api/stage/wait");
export const stageStop = () => stagePost("/api/stage/stop");
export const stageFirmwareRestart = () =>
  stagePost("/api/stage/firmware_restart");

// 自动对准:相机↔平台标定 (一次性) 和自动找板 (A1 在画面里时,定位 A1/A12/H1)
export async function alignCalibration() {
  const r = await fetch(u("/api/align/calibration"));
  return r.json(); // 未标定时为 {}
}
// 标定相机:Pi 先把 Z 全行程扫一遍找焦点,再走 X/Y。fmt (24/48/96) 让 Pi 用板子孔距核对结果。
export const alignCalibrate = (fmt) =>
  stagePost(fmt ? `/api/align/calibrate?fmt=${fmt}` : "/api/align/calibrate");
export const plateFind = (fmt) => stagePost(`/api/plate/find?fmt=${fmt}`);

// 一键拍全板:开拍前自检 (没回零会自动回零)
export const scanPreflight = () => stagePost("/api/scan/preflight");

// 每圈开拍前的板角核验:走到地图上的 A1,看外侧两个方向是不是板外。
// 返回 {ok, reason, a1_error_mm, edge_check};旧版 Pi 没有这个接口 (404) → null (= 没核验)。
export async function scanVerifyCorner(params, timeoutMs = 120000) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null) qs.set(k, v);
  const ctrl = new AbortController();
  const to = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(u(`/api/scan/verify_corner?${qs.toString()}`), {
      method: "POST",
      signal: ctrl.signal,
    });
    if (r.status === 404) return null;
    if (!r.ok) {
      let detail = `corner check failed (HTTP ${r.status})`;
      try {
        detail = (await r.json()).detail || detail;
      } catch {
        /* 非 JSON 错误体 */
      }
      throw new Error(detail);
    }
    return r.json();
  } catch (e) {
    if (e && e.name === "AbortError") throw new Error(`corner check timed out (>${Math.round(timeoutMs / 1000)}s)`);
    throw e;
  } finally {
    clearTimeout(to);
  }
}

// 拍一格 (对正 + 按需对焦 + 全分辨率照片)。返回 { blob, info, camera }:
// info 来自 X-Shot 头 (最终高度 z、对焦是否运行、对正修正量等)。mock 相机的帧直接报错。
export async function scanShot(params, timeoutMs = 180000) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null) qs.set(k, v);
  const ctrl = new AbortController();
  const to = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(u(`/api/scan/shot?${qs.toString()}`), {
      method: "POST",
      signal: ctrl.signal,
    });
    if (!r.ok) {
      let detail = `shot failed (HTTP ${r.status})`;
      try {
        detail = (await r.json()).detail || detail;
      } catch {
        /* 非 JSON 错误体 */
      }
      throw new Error(detail);
    }
    const camera = r.headers.get("X-Camera");
    if (camera === "mock") {
      throw new Error("camera fell back to MockCamera (real camera not working) — frame NOT saved");
    }
    let info = {};
    try {
      info = JSON.parse(r.headers.get("X-Shot") || "{}");
    } catch {
      /* 信息解析失败不影响照片 */
    }
    return { blob: await r.blob(), info, camera };
  } catch (e) {
    if (e && e.name === "AbortError") {
      throw new Error(`shot timed out (>${Math.round(timeoutMs / 1000)}s)`);
    }
    throw e;
  } finally {
    clearTimeout(to);
  }
}

// 自动对焦:以当前 Z 为中心 ±z_range 小步扫描找清晰度峰值,返回 {best_z, curve}
export function stageAutofocus({ z_range = 1.0, step = 0.1, feed = 120, cx, cy, r } = {}) {
  const p = new URLSearchParams({ z_range, step, feed });
  if (cx != null) p.set("cx", cx);
  if (cy != null) p.set("cy", cy);
  if (r != null) p.set("r", r);
  return stagePost(`/api/autofocus?${p.toString()}`);
}

// WebSocket 预览。onClose 可选:socket 断开/出错时回调,供上层自动重连。
export function openPreview(onFrame, onClose) {
  const base = apiBase();
  let wsUrl;
  if (base) {
    wsUrl = base.replace(/^http/, "ws") + "/ws/preview";
  } else {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    wsUrl = `${proto}://${location.host}/ws/preview`;
  }
  const ws = new WebSocket(wsUrl);
  ws.binaryType = "blob";
  ws.onmessage = (ev) => onFrame(URL.createObjectURL(ev.data));
  if (onClose) ws.onclose = onClose;
  return ws;
}
