"""回归测试：``ensure_connected`` 必须等 Android 用户态就绪才能放行。

历史故障（2026-12-10 06:08）：``adb devices`` 在 06:08:07 已报 ``device``，
脚本随即在 06:08:13 调 ``am`` 关闭游戏，得到
``AdbShellError: cmd: Can't find service: activity``；mage/warrior 各重试 3 次
全部同一个错，整轮（约 3 分钟）作废，靠第 2 轮补跑才完成。

根因：``ensure_connected`` 的成功判据只有「``adb devices`` 状态是 device」，
而 device 只代表 guest 里的 adbd 起来了，system_server 可能还在启动。

修复后判据为「device 且 ``sys.boot_completed == 1``」：Android 没起来就继续等，
并且不再重复执行启动命令（adb 链路已通，再拉一次 GUI 只会多出一次冷启动）。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import process_utils
from emulator_manager import EmulatorConnectionManager

#: 判据属性。这里写字面量而不是从被测模块 import：反证时（旧代码还没有该常量）
#: 依然能收集通过，失败才会落在行为断言上，而不是 ModuleNotFound/ImportError。
BOOT_COMPLETED_PROP = "sys.boot_completed"


def _command_result(
    stdout: str = "",
    returncode: int = 0,
    stderr: str = "",
    timed_out: bool = False,
) -> process_utils.CommandResult:
    """构造一条假 adb 命令的执行结果。

    Args:
        stdout: 标准输出文本。
        returncode: 退出码。
        stderr: 标准错误文本。
        timed_out: 是否标记为超时。

    Returns:
        process_utils.CommandResult: 填充好的结果对象。
    """
    return process_utils.CommandResult(
        command=("adb",),
        returncode=returncode,
        stdout=stdout.encode("utf-8"),
        stderr=stderr.encode("utf-8"),
        timed_out=timed_out,
    )


def test_is_android_booted_true_when_property_is_one() -> None:
    """``sys.boot_completed`` 读到 1 时判定已启动完成。"""
    manager = EmulatorConnectionManager()
    with patch("adb_runner.run_adb_command") as mock_run:
        mock_run.return_value = _command_result("1\n")

        assert manager.is_android_booted("192.168.1.150:5555") is True

    command = mock_run.call_args[0][0]
    assert command[1:] == ["-s", "192.168.1.150:5555", "shell", "getprop", BOOT_COMPLETED_PROP]


def test_is_android_booted_false_when_property_is_empty() -> None:
    """启动未完成时该属性为空 —— 这是 2026-12-10 06:08 的现场形态。"""
    manager = EmulatorConnectionManager()
    with patch("adb_runner.run_adb_command") as mock_run:
        mock_run.return_value = _command_result("")

        assert manager.is_android_booted("192.168.1.150:5555") is False


def test_is_android_booted_false_on_timeout() -> None:
    """探测超时不能当成「已启动完成」，否则又会带着未就绪的系统下命令。"""
    manager = EmulatorConnectionManager()
    with patch("adb_runner.run_adb_command") as mock_run:
        mock_run.return_value = _command_result(timed_out=True)

        assert manager.is_android_booted("192.168.1.150:5555") is False


def test_is_android_booted_false_on_command_failure() -> None:
    """adb shell 本身失败（如 device offline）同样按「未就绪」处理。"""
    manager = EmulatorConnectionManager()
    with patch("adb_runner.run_adb_command") as mock_run:
        mock_run.return_value = _command_result(returncode=1, stderr="error: device offline")

        assert manager.is_android_booted("192.168.1.150:5555") is False


@patch("time.sleep")
def test_ensure_connected_waits_until_android_boot_completed(_mock_sleep) -> None:
    """adb 已是 device 但系统没起来时，必须继续等而不是直接开工。"""
    manager = EmulatorConnectionManager(start_cmd="start.cmd")

    with (
        patch.object(manager, "is_connected", return_value=True),
        patch.object(
            manager,
            "is_android_booted",
            side_effect=[False, False, True],
            create=True,
        ) as mock_booted,
        patch.object(manager, "connect") as mock_connect,
        patch.object(manager, "_run_start_cmd", create=True) as mock_start,
    ):
        result = manager.ensure_connected("192.168.1.150:5555", max_retries=4)

    assert result is True
    # 机制：确实反复探测，直到系统起来才放行（不是碰巧第一次就通）
    assert mock_booted.call_count == 3
    # 机制：adb 链路已通，不该再执行启动命令（重复拉 GUI 会多一次冷启动）
    mock_start.assert_not_called()
    mock_connect.assert_not_called()
    assert _mock_sleep.call_count >= 1


@patch("time.sleep")
def test_ensure_connected_refuses_device_that_never_boots(_mock_sleep) -> None:
    """重试用尽仍未启动完成时返回 False，交给上层重启实例。"""
    manager = EmulatorConnectionManager(start_cmd="start.cmd")

    with (
        patch.object(manager, "is_connected", return_value=True),
        patch.object(manager, "is_android_booted", return_value=False, create=True),
        patch.object(manager, "_run_start_cmd", return_value=True, create=True),
    ):
        result = manager.ensure_connected("192.168.1.150:5555", max_retries=2)

    assert result is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
