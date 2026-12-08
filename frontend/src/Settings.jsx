import React from "react";
import { useI18n } from "./i18n.jsx";
import { apiBase, setApiBase, isDesktop, getExposure, setExposure, lockExposure } from "./api";

// 系统设置 / 状态面板。LED 控制 (F14) 等 Phase 2 功能先占位。
export default function Settings({ status, onReconnect }) {
  const { t } = useI18n();
  const [addr, setAddr] = React.useState(apiBase());
  const connected = !!status;

  const connect = () => {
    setApiBase(addr);
    onReconnect && onReconnect();
  };

  return (
    <div className="space-y-2 rounded-lg border border-slate-700 p-4 text-sm">
      <h3 className="text-lg font-semibold">{t("systemStatus")}</h3>

      <div className="flex justify-between">
        <span className="text-slate-400">{t("connection")}</span>
        <span className={connected ? "text-green-400" : "text-red-400"}>
          {connected ? t("connected") : t("disconnected")}
        </span>
      </div>

      {/* 桌面 App 才需要手动指定 Pi 地址;浏览器同源不需要 */}
      {isDesktop() && (
        <div className="flex gap-2">
          <input
            className="flex-1 rounded bg-slate-800 px-2 py-1 text-xs"
            value={addr}
            onChange={(e) => setAddr(e.target.value)}
            placeholder="http://raspberrypi.local:8000"
          />
          <button
            onClick={connect}
            className="rounded bg-blue-600 px-2 py-1 text-xs hover:bg-blue-500"
          >
            {t("connect")}
          </button>
        </div>
      )}

      <div className="flex justify-between">
        <span className="text-slate-400">{t("camera")}</span>
        <span className={status?.camera === "mock" ? "text-orange-400" : "text-green-400"}>
          {status?.camera === "mock" ? t("cameraMock") : t("cameraReal")}
        </span>
      </div>
      {connected && <ExposureRow t={t} />}
      <div className="flex justify-between">
        <span className="text-slate-400">{t("serverTime")}</span>
        <span>{status?.time ? new Date(status.time).toLocaleTimeString() : "—"}</span>
      </div>
      <div className="flex justify-between">
        <span className="text-slate-400">{t("runningJobsCount")}</span>
        <span>{status?.jobs?.length ?? 0}</span>
      </div>
      <div className="pt-2 text-xs text-slate-500">{t("phase2Note")}</div>
    </div>
  );
}

// LED 灯板固件开机就固定 1000 µs 帧周期;锁定的曝光取它的整数倍,照片上就没有卷帘条纹
// (实测 2026-12-08:非整数倍 0.5–0.7 灰度级的条纹,整数倍时降到噪声水平)。
const LED_PERIOD_US = 1000;

// 曝光:显示当前模式;「测光并锁定」= 自动测一次光再固定 (延时拍摄前用);可关掉 ISP 降噪/锐化。
function ExposureRow({ t }) {
  const [info, setInfo] = React.useState(null); // {settings, last_capture} | {error}
  const [busy, setBusy] = React.useState(false);
  const load = React.useCallback(() => {
    getExposure().then(setInfo, (e) => setInfo({ error: e.message || String(e) }));
  }, []);
  React.useEffect(load, [load]);
  const run = async (fn) => {
    setBusy(true);
    try {
      setInfo({ ...(await fn()), last_capture: undefined });
      load();
    } catch (e) {
      setInfo((x) => ({ ...(x || {}), error: e.message || String(e) }));
    } finally {
      setBusy(false);
    }
  };
  if (!info) return null;
  if (!info.settings) {
    return (
      <div className="flex justify-between">
        <span className="text-slate-400">{t("exposure")}</span>
        <span className="text-slate-500">{t("exposureUnavailable")}</span>
      </div>
    );
  }
  const s = info.settings;
  const fixed = s.mode === "fixed";
  const raw = s.denoise === "off" && s.sharpness === 0;
  const desc = fixed
    ? `${t("exposureFixed")} · ${(s.exposure_us / 1000).toFixed(1)} ms · ×${s.gain}` +
      (s.colour_gains ? ` · WB ${s.colour_gains.join("/")}` : "")
    : t("exposureAuto");
  return (
    <div className="space-y-1">
      <div className="flex justify-between">
        <span className="text-slate-400">{t("exposure")}</span>
        <span className={fixed ? "text-green-400" : ""}>{desc}</span>
      </div>
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <button
          disabled={busy}
          onClick={() => run(() => lockExposure(LED_PERIOD_US))}
          className="rounded bg-blue-600 px-2 py-1 hover:bg-blue-500 disabled:opacity-50"
          title={t("exposureHint")}
        >
          {t("lockExposure")}
        </button>
        {fixed && (
          <button
            disabled={busy}
            onClick={() => run(() => setExposure({ mode: "auto", denoise: s.denoise, sharpness: s.sharpness }))}
            className="rounded bg-slate-700 px-2 py-1 hover:bg-slate-600 disabled:opacity-50"
          >
            {t("autoExposure")}
          </button>
        )}
        <label className="flex items-center gap-1 text-slate-400">
          <input
            type="checkbox"
            disabled={busy}
            checked={raw}
            onChange={(e) =>
              run(() =>
                setExposure({
                  ...s,
                  denoise: e.target.checked ? "off" : "auto",
                  sharpness: e.target.checked ? 0 : null,
                })
              )
            }
          />
          {t("ispRaw")}
        </label>
      </div>
      {info.error && <div className="text-xs text-red-400">{info.error}</div>}
    </div>
  );
}
