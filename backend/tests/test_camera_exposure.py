"""曝光设置:校验、下发给相机的控件、12MP 切模式时不丢设置、跳动检测后不变回自动、元数据记录。"""

import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import camera  # noqa: E402
from camera import (AUTO_EXPOSURE, CameraController, MockCamera, exposure_controls,  # noqa: E402
                    normalize_exposure, summarize_metadata)


# ── 校验 ──

def test_default_is_auto():
    assert normalize_exposure(None) == AUTO_EXPOSURE
    assert normalize_exposure({}) == AUTO_EXPOSURE


def test_fixed_needs_exposure_and_gain():
    with pytest.raises(ValueError):
        normalize_exposure({"mode": "fixed", "gain": 1.0})
    with pytest.raises(ValueError):
        normalize_exposure({"mode": "fixed", "exposure_us": 10000})


@pytest.mark.parametrize("bad", [
    {"mode": "manual"},
    {"mode": "fixed", "exposure_us": 10, "gain": 1.0},
    {"mode": "fixed", "exposure_us": 2_000_000, "gain": 1.0},
    {"mode": "fixed", "exposure_us": 10000, "gain": 0.5},
    {"mode": "fixed", "exposure_us": 10000, "gain": 40},
    {"mode": "fixed", "exposure_us": 10000, "gain": 1, "colour_gains": [2.0]},
    {"mode": "fixed", "exposure_us": 10000, "gain": 1, "colour_gains": [2.0, 50]},
    {"denoise": "strong"},
    {"sharpness": -1},
])
def test_rejects_bad_settings(bad):
    with pytest.raises(ValueError):
        normalize_exposure(bad)


def test_exposure_rounded_to_led_period():
    s = normalize_exposure({"mode": "fixed", "exposure_us": 20400, "gain": 1.0, "exposure_multiple_us": 1000})
    assert s["exposure_us"] == 20000 and s["exposure_multiple_us"] == 1000
    s = normalize_exposure({"mode": "fixed", "exposure_us": 300, "gain": 1.0, "exposure_multiple_us": 1000})
    assert s["exposure_us"] == 1000   # 至少一个周期


# ── 控件 ──

def test_controls_fixed_with_white_balance():
    s = normalize_exposure({"mode": "fixed", "exposure_us": 20000, "gain": 2.0, "colour_gains": [2.1, 1.7]})
    core, opt = exposure_controls(s, video=True)
    assert core["AeEnable"] is False and core["AwbEnable"] is False
    assert core["ExposureTime"] == 20000 and core["AnalogueGain"] == 2.0
    assert core["ColourGains"] == (2.1, 1.7)
    assert core["FrameDurationLimits"] == (camera.VIDEO_FRAME_US, camera.VIDEO_FRAME_US)
    assert opt == {"NoiseReductionMode": 1, "Sharpness": 1.0}   # 常驻配置恢复默认


def test_controls_long_exposure_stretches_video_frames():
    s = normalize_exposure({"mode": "fixed", "exposure_us": 100000, "gain": 1.0})
    core, _ = exposure_controls(s, video=True)
    assert core["FrameDurationLimits"] == (102000, 102000)
    assert core["AwbEnable"] is True    # 没给白平衡增益 → 白平衡仍自动
    core, _ = exposure_controls(s, video=False)
    assert "FrameDurationLimits" not in core   # 12MP 静帧配置自己允许长曝光


def test_controls_denoise_off_and_sharpness():
    s = normalize_exposure({"denoise": "off", "sharpness": 0})
    core, opt = exposure_controls(s, video=False)
    assert core == {"AeEnable": True, "AwbEnable": True}
    assert opt == {"NoiseReductionMode": 0, "Sharpness": 0.0}


def test_still_mode_always_resets_sharpness_to_default():
    # 实机:Sharpness 不随 configure 复位,不下发就沿用上次的值
    s = normalize_exposure({"mode": "fixed", "exposure_us": 20000, "gain": 1.0})
    _, opt = exposure_controls(s, video=False)
    assert opt == {"Sharpness": 1.0}   # 降噪由静帧配置自己的默认 (high_quality) 复位


