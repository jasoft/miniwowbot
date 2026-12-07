"""weekly_soul_land「领取任务入口被追踪栏挤掉」的回归测试（2026-12-07 体检）。

背景
----
2026-11-30 与 2026-12-07 两周的秘境闯关都在同一处失败，且只花了 70 秒：
「左侧追踪栏已被其它任务占满，「领取任务」入口需人工确认」→ 直接放弃。
当日 ``quest_entry.png`` 复核（全屏 OCR 37 条文本）确认：追踪栏挂满 4 条时
「领取任务>>」**整条不渲染**，不是"没认出来"。

2026-12-07 真机实测（模拟器 + OCR，逐步点击取证）：

1. 4 条追踪 → 入口消失；
2. 点开任意一条 → 详情底部若是「完成」（已完成待领），点掉即领奖并摘掉该条；
3. 3 条追踪 → 入口重新出现，但位置被顶到 **y≈342**，超出旧搜索框上界 320；
4. 空追踪 → y≈108；1 条 → y≈188。

于是有两个独立缺陷：**搜索框太矮**（3 条时定位不到）与**满栏时入口不存在**（要先清栏）。
本文件锁住这两条：定位要覆盖 y≈342，满栏时先自领已完成条目再定位。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

import pytest

import weekly_soul_land as w


def _item(text: str, center: tuple[int, int], score: float = 0.99) -> Dict:
    """构造一条伪造的 OCR 条目。

    Args:
        text: 识别文本。
        center: 文本中心坐标。
        score: 置信度。

    Returns:
        Dict: 与真实 OCR 结果同构的条目。
    """
    return {"text": text, "center": center, "box": (0, 0, 1, 1), "score": score}


# 追踪栏挂满 4 条（复刻 2026-12-07 10:01 的 quest_entry.png），入口不渲染
FULL_TRACK: List[Dict] = [
    _item("通关3/1次永", (55, 98)),
    _item("恒王座", (33, 119)),
    _item("通关3/1次猩", (56, 176)),
    _item("红古堡", (33, 197)),
    _item("通关3/1次猩", (56, 254)),
    _item("红古堡", (33, 275)),
    _item("击败3/1次通", (55, 331)),
    _item("灵大师", (33, 353)),
]

# 领掉一条后：3 条占位，入口被顶到 y≈342
PARTIAL_TRACK: List[Dict] = [
    _item("通关3/1次猩", (56, 176)),
    _item("红古堡", (33, 197)),
    _item("通关3/1次猩", (56, 254)),
    _item("红古堡", (33, 275)),
    _item("击败3/1次通", (55, 331)),
    _item("灵大师", (33, 353)),
    _item("领取任务>>", (49, 342)),
]

# 追踪条目详情：已完成待领，按钮「完成」在 y≈865
DETAIL_DONE: List[Dict] = [
    _item("【地下城】反抗的开端", (364, 431)),
    _item("通关3/1次猩红古堡", (359, 528)),
    _item("完成", (358, 865)),
]

# 追踪条目详情：还没做完，按钮是「接受任务」（这种不能领，也不能点）
DETAIL_PENDING: List[Dict] = [
    _item("【地下城】战争贩子", (364, 431)),
    _item("击败0/1次圣物匠", (360, 528)),
    _item("接受任务", (359, 866)),
]

# 任务清单首屏就有秘境（本条不是被测重点，只为让 accept_from_list 走到成功）
LIST_WITH_MYSTIC: List[Dict] = [_item("【秘境】聚魂之地-史诗8", (309, 420))]

ACCEPTED: List[Dict] = [_item("通关史诗8-聚", (59, 98)), _item("魂之地", (32, 119))]


class _PageFrame(w.Frame):
    """按调用顺序逐页吐出 OCR 条目的假帧（不截图、不 OCR）。"""

    def __init__(self, pages: List[List[Dict]]) -> None:
        """初始化假帧。

        Args:
            pages: 每次 ``refresh()`` 依次返回的条目列表。
        """
        self.image_dir = Path(".")
        self.path: Optional[Path] = None
        self.items: List[Dict] = []
        self._pages = pages
        self._index = 0

    def refresh(self, name: str = "frame") -> "_PageFrame":
        """返回下一页的 OCR 结果。

        Args:
            name: 截图名（忽略）。

        Returns:
            _PageFrame: 自身。
        """
        index = min(self._index, len(self._pages) - 1)
        self.items = self._pages[index]
        self._index += 1
        return self


@pytest.fixture()
def runner_factory(monkeypatch: pytest.MonkeyPatch):
    """构造一个不碰真机的 Runner，并记录 tap 调用。

    Args:
        monkeypatch: pytest 的打桩夹具。

    Returns:
        Callable[[List[Dict]], tuple[object, Dict]]: 传入页面序列，
        返回 ``(runner, calls)``。
    """
    calls: Dict[str, List] = {"taps": []}

    def _tap(x: int, y: int, wait: float = 1.2) -> None:
        calls["taps"].append((x, y))

    monkeypatch.setattr(w, "tap", _tap)
    monkeypatch.setattr(w, "scroll_list_once", lambda: None, raising=False)

    def _build(pages: List[List[Dict]]) -> tuple[object, Dict[str, List]]:
        runner = object.__new__(w.SoulLandRunner)
        runner.frame = _PageFrame(pages)
        return runner, calls

    return _build


def test_entry_found_when_track_holds_three_items(runner_factory) -> None:
    """3 条追踪占位时入口在 y≈342，必须能定位到（旧搜索框上界 320 卡掉了它）。

    改前 ``quest_list_entry_point`` 返回 ``None``（搜索框没覆盖到 342，
    又因追踪栏非空而拒绝兜底），本断言失败 —— 失败落在返回值上，不是 AttributeError。
    """
    runner, _ = runner_factory([PARTIAL_TRACK])
    frame = _PageFrame([PARTIAL_TRACK])
    frame.refresh()

    assert runner.quest_list_entry_point(frame) == (49, 342)


def test_accept_clears_full_track_then_opens_list(runner_factory) -> None:
    """追踪栏挂满时先领掉一条已完成任务，腾出入口后照常打开清单并接取秘境。

    改前：入口不可见 → 直接 ``return False``（70 秒就结束的那两周），本断言失败。
    """
    runner, calls = runner_factory(
        [
            FULL_TRACK,  # quest_entry：满栏，入口不可见
            FULL_TRACK,  # track_clear：仍然满栏
            DETAIL_DONE,  # track_detail：这条已完成，按钮是「完成」
            PARTIAL_TRACK,  # track_clear 第二轮：入口已出现在 y≈342
            PARTIAL_TRACK,  # quest_entry 重定位
            LIST_WITH_MYSTIC,  # quest_list
            ACCEPTED,  # quest_accepted
        ]
    )

    assert runner.accept_from_list() is True, "清栏腾出入口后应能正常打开清单并接取"
    assert (358, 865) in calls["taps"], "应点过详情里的「完成」领奖按钮"
    assert (49, 342) in calls["taps"], "应点在新位置的「领取任务>>」上"


def test_claim_skipped_when_dialog_mentions_purchase(runner_factory) -> None:
    """详情里出现付费文案时宁可不清栏，也不能点按钮（防误触消费）。"""
    spendy = DETAIL_DONE + [_item("花费50钻石立即完成", (359, 700))]
    runner, calls = runner_factory([FULL_TRACK, spendy, FULL_TRACK])

    assert runner.clear_track_for_entry() == 0, "有付费文案时不应领任何一条"
    assert (358, 865) not in calls["taps"], "不允许点付费弹窗里的按钮"


def test_claim_bounded_when_nothing_claimable(runner_factory) -> None:
    """追踪条目都领不掉时，点击次数必须有上限（不能无限点）。"""
    runner, calls = runner_factory([FULL_TRACK, DETAIL_PENDING])

    assert runner.clear_track_for_entry() == 0, "没有可领条目时不应谎报清栏成功"
    assert len(calls["taps"]) <= w.TRACK_CLAIM_MAX * (w.TRACK_CLAIM_MAX + 4)
