"""回归测试：等待角色选择界面时必须感知「游戏进程已经没了」并提前结束等待。

背景（2026-12-09 06:22 真机故障，main 实例 Pie64）：
    ``start_app`` 之后游戏 Activity 在 06:22:03.243 正常显示到前台，**1.24 秒后**
    （06:22:04.427~04.432）同一 pid 的三条 socket 同时关闭、前台回落到 BlueStacks
    launcher3（``Player.log`` 无 sysrq、无 guest 重启、无崩溃记录）。

    既有的两道闸门都拦不住这种"来过又走"：
    * 前台探测是**采样**（每 5 秒一次），1.24 秒的窗口一次也没采到，
      ``seen_game_foreground`` 始终为 ``False``，:class:`GameNotForegroundError` 打不开；
    * 渲染判据要等 ``SCREEN_BROKEN_GRACE_SECONDS`` 之后才启动，且画面本来就没画出来。

    结果脚本盲等满 180 秒才靠「超时 → 重启游戏」恢复：白耗约 3 分钟，并推一条把方向
    指向"识别失败"的超时告警。真正的信息（进程已不存在）只有 ``pidof`` 问得出来。

本测试锁死四条不变量（改前必然 FAIL）：
    1. **行为**：宽限期后连续 N 次明确探测到进程不存在 → 抛
       :class:`GameProcessNotRunningError`，并落 ``character_selection_process_dead`` 截图；
    2. **安全（宽限期）**：``start_app`` 之后进程要几秒才 fork 出来，宽限期内不得判死；
    3. **安全（探测失败不计数）**：``is_game_process_running()`` 返回 ``None``
       （无设备 / pidof 缺失 / adb 抖动）不得触发任何提前失败；
    4. **机制**：命令必须以**单个字符串**交给 ``device.shell``（传两个参数会抛 TypeError，
       被 except 吞掉后永远返回 None —— 判据形同虚设），且提前失败的预算远小于 180 秒。
"""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import List, Optional, Sequence, Tuple
from unittest.mock import patch

import pytest
from airtest.core.error import TargetNotFoundError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auto_dungeon_navigation  # noqa: E402
from auto_dungeon_navigation import (  # noqa: E402
    GAME_PACKAGE,
    GameProcessNotRunningError,
    is_game_process_running,
    is_on_character_selection,
)

# 与 auto_dungeon_core.CHARACTER_SELECTION_WAIT_SECONDS 保持一致；手动复制是刻意的 ——
# 若常量被误改，本测试要能立刻失败，而不是跟着一起漂移。
CHARACTER_SELECTION_WAIT_SECONDS = 180

#: 压缩后的探测间隔 / 宽限期，用来把"等 30 秒"缩进测试的毫秒级。
_TEST_INTERVAL_SECONDS = 0.02
_TEST_GRACE_SECONDS = 0.05


class _NeverFoundWait:
    """伪造 airtest 的 ``wait``：永远找不到目标，但每次只消耗极短时间。

    抛的必须是**生产同款异常类型** ``airtest.core.error.TargetNotFoundError``
    （2026-10-01 的教训：桩抛自定义异常会让"加了心跳"的假修复测成绿的）。
    """

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *_args, **kwargs):
        self.calls += 1
        time.sleep(0.02)
        raise TargetNotFoundError("模拟：目标模板未命中")


def _run(
    alive_states: Sequence[Optional[bool]],
    *,
    timeout: float,
    expect_raise: bool,
    dead_limit: int = 2,
) -> Tuple[_NeverFoundWait, object]:
    """跑一次 ``is_on_character_selection``，按序列伪造「进程是否存活」的探测结果。

    Args:
        alive_states: 依次返回的进程探测结果（``True``/``False``/``None``）；用尽后固定
            返回最后一个值。
        timeout: 传给被测函数的等待上限（配合缩小的间隔使用）。
        expect_raise: ``True`` 表示期望抛 :class:`GameProcessNotRunningError`；
            ``False`` 表示期望正常返回 ``False``（走原超时路径）。
        dead_limit: 连续多少次判死，默认取生产值语义（2）。

    Returns:
        Tuple[_NeverFoundWait, object]: ``(伪造的 wait, save_error_screenshot 的 mock)``。
    """
    fake_wait = _NeverFoundWait()
    seq: List[Optional[bool]] = list(alive_states)

    def _fake_alive(*_args, **_kwargs):
        if len(seq) > 1:
            return seq.pop(0)
        return seq[0]

    with patch("auto_dungeon_navigation.wait", fake_wait):
        # 前台判据一律返回 None：本测试只考察"进程"这一条判据，前台闸门必须让路。
        with patch("auto_dungeon_navigation.is_game_foreground", return_value=None):
            with patch(
                "auto_dungeon_navigation.is_game_process_running",
                side_effect=_fake_alive,
                create=True,
            ):
                with patch(
                    "auto_dungeon_navigation.describe_foreground",
                    return_value="com.uncube.launcher3/HomeActivity",
                ):
                    with patch(
                        "auto_dungeon_navigation.save_error_screenshot",
                        return_value="/tmp/fake.png",
                    ) as shot:
                        with patch(
                            "auto_dungeon_navigation.GAME_PROCESS_ALIVE_CHECK_INTERVAL_SECONDS",
                            _TEST_INTERVAL_SECONDS,
                            create=True,
                        ):
                            with patch(
                                "auto_dungeon_navigation.GAME_PROCESS_DEAD_GRACE_SECONDS",
                                _TEST_GRACE_SECONDS,
                                create=True,
                            ):
                                with patch(
                                    "auto_dungeon_navigation.GAME_PROCESS_DEAD_LIMIT",
                                    dead_limit,
                                    create=True,
                                ):
                                    if expect_raise:
                                        with pytest.raises(GameProcessNotRunningError):
                                            is_on_character_selection(timeout=timeout)
                                    else:
                                        result = is_on_character_selection(timeout=timeout)
    if not expect_raise:
        assert result is False, "始终未命中模板时应返回 False"
    return fake_wait, shot