def test_summarize_metadata():
    md = {"ExposureTime": 12345, "AnalogueGain": 1.23456, "DigitalGain": 1.0, "ColourGains": (2.1234, 1.6789),
          "ColourTemperature": 4500, "Lux": 321.04, "FrameDuration": 33333, "SensorTimestamp": 99}
    out = summarize_metadata(md, {"mode": "fixed", "denoise": "off", "sharpness": None})
    assert out == {"exposure_us": 12345, "gain": 1.235, "digital_gain": 1.0, "colour_gains": [2.123, 1.679],
                   "colour_temp_k": 4500, "lux": 321.0, "frame_us": 33333, "sensor_ts_ns": 99,
                   "exposure_mode": "fixed", "denoise": "off"}
    assert summarize_metadata(None) == {}


# ── 真后端 (假 picamera2) ──

class _Req:
    def __init__(self, cam):
        self.cam = cam

    def make_array(self, name):
        size = self.cam.cfg["still"] if isinstance(self.cam.cfg, dict) and "still" in self.cam.cfg else (2028, 1520)
        return np.zeros((size[1], size[0], 3), np.uint8)

    def get_metadata(self):
        return {"ExposureTime": self.cam.controls.get("ExposureTime", 15000),
                "AnalogueGain": self.cam.controls.get("AnalogueGain", 1.5), "ColourGains": (2.0, 1.5)}

    def save_dng(self, path):
        Path(path).write_bytes(b"DNG")
        self.cam.log.append("dng")

    def release(self):
        self.cam.log.append("release")


class _Picam:
    def __init__(self):
        self.log, self.cfg, self.controls = [], {"video": True}, {}

    def create_still_configuration(self, **kw):
        return {"still": kw["main"]["size"]}

    def stop(self):
        self.log.append("stop")

    def configure(self, cfg):
        self.cfg = cfg
        self.controls = {}          # configure 带回配置自己的默认控件
        self.log.append(("configure", "still" if "still" in cfg else "video"))

    def start(self):
        self.log.append("start")

    def set_controls(self, c):
        self.controls.update(c)
        self.log.append(("set", tuple(sorted(c))))

    def capture_metadata(self):
        self.log.append("skip")
        return {}

    def capture_request(self):
        return _Req(self)

    def capture_array(self, name="main"):
        return np.zeros((10, 10, 3), np.uint8)


def _backend():
    be = object.__new__(camera.PiCameraBackend)   # 不跑 __init__ (开发机上没有 picamera2)
    be._cam, be._cfg, be._full_cfg, be._lores = _Picam(), {"video": True}, None, True
    return be


FIXED = {"mode": "fixed", "exposure_us": 20000, "gain": 2.0, "colour_gains": [2.1, 1.7]}


def test_full_capture_keeps_fixed_exposure_in_both_modes():
    be = _backend()
    be.set_exposure(FIXED)
    be._cam.log.clear()
    be.capture_full()
    log = be._cam.log
    i_still = log.index(("configure", "still"))
    i_start = log.index("start", i_still)
    assert any(isinstance(e, tuple) and e[0] == "set" and "ExposureTime" in e[1] for e in log[i_still:i_start])
    i_video = log.index(("configure", "video"))
    assert any(isinstance(e, tuple) and e[0] == "set" and "ExposureTime" in e[1] for e in log[i_video:])
    assert be._cam.controls["ExposureTime"] == 20000 and be._cam.controls["AeEnable"] is False
    assert be.last_metadata["ExposureTime"] == 20000          # 元数据来自同一个 request
    assert log.count("skip") == camera.FULL_SKIP_FRAMES


def test_auto_mode_does_not_touch_controls_on_full_capture():
    be = _backend()
    be.capture_full()
    assert not any(isinstance(e, tuple) and e[0] == "set" for e in be._cam.log)


def test_still_capture_records_metadata():
    be = _backend()
    be.capture_array(preview=False)
    assert be.last_metadata["ExposureTime"] == 15000


def test_beat_unlock_returns_to_fixed_not_auto():
    be = _backend()
    be.set_exposure(FIXED)
    be.unlock_exposure()
    assert be._cam.controls["AeEnable"] is False and be._cam.controls["ExposureTime"] == 20000


