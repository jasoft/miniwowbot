"""weekly_soul_land「史诗 14 层链」推进的回归测试（2026-12-18 实机取证）。

背景
----
大王反馈：每周打开都停在第 11 关，前面的层早就打过了，脚本却一直不往下推进。

2026-12-18 真机逐步点击取证（模拟器 + OCR + 截图）确认了根因：

1. 交付某一层后，弹窗**不关闭**，原地换成下一层详情
   （标题「【秘境】起源之地-史诗12」），底部按钮从「完成」变「接受任务」；
2. 任务清单里 **一条秘境都没有**（当日清单 15 条全是悬赏 / 地下城 / 支线），
   秘境链只能靠这个弹窗推进；
3. 旧 ``claim_and_take_next()`` 交付后固定 ``accept_from_list()`` 去清单里找，
   必然失败 → 每周只打 1 层就报「没有下一层『秘境』任务了」。

本文件锁住三件事：**交付后从弹窗接下一层**、**不因单次灰感叹号误判收工**、
**层数解析只认界面文本**。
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


# 交付弹窗：第 11 层已完成，底部「完成」（复刻 2026-12-18 实拍）
CLAIM_PAGE_DONE: List[Dict] = [
    _item("【秘境】凋零废墟-史诗11", (359, 431)),
    _item("通关史诗11-凋零废墟", (359, 528)),
    _item("完成", (358, 865)),
]

# 点了「完成」后同框换页：第 12 层，底部「接受任务」
CLAIM_PAGE_NEXT: List[Dict] = [
    _item("【秘境】起源之地-史诗12", (359, 431)),
    _item("通关史诗12-起源之地", (359, 528)),
    _item("接受任务", (359, 865)),
]

# 接好第 12 层后的主世界追踪栏（OCR 照例拆成两行）
TRACK_LEVEL_12: List[Dict] = [
    _item("通关史诗12-", (55, 98)),
    _item("起源之地", (42, 118)),
    _item("领取任务>>", (50, 186)),
]

# 第 14 层交付后：弹窗只有「完成」，没有「接受任务」（本周已打完）
CLAIM_PAGE_LAST: List[Dict] = [
    _item("【秘境】猩红古堡-史诗14", (359, 431)),
    _item("完成", (358, 865)),
]

# 最后一层的「完成」点掉后弹窗关闭，回到野外主世界
FIELD_PAGE: List[Dict] = [
    _item("礼包", (668, 330)),
    _item("领取任务>>", (50, 186)),
]


class _ScriptedRunner:
    """把真机交互全部替换成脚本化返回的假 Runner。

    只覆盖 ``claim_and_take_next()`` 直接用到的方法，其余走真实的类实现。
    """


@pytest.fixture()
def make_runner(monkeypatch: pytest.MonkeyPatch):
    """构造一个不碰真机的 ``SoulLandRunner``。

    Args:
        monkeypatch: pytest 的打桩夹具。

    Returns:
        Callable[..., object]: 传入打桩行为后返回 runner。
    """

    def _make(
        pages: Optional[List[List[Dict]]] = None,
        claimable: bool = True,
        list_accepts: bool = True,
    ):
        runner = object.__new__(w.SoulLandRunner)
        runner.device = "test-device"
        runner.char_name = "战士"
        runner.config_name = "test"
        runner.max_seconds = 0
        runner.skip_start = True
        runner.keep_game = True
        runner.keep_emulator = True
        runner.emulator_launched = False
        runner.image_dir = Path(".")
        runner.cleared = 0
        runner.attempts = 0
        runner.current_level = 11
        runner.completed_level = None
        runner.stop_reason = ""
        runner.deadline = 0.0
        runner.dry_run = True
        runner.frame = w.Frame(Path("."))
        runner.frame.items = (pages or [TRACK_LEVEL_12])[0]
        runner._pages = pages or [TRACK_LEVEL_12]
        runner._page_index = 0
        runner._list_accepts = list_accepts
        runner._accept_from_list_calls = 0
        runner._taps: List[tuple] = []

        def _refresh(name: str = "frame") -> w.Frame:
            index = min(runner._page_index, len(runner._pages) - 1)
            runner.frame.items = runner._pages[index]
            runner._page_index += 1
            return runner.frame

        def _tap(x: int, y: int, wait: float = 1.2) -> None:
            runner._taps.append((x, y))

        def _accept_from_list() -> bool:
            runner._accept_from_list_calls += 1
            return runner._list_accepts

        runner.frame.refresh = _refresh  # type: ignore[method-assign]
        monkeypatch.setattr(runner, "quest_is_claimable", lambda: claimable)
        monkeypatch.setattr(runner, "accept_from_list", _accept_from_list)
        # 金黄感叹号定位要截真机图，这里固定返回一个已知落点
        monkeypatch.setattr(runner, "locate_claim_badge", lambda: (159, 109))
        monkeypatch.setattr(w, "tap", _tap)
        monkeypatch.setattr(w.time, "sleep", lambda *_: None)
        return runner

    return _make


def test_claim_takes_next_level_from_dialog(make_runner) -> None:
    """交付后必须从弹窗接下一层，而不是回任务清单（清单里没有秘境）。

    改前：``claim_and_take_next()`` 交付后直接 ``accept_from_list()``，
    本周清单里没有秘境 → 返回 ``False``、``cleared`` 只有 1，本断言失败。
    """
    runner = make_runner(
        pages=[CLAIM_PAGE_DONE, CLAIM_PAGE_NEXT, TRACK_LEVEL_12],
        list_accepts=False,
    )

    assert runner.claim_and_take_next() is True, "弹窗给了下一层就必须接上并继续"
    assert runner.cleared == 1
    assert runner.current_level == 12, "层数必须来自弹窗标题，不能自己 +1 瞎猜"
    assert runner._accept_from_list_calls == 0, "弹窗已接好，不应再去清单白跑一趟"
    assert (359, 865) in runner._taps, "必须点中弹窗里的「接受任务」"


def test_last_level_stops_without_waiting_for_empty_dialog(make_runner) -> None:
    """第 14 层交付后直接收工，不再空等一个不会出现的「接受任务」。"""
    runner = make_runner(pages=[CLAIM_PAGE_LAST, FIELD_PAGE], list_accepts=False)
    runner.current_level = 14

    assert runner.claim_and_take_next() is False
    assert "14" in runner.stop_reason
    assert runner.current_level == 14, "打到底了不该把层数改成 15"


def test_claim_parses_level_from_dialog_title(make_runner) -> None:
    """弹窗标题被 OCR 拆行（「史诗12」+「起源之地」）时仍要解析出层数。"""
    runner = make_runner(pages=[CLAIM_PAGE_NEXT], list_accepts=False)
    runner.current_level = None

    assert runner.claim_quest() is True
    assert runner.current_level == 12


def test_level_parser_rejects_unrelated_numbers(make_runner) -> None:
    """标题里的其它数字不能被误当成层数（伤害 / 波次常见四位数）。"""
    runner = make_runner(pages=[[]])
    frame = w.Frame(Path("."))
    frame.items = [_item("【秘境】猩红古堡-史诗3", (359, 431))]
    assert runner._parse_level(frame) == 3

    frame.items = [_item("伤害 82557 波次 3/5", (359, 431))]
    assert runner._parse_level(frame) is None


def test_track_level_parsed_before_first_fight(make_runner) -> None:
    """开打前就要从追踪栏解析出「当前第几层」，否则无法判断 14 层上限。"""
    runner = make_runner(pages=[TRACK_LEVEL_12])
    runner.current_level = None

    assert runner.ensure_quest_accepted() is True
    assert runner.current_level == 12


# --------------------------------------------------------------------------- #
# 角色选择：点文字标签不切换角色（2026-12-18 实机踩坑）
# --------------------------------------------------------------------------- #
FIXTURES = Path(__file__).parent / "fixtures"
CHAR_SHAMAN_SHOT = FIXTURES / "char_select_shaman.png"  # 萨满祭司选中，战士未选
CHAR_WARRIOR_SHOT = FIXTURES / "char_select_warrior.png"  # 战士选中


def test_character_ring_detects_selection(make_runner) -> None:
    """选中态必须能靠图标外圈高亮判出来，未选中不能被误判成选中。

    2026-12-18 实测：选中环暖色像素 905~958、平均亮度 111~115；
    未选中的环只有 0~5、平均亮度 72~74。
    """
    runner = make_runner(pages=[[]])
    frame = w.Frame(Path("."))
    warrior_icon = (107, 726)
    shaman_icon = (359, 875)

    assert runner._character_is_selected(
        CHAR_SHAMAN_SHOT, frame, shaman_icon
    ), "萨满祭司那张截图里它确实是选中的"
    assert not runner._character_is_selected(
        CHAR_SHAMAN_SHOT, frame, warrior_icon
    ), "同一张图里战士未选中，不能误判"
    assert runner._character_is_selected(CHAR_WARRIOR_SHOT, frame, warrior_icon)
    assert not runner._character_is_selected(CHAR_WARRIOR_SHOT, frame, shaman_icon)


def test_select_character_clicks_icon_not_label(make_runner) -> None:
    """选角必须点图标（文字上方 60px），点文字标签不会切换角色。

    改前 ``ensure_in_game`` 直接 ``tap(warrior["center"])``（y=786 的文字），
    本周就因此进了上次选中的萨满祭司，追踪栏没有秘境，整轮白跑。
    """
    runner = make_runner(pages=[[]])
    page = [
        _item("战士", (107, 786)),
        _item("进入游戏", (360, 571)),
    ]
    frame = w.Frame(Path("."))
    frame.items = page
    # 第一次截图确认「已选中」，省掉重试分支
    runner.frame.refresh = lambda name="frame": frame  # type: ignore[method-assign]
    runner._character_is_selected = lambda *_: True  # type: ignore[method-assign]

    assert runner.select_character(frame) is True
    assert (107, 726) in runner._taps, "必须点上移到图标中心 (107, 726)"
    assert (107, 786) not in runner._taps, "不能点文字标签中心"
    assert w.CHAR_ENTER in runner._taps, "选中后要点「进入游戏」"