def _screenshot_operation(shot) -> str:
    """取出 ``save_error_screenshot`` 被调用时传入的 operation 名。"""
    args = getattr(shot.call_args, "args", ())
    return args[0] if args else ""


def test_raises_when_game_process_disappears():
    """宽限期后连续探测到进程不存在 → 提前抛 GameProcessNotRunningError（改前：等满超时）。"""
    start = time.time()
    fake_wait, shot = _run([False], timeout=5, expect_raise=True)
    elapsed = time.time() - start

    assert elapsed < 4, (
        f"提前失败应在数秒内完成，实际耗时 {elapsed:.1f} 秒 —— "
        "说明仍在盲等（改前本用例会因为不抛异常而 FAIL）。"
    )
    assert (
        fake_wait.calls < 100
    ), f"提前失败前 wait 被调用 {fake_wait.calls} 次 —— 次数过多说明没有提前退出。"
    shot.assert_called_once()
    operation = _screenshot_operation(shot)
    assert (
        "character_selection" in operation
    ), f"提前失败也应留下可定位的错误截图，实际 operation={operation!r}"


def test_failure_message_names_process_and_foreground():
    """提前失败的日志必须写清「进程不存在」与当前前台，便于事后一眼定位。"""
    logger = logging.getLogger("auto_dungeon_navigation")
    records: List[str] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _Collector(level=logging.INFO)
    logger.addHandler(handler)
    try:
        _run([False], timeout=5, expect_raise=True)
    finally:
        logger.removeHandler(handler)

    assert any("游戏进程已不存在" in message for message in records), (
        "提前失败必须打出「游戏进程已不存在」的日志，否则事后无法区分"
        "「进程被系统杀掉」与「就是没进界面」。"
    )
    assert any(
        "com.uncube.launcher3" in message for message in records
    ), "日志里必须带上探测瞬间的前台应用，否则只能靠 Player.log 反推卡在哪。"


def test_no_early_failure_within_grace_period():
    """宽限期内不得判死：start_app 后进程要几秒才 fork 出来，误杀正常启动是反向错误。"""
    # 宽限期设得比整段等待还长 —— 相当于"还没到允许判死的时刻"。
    with patch("auto_dungeon_navigation.wait", _NeverFoundWait()):
        with patch("auto_dungeon_navigation.is_game_foreground", return_value=None):
            with patch("auto_dungeon_navigation.is_game_process_running", return_value=False):
                with patch(
                    "auto_dungeon_navigation.describe_foreground", return_value="com.test/Home"
                ):
                    with patch(
                        "auto_dungeon_navigation.save_error_screenshot",
                        return_value="/tmp/fake.png",
                    ) as shot:
                        with patch(
                            "auto_dungeon_navigation.GAME_PROCESS_ALIVE_CHECK_INTERVAL_SECONDS",
                            _TEST_INTERVAL_SECONDS,
                            create=True,
                        ):
                            with patch(
                                "auto_dungeon_navigation.GAME_PROCESS_DEAD_GRACE_SECONDS",
                                10.0,
                                create=True,
                            ):
                                assert is_on_character_selection(timeout=1) is False, (
                                    "宽限期内探测到「进程不存在」也必须等到超时才返回，"
                                    "否则冷启动慢的轮次会被误判成启动失败。"
                                )

    assert _screenshot_operation(shot) == "character_selection_timeout", (
        "宽限期内应走原超时路径，实际 operation=" f"{_screenshot_operation(shot)!r}"
    )