def test_raw_dng_written_and_camera_switched_back(tmp_path):
    be = _backend()
    p = tmp_path / "x.dng"
    md = be.capture_raw_dng(str(p))
    assert p.read_bytes() == b"DNG" and md["ExposureTime"] == 15000
    assert be._cam.log[-2:] == [("configure", "video"), "start"]


def test_optional_control_failure_does_not_break_exposure():
    be = _backend()
    orig = be._cam.set_controls

    def picky(c):
        if "NoiseReductionMode" in c:
            raise RuntimeError("Control NoiseReductionMode is not advertised")
        orig(c)
    be._cam.set_controls = picky
    be.set_exposure({**FIXED, "denoise": "off"})
    assert be._cam.controls["ExposureTime"] == 20000


# ── 控制器 (MockCamera) ──

def test_controller_meter_and_lock_uses_metered_values():
    ctrl = CameraController(MockCamera())
    s = ctrl.meter_and_lock(exposure_multiple_us=1000)
    assert s["mode"] == "fixed" and s["exposure_us"] == 10000 and s["gain"] == 1.0
    assert s["colour_gains"] == [1.8, 1.6] and s["exposure_multiple_us"] == 1000
    assert ctrl.exposure == s


def test_controller_lock_keeps_denoise_choice():
    ctrl = CameraController(MockCamera())
    ctrl.set_exposure({"denoise": "off", "sharpness": 0})
    s = ctrl.meter_and_lock()
    assert s["denoise"] == "off" and s["sharpness"] == 0.0


def test_controller_last_capture_reflects_fixed_settings():
    ctrl = CameraController(MockCamera())
    ctrl.set_exposure(FIXED)
    ctrl.capture_full()
    cap = ctrl.last_capture
    assert cap["exposure_us"] == 20000 and cap["gain"] == 2.0 and cap["exposure_mode"] == "fixed"


def test_rebuilt_camera_keeps_exposure_settings(monkeypatch):
    built = []

    class _New(MockCamera):
        def __init__(self):
            super().__init__()
            built.append(self)

    class _Broken(MockCamera):
        def capture_full(self):
            raise RuntimeError("Camera frontend has timed out!")

    monkeypatch.setattr(camera, "PiCameraBackend", _New)
    broken = _Broken()
    ctrl = CameraController(broken)
    ctrl.is_mock = False            # 当成真相机:失败时会重建
    ctrl.set_exposure(FIXED)
    with pytest.raises(RuntimeError):
        ctrl.capture_full()
    assert built and ctrl.exposure["exposure_us"] == 20000


# ── 接口 ──

def _client():
    pytest.importorskip("httpx")
    if os.environ.get("PLATESCOPE_FORCE_MOCK"):
        pytest.skip("expects the passive MockCamera fallback")
    from fastapi.testclient import TestClient
    import main
    return TestClient(main.app), main


def test_api_set_and_get_exposure_persists(tmp_path, monkeypatch):
    client, main = _client()
    monkeypatch.setattr(main, "EXPOSURE_FILE", tmp_path / "camera_exposure.json")
    try:
        r = client.post("/api/camera/exposure", json={"mode": "fixed", "exposure_us": 20400, "gain": 1,
                                                       "exposure_multiple_us": 1000, "denoise": "off"})
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["exposure_us"] == 20000
        saved = json.loads((tmp_path / "camera_exposure.json").read_text())
        assert saved["mode"] == "fixed" and saved["denoise"] == "off"
        assert client.get("/api/camera/exposure").json()["settings"]["exposure_us"] == 20000
        assert client.post("/api/camera/exposure", json={"mode": "fixed"}).status_code == 400
    finally:
        main.camera.set_exposure({"mode": "auto"})


def test_api_full_image_carries_capture_header(tmp_path, monkeypatch):
    client, main = _client()
    r = client.get("/api/plate/image?full=true&buffer=false")
    assert r.status_code == 200
    cap = json.loads(r.headers["X-Capture"])
    assert cap["exposure_mode"] == "auto" and "exposure_us" in cap


def test_api_lock_and_raw_refuse_passive_mock():
    client, _ = _client()
    assert client.post("/api/camera/exposure/lock").status_code == 400
    assert client.get("/api/plate/raw").status_code == 400
