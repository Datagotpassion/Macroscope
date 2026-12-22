"""运动平台客户端:按命令类型的等待时间、行程未知时拒绝「声明坐标」。不连真的 Moonraker。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stage as stage_mod  # noqa: E402
from stage import StageController, StageError  # noqa: E402


class Recorder(StageController):
    """记下每个请求 (路径, 方法, 超时),状态查询返回给定的 toolhead。"""

    def __init__(self, toolhead=None, connected=True):
        super().__init__("http://test")
        self.calls = []
        self.toolhead = toolhead if toolhead is not None else {
            "position": [1, 2, 3, 0], "homed_axes": "xyz",
            "axis_minimum": [0, 0, 0, 0], "axis_maximum": [325, 230, 15, 0],
        }
        self.connected = connected
        self.save_variables = None  # 旧配置:Klipper 里没有 [save_variables]

    def _request(self, path, method, timeout=stage_mod._TIMEOUT):
        self.calls.append((path, method, timeout))
        if not self.connected:
            raise OSError("connection refused")
        if path.startswith("/printer/info"):
            return {"result": {"state": "ready"}}
        if path.startswith("/printer/objects/query"):
            status = {"toolhead": self.toolhead}
            if self.save_variables is not None:
                status["save_variables"] = {"variables": self.save_variables}
            return {"result": {"status": status}}
        return {"result": "ok"}

    def gcode_timeouts(self):
        return [t for p, _, t in self.calls if p.startswith("/printer/gcode/script")]


def test_homing_and_wait_moves_get_the_long_timeout():
    # 回零 / M400 要等动作真的做完:X 325 mm、回零 20 mm/s 就要十几秒,旧的 10 s 会误报超时
    st = Recorder()
    st.home("XY")
    st.wait_moves()
    assert st.gcode_timeouts() == [stage_mod.MOTION_TIMEOUT] * 2
    assert stage_mod.MOTION_TIMEOUT >= 60


def test_ordinary_gcode_and_status_keep_short_timeouts():
    st = Recorder()
    st.move(x=10, y=20)
    st.jog("X", 1.0)
    st.status()
    assert st.gcode_timeouts() == [stage_mod.GCODE_TIMEOUT] * 2
    assert all(t == stage_mod._TIMEOUT for p, _, t in st.calls if not p.startswith("/printer/gcode"))


def _scripts(st):
    from urllib.parse import unquote
    return [unquote(p.split("script=", 1)[1]) for p, _, _ in st.calls if "script=" in p]


def test_force_position_uses_the_middle_of_the_real_xy_travel_and_leaves_z_to_klipper():
    # Z 是永不回零的相机滑台:不给 z 时不乱设 (旧代码设成量程中点,会把记住的位置冲掉),
    # 交给 printer.cfg 的 _DECLARE_POSITION 沿用 Klipper 记住的 Z
    st = Recorder()
    st.force_position()
    assert _scripts(st) == ["_DECLARE_POSITION X=162.5 Y=115.0"]


def test_force_position_passes_an_explicit_z():
    st = Recorder()
    st.force_position(x=10, y=20, z=47.5)
    assert _scripts(st) == ["_DECLARE_POSITION X=10 Y=20 Z=47.5"]


def test_status_reports_the_saved_camera_z():
    st = Recorder()
    st.save_variables = {"camera_z": 55.5, "z_state": 1}
    assert st.status()["z_saved"] == {"z": 55.5, "state": 1}
    assert "save_variables=variables" in [p for p, _, _ in st.calls if "objects/query" in p][0]


def test_status_without_save_variables_has_no_saved_z():
    # 旧 printer.cfg 没有 [save_variables]:Klipper 忽略这个对象,z_saved = None
    assert Recorder().status()["z_saved"] is None


@pytest.mark.parametrize("toolhead", [
    {"position": [0, 0, 0, 0], "homed_axes": ""},                       # 查不到行程
    {"position": [0, 0, 0, 0], "homed_axes": "", "axis_maximum": None, "axis_minimum": None},
])
def test_force_position_refuses_when_travel_limits_are_unknown(toolhead):
    st = Recorder(toolhead=toolhead)
    with pytest.raises(StageError, match="axis limits unknown"):
        st.force_position()
    assert not [p for p, _, _ in st.calls if "_DECLARE_POSITION" in p]


def test_force_position_refuses_when_offline():
    st = Recorder(connected=False)
    with pytest.raises(StageError, match="offline"):
        st.force_position()