def test_no_early_failure_when_probe_is_unavailable():
    """探测返回 None（无设备 / pidof 缺失 / adb 抖动）不得触发提前失败。"""
    fake_wait, shot = _run([None], timeout=1, expect_raise=False)

    assert fake_wait.calls > 1, "应正常轮询直到超时"
    assert (
        _screenshot_operation(shot) == "character_selection_timeout"
    ), f"探测不可用时必须走原超时路径，实际 operation={_screenshot_operation(shot)!r}"


def test_streak_resets_when_process_comes_back():
    """「不存在 → 存在 → 不存在」不得累加成判死（进程重启的瞬态窗口不该被误杀）。"""
    # dead_limit=3：序列 [False, True, False, True, ...] 永远累不到 3。
    fake_wait, shot = _run([False, True], timeout=1, expect_raise=False, dead_limit=3)

    assert fake_wait.calls > 1
    assert _screenshot_operation(shot) == "character_selection_timeout"


def test_budget_is_far_below_wait_limit():
    """提前失败的预算（宽限期 + 间隔 × 次数）必须远小于 180 秒，否则"提前"没有意义。"""
    budget = (
        auto_dungeon_navigation.GAME_PROCESS_DEAD_GRACE_SECONDS
        + auto_dungeon_navigation.GAME_PROCESS_ALIVE_CHECK_INTERVAL_SECONDS
        * auto_dungeon_navigation.GAME_PROCESS_DEAD_LIMIT
    )
    assert budget < CHARACTER_SELECTION_WAIT_SECONDS / 2, (
        f"判死预算 {budget:.0f}s 太接近等待上限 {CHARACTER_SELECTION_WAIT_SECONDS}s，"
        "提前结束等待将失去意义。"
    )
    assert auto_dungeon_navigation.GAME_PROCESS_ALIVE_CHECK_INTERVAL_SECONDS < (
        auto_dungeon_navigation.GAME_PROCESS_DEAD_GRACE_SECONDS
    ), "探测间隔应小于宽限期，否则宽限期内可能一次都不探测（判据被推迟一个周期）"


class _FakeDevice:
    """最小可用的 airtest 设备桩：只实现 ``shell``，并记录调用参数。"""

    def __init__(self, output) -> None:
        self.output = output
        self.calls: List[Tuple[object, ...]] = []

    def shell(self, *args, **kwargs):
        self.calls.append(args)
        if isinstance(self.output, Exception):
            raise self.output
        return self.output


def _probe_with(output) -> Tuple[Optional[bool], List[Tuple[object, ...]]]:
    """用给定 ``shell`` 返回值跑一次 :func:`is_game_process_running`。"""
    device = _FakeDevice(output)
    fake_g = type("_G", (), {"DEVICE": device})()
    with patch("airtest.core.api.G", fake_g):
        result = is_game_process_running()
    return result, device.calls


def test_probe_uses_single_command_string_and_parses_pid():
    """有 pid → True；空输出 → False；并且命令必须以**单个字符串**传入。

    这一条同时锁住了一个真实 bug：``device.shell("pidof", package)`` 传了两个参数，
    而 airtest 的 ``ADB.shell(cmd)`` 只接受一个，于是每次都抛 TypeError 被吞成 ``None``
    —— 判据在跑，却永远给不出结论。
    """
    result, calls = _probe_with("12345\n")
    assert result is True, "pidof 返回 pid 时应判为「进程存在」"
    assert len(calls) == 1, f"应当只调用一次 shell，实际 {len(calls)} 次"
    command = calls[0]
    assert (
        len(command) == 1
    ), f"device.shell 只能接受一个参数（airtest ADB.shell(cmd) 的签名），实际传入 {command!r}"
    assert (
        isinstance(command[0], str) and GAME_PACKAGE in command[0]
    ), f"命令里必须包含游戏包名，实际 {command!r}"
    assert "||" in command[0] or ";" in command[0], (
        "pidof 找不到进程时退出码为 1，airtest 的 shell 会把它变成 AdbShellError；"
        f"命令必须自兜住退出码，实际 {command[0]!r}"
    )


def test_probe_returns_false_on_empty_output():
    """``pidof`` 没找到进程时输出为空 → 明确返回 False（这才是"进程不存在"的证据）。"""
    result, _calls = _probe_with("")
    assert result is False


def test_probe_returns_none_when_output_is_unparsable():
    """输出不是 pid（``pidof: not found`` 之类）→ None，绝不把无法判定当成「进程不存在」。"""
    result, _calls = _probe_with("pidof: not found\n")
    assert result is None, "解析不出 pid 时必须返回 None，否则会误触发重启"


def test_probe_returns_none_without_device():
    """没有设备时返回 None（探测抖动不该触发重启）。"""
    fake_g = type("_G", (), {"DEVICE": None})()
    with patch("airtest.core.api.G", fake_g):
        assert is_game_process_running() is None


def test_probe_returns_none_when_shell_raises():
    """shell 抛异常（adb 掉线等）→ None。"""
    result, _calls = _probe_with(RuntimeError("adb: device offline"))
    assert result is None
