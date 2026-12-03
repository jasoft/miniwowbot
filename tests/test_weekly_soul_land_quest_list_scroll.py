"""weekly_soul_land「任务清单」查找的回归测试（2026-12-03 体检）。

背景
----
2026-09-28 起连续 11 周，每周一 10:00 的秘境闯关都以
「任务清单里没找到【秘境】条目」×3 结束，而清单其实**正常打开了**。
复核当日截图（``log/weekly_soul_land/2026-10-05/quest_list.png``）可见：
清单标题是「任务清单(亡灵之地)」，一屏只显示 5 条、第 5 条被面板下沿截断，
底部还有「切换区域」按钮 —— 它是**按区域分组、可滚动**的长列表，秘境排在首屏之外。

旧实现只对**一帧**做 ``frame.find(【秘境】, LIST_BOX)``，不滚动，因此永远命中不到。

另一条同源缺陷：2026-11-30 左侧追踪栏被 4 条悬赏（「通关5/1次权力高塔」…）占满，
「领取任务」入口被挤掉，旧代码回落到空栏兜底坐标 ``(50, 99)`` —— 那个点恰好压在
第一条追踪条目上，点开的是「【悬赏】权力高塔」详情弹窗（见当日 ``quest_list.png``），
清单从未打开，告警却只说「没找到秘境条目」。

本文件锁住两条不变量：**逐屏翻页**、**追踪栏非空时不许用空栏兜底坐标**。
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


# 主界面：追踪栏为空，「领取任务>>」可见（y≈99 在搜索区内）
ENTRY_PAGE: List[Dict] = [
    _item("领取任务>>", (50, 99)),
    _item("亡者战场", (361, 33)),
]

# 任务清单首屏：全是悬赏 / 地下城，没有秘境（复刻 2026-10-05 真机截图）
LIST_PAGE_1: List[Dict] = [
    _item("【悬赏】亡灵异界", (309, 351)),
    _item("【地下城】最强勇士的殊荣", (309, 480)),
    _item("【地下城】发掘真相", (309, 610)),
]

# 任务清单第二屏：秘境条目（坐标必须落在 LIST_BOX 内）
LIST_PAGE_2: List[Dict] = [
    _item("【地下城】延缓衰亡", (309, 360)),
    _item("【秘境】凋零废墟-史诗4", (309, 760)),
]

# 接取成功后的主界面：追踪栏出现秘境条目
ACCEPTED_PAGE: List[Dict] = [
    _item("通关史诗4-凋", (59, 98)),
    _item("零废墟", (32, 119)),
]


class _PageFrame(w.Frame):
    """按调用顺序逐页吐出 OCR 条目的假帧（不截图、不 OCR）。"""

    def __init__(self, pages: List[List[Dict]], clamp: bool = True) -> None:
        """初始化假帧。

        Args:
            pages: 每次 ``refresh()`` 依次返回的条目列表。
            clamp: 页数用尽后是否重复返回最后一页（便于测试「永远找不到」）。
        """
        self.image_dir = Path(".")
        self.path: Optional[Path] = None
        self.items: List[Dict] = []
        self._pages = pages
        self._clamp = clamp
        self._index = 0

    def refresh(self, name: str = "frame") -> "_PageFrame":
        """返回下一页的 OCR 结果。

        Args:
            name: 截图名（忽略）。

        Returns:
            _PageFrame: 自身。
        """
        index = min(self._index, len(self._pages) - 1) if self._clamp else self._index
        self.items = self._pages[index]
        self._index += 1
        return self


@pytest.fixture()
def runner_factory(monkeypatch: pytest.MonkeyPatch):
    """构造一个不碰真机的 Runner，并记录 tap / 翻页调用。

    Args:
        monkeypatch: pytest 的打桩夹具。

    Returns:
        Callable[[List[Dict]], tuple[object, Dict]]: 传入页面序列，
        返回 (runner, 调用记录)。
    """
    calls: Dict[str, List] = {"taps": [], "scrolls": []}

    def _tap(x: int, y: int, wait: float = 1.2) -> None:
        calls["taps"].append((x, y))

    def _scroll() -> None:
        calls["scrolls"].append(1)

    # raising=False：让反证跑在**旧代码**上时也能打桩（旧代码没有 scroll_list_once），
    # 失败必须落在行为断言上，而不是「打桩目标不存在」这种机械失败。
    monkeypatch.setattr(w, "tap", _tap)
    monkeypatch.setattr(w, "scroll_list_once", _scroll, raising=False)

    def _build(pages: List[List[Dict]]) -> tuple[object, Dict[str, List]]:
        runner = object.__new__(w.SoulLandRunner)
        runner.frame = _PageFrame(pages)
        return runner, calls

    return _build


def test_accept_scrolls_until_mystic_entry_found(runner_factory) -> None:
    """首屏没有秘境时必须继续翻页，并在第二屏接取成功。

    改前 ``accept_from_list()`` 只读首屏一帧、不翻页 → 3 次尝试全部落空、
    返回 ``False``，本断言失败（改前/改后差别落在行为断言上，不是 AttributeError）。
    """
    runner, calls = runner_factory([ENTRY_PAGE, LIST_PAGE_1, LIST_PAGE_2, ACCEPTED_PAGE])

    assert runner.accept_from_list() is True, "第二屏有秘境时必须翻到并接取成功"
    assert len(calls["scrolls"]) == 1, "首屏没有秘境时应恰好翻一屏"
    assert (309, 760) in calls["taps"], "应点在翻页后秘境条目的真实坐标上"


def test_accept_does_not_scroll_when_entry_on_first_page(runner_factory) -> None:
    """首屏就有秘境时不能无谓翻页（避免白白改变界面状态）。"""
    runner, calls = runner_factory([ENTRY_PAGE, LIST_PAGE_2, ACCEPTED_PAGE])

    assert runner.accept_from_list() is True
    assert calls["scrolls"] == [], "首屏命中时不应发出任何翻页手势"


def test_find_quest_in_list_is_bounded(runner_factory) -> None:
    """一直找不到时，翻页次数必须有上限（否则真故障会变成无限滑动）。"""
    runner, calls = runner_factory([LIST_PAGE_1])

    assert runner.find_quest_in_list() is None
    assert len(calls["scrolls"]) == w.LIST_SCROLL_PAGES, "翻页次数必须等于上限，不能无界"


def test_entry_point_refuses_fallback_when_tracker_occupied(runner_factory) -> None:
    """追踪栏被悬赏占满、「领取任务」不可见时，不许回落到空栏兜底坐标。

    改前返回 ``(50, 99)``（压在第一条「通关5/1次权力高塔」上，点开悬赏详情），
    本断言失败。
    """
    runner, _ = runner_factory([[]])
    occupied = [
        _item("通关5/1次权", (55, 98)),
        _item("力高塔", (33, 119)),
    ]
    frame = _PageFrame([occupied])
    frame.refresh()

    assert runner.quest_list_entry_point(frame) is None, "追踪栏非空时不能盲点兜底坐标"


def test_entry_point_keeps_fallback_when_tracker_empty(runner_factory) -> None:
    """追踪栏为空且入口没识别到时，仍要保留固定坐标兜底（不能误伤正常路径）。"""
    runner, _ = runner_factory([[]])
    frame = _PageFrame([[_item("亡者战场", (361, 33))]])
    frame.refresh()

    assert runner.quest_list_entry_point(frame) == w.ENTRY_QUEST_LIST
    assert not frame.find_any(w.TRACK_MARKERS, w.TRACK_BOX)
