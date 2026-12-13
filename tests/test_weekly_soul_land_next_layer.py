"""weekly_soul_land「交付后接下一层」的守卫测试（2026-12-13）。

背景
----
``claim_and_take_next()`` 交付一层后原本直接调 ``accept_from_list()`` 去
「任务清单」找下一层，但游戏里交付时点「接受任务」已经把下一层挂进任务追踪栏
（见 10-19 的 ``claim_dialog.png``：追踪栏显示「通关史诗10-迷雾林地」）。
清单里没有【秘境】条目 → 脚本误判「没有下一层，全部打完」收工，
表现为「明明能轻松打过，脚本却停了」。

修复：交付后先用 ``ensure_quest_accepted()`` 查追踪栏，有下一层就直接继续。
本文件锁住这个调用顺序，防止再退化成「交付后直奔清单」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional

import pytest

import weekly_soul_land as w


def _item(text: str, center: tuple[int, int], box: tuple[int, int, int, int]) -> Dict:
    """构造一条伪造的 OCR 条目。

    Args:
        text: 识别文本。
        center: 文本中心坐标。
        box: 文本框 ``(x1, y1, x2, y2)``。

    Returns:
        Dict: 与真实 OCR 结果同构的条目。
    """
    return {"text": text, "center": center, "box": box, "score": 0.99}


# 交付后追踪栏已挂上第 11 层（复刻 10-19 claim_dialog.png 的追踪栏形态）
TRACK_NEXT_LAYER: List[Dict] = [
    _item("通关史诗11-迷雾林地", (59, 98), (10, 90, 300, 108)),
]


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
    """构造一个不碰真机的 Runner，并把「翻清单」变成哨兵。

    ``accept_from_list`` 被打桩成「调用即计数、返回 False」：真实场景里交付后
    清单里已无秘境条目，若代码误走这条路，返回值与计数都会暴露。

    Args:
        monkeypatch: pytest 的打桩夹具。

    Returns:
        Callable: 传入页面序列，返回 ``(runner, calls)``。
    """
    calls: Dict[str, int] = {"list": 0}

    def _accept_from_list() -> bool:
        calls["list"] += 1
        return False

    def _build(pages: List[List[Dict]]):
        runner = object.__new__(w.SoulLandRunner)
        runner.frame = _PageFrame(pages)
        runner.cleared = 0
        runner.stop_reason = ""
        monkeypatch.setattr(runner, "claim_quest", lambda: True, raising=False)
        monkeypatch.setattr(runner, "accept_from_list", _accept_from_list, raising=False)
        return runner, calls

    return _build


def test_next_layer_already_in_track_continues(runner_factory) -> None:
    """交付后下一层已挂追踪栏 → 直接继续，不再翻清单。

    改前 ``claim_and_take_next`` 直接调 ``accept_from_list``（打桩返回 False），
    本断言 ``is True`` 失败 —— 失败落在返回值上，不是 AttributeError。
    """
    runner, calls = runner_factory([TRACK_NEXT_LAYER])

    assert runner.claim_and_take_next() is True, "追踪栏已有下一层，应直接继续"
    assert runner.cleared == 1
    assert calls["list"] == 0, "追踪栏已有下一层，不该再去翻任务清单"
    assert runner.stop_reason == "", "成功接下一层时不应留结束原因"


def test_no_next_layer_stops_cleanly(runner_factory) -> None:
    """追踪栏和清单都没有下一层 → 正常收工，结束原因正确。"""
    runner, _ = runner_factory([[]])  # 追踪栏空 → ensure_quest_accepted 走清单（打桩 False）

    assert runner.claim_and_take_next() is False
    assert runner.stop_reason == "没有下一层「秘境」任务了"
