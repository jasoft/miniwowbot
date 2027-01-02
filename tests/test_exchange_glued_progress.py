"""兑换页「/」被 OCR 认成「1」的粘滞进度文本回归测试（2027-01-02 真机）。

背景：
    2027-01-02 06:56 真机全量 OCR 里，第 1 行（紫色目标）的「20/40」被读成
    ``Q20140`` —— 前缀噪声 ``Q`` 与 10-02/10-03 同族，但分隔符 ``/`` 变成了
    ``1``。该行「兑换」按钮锚点齐全（5 个），第 1 行状态却因为进度文本不含
    ``/`` 被筛掉 → 日志「未读到第 1 行（紫色目标），本次跳过兑换」。当天 20/40
    本就不够换（无实际损失），但攒到 40 时会白丢一天换紫机会。

判据：
    「前缀噪声 + 两位数字 + 1/l/I/| + 两位数字」按 x/y 解析，并要求
    ``当前 <= 所需``；锚点与完整性闸门不动（真漏检仍走跳过 + 告警）。
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import auto_dungeon_daily

# 2027-01-02 06:56 真机（战士 · 火焰塔 / 火焰奖券兑换）全量 OCR 摘录。
# 关键点：第 1 行券进度是「Q20140」（20/40 的「/」被认成「1」）。
REAL_OCR_GLUED_FIRST_ROW: list[dict[str, Any]] = [
    {"text": "火焰塔", "center": (359, 182), "confidence": 1.0},
    {"text": "?", "center": (592, 180), "confidence": 0.793},
    {"text": "奖券兑换", "center": (360, 286), "confidence": 0.983},
    {"text": "兑换", "center": (522, 371), "confidence": 0.978},
    {"text": "剩余次数：13/13", "center": (318, 384), "confidence": 0.988},
    {"text": "Q20140", "center": (523, 399), "confidence": 0.836},
    {"text": "10", "center": (195, 420), "confidence": 1.0},
    {"text": "兑换", "center": (522, 494), "confidence": 0.983},
    {"text": "剩余次数：13/13", "center": (318, 507), "confidence": 0.988},
    {"text": "Q20/30", "center": (525, 523), "confidence": 0.87},
    {"text": "10", "center": (194, 542), "confidence": 0.999},
    {"text": "兑换", "center": (521, 618), "confidence": 0.982},
    {"text": "剩余次数：13/13", "center": (318, 630), "confidence": 0.988},
    {"text": "20/20", "center": (538, 646), "confidence": 0.997},
    {"text": "10", "center": (195, 665), "confidence": 0.999},
    {"text": "兑换", "center": (522, 740), "confidence": 0.985},
    {"text": "剩余次数：13/13", "center": (318, 752), "confidence": 0.984},
    {"text": "20/20", "center": (537, 768), "confidence": 0.991},
    {"text": "10", "center": (196, 790), "confidence": 0.998},
    {"text": "兑换", "center": (521, 863), "confidence": 0.979},
    {"text": "剩余次数：1/1", "center": (305, 876), "confidence": 0.972},
    {"text": "Q20/50", "center": (524, 892), "confidence": 0.874},
    {"text": "Mh", "center": (521, 980), "confidence": 0.344},
    {"text": "党换", "center": (580, 1057), "confidence": 0.868},
    {"text": "用火焰奖券兑换物品", "center": (277, 1074), "confidence": 0.992},
]


def _build_manager(monkeypatch, ocr_results: list[dict[str, Any]], db=None):
    """构造注入了固定 OCR 结果的 DailyCollectManager。"""
    manager = auto_dungeon_daily.DailyCollectManager(
        config_loader=MagicMock(),
        db=db if db is not None else MagicMock(),
    )
    monkeypatch.setattr(
        manager,
        "_capture_exchange_screen",
        lambda: (ocr_results, None),
    )
    monkeypatch.setattr(auto_dungeon_daily, "sleep", lambda *args, **kwargs: None)
    return manager


def _affordable_variant(ocr_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把第一行粘滞文本改成够换的「Q40140」（即 40/40）。"""
    return [
        {**item, "text": "Q40140"} if item.get("text") == "Q20140" else dict(item)
        for item in ocr_results
    ]


def test_load_states_recovers_first_row_when_slash_read_as_one(monkeypatch) -> None:
    """第 1 行「Q20140」必须被认成 20/40，而不是整行丢掉。"""
    manager = _build_manager(monkeypatch, REAL_OCR_GLUED_FIRST_ROW)

    states = manager._load_fire_tower_exchange_states()

    assert [state.row_index for state in states] == [0, 1, 2, 3, 4]
    assert [state.required_tickets for state in states] == [40, 30, 20, 20, 50]
    assert [state.current_tickets for state in states] == [20, 20, 20, 20, 20]
    assert states[0].item_key == auto_dungeon_daily.FIRE_TOWER_PURPLE_ITEM_KEY


def test_redeem_purple_succeeds_when_slash_read_as_one(monkeypatch) -> None:
    """券够 40 时不能因第 1 行粘滞文本而跳过换紫。

    反证：旧代码会把 Q40140 当非进度项 → 第 1 行缺失 → attempted == []。
    """
    fake_db = MagicMock()
    fake_db.is_event_item_completed.return_value = False
    fake_db.get_event_cycle_id.return_value = "2027-01-01T06:00:00+08:00"
    manager = _build_manager(
        monkeypatch,
        _affordable_variant(REAL_OCR_GLUED_FIRST_ROW),
        db=fake_db,
    )
    attempted: list[int] = []
    monkeypatch.setattr(
        manager,
        "_attempt_fire_tower_item_exchange",
        lambda state: attempted.append(state.row_index) or True,
    )
    alerts: list[str] = []
    monkeypatch.setattr(
        manager,
        "_notify_step_failure",
        lambda step_name, raw_result: alerts.append(step_name),
    )
    states = manager._load_fire_tower_exchange_states()

    assert manager._redeem_fire_tower_ticket_items(states) is True
    assert attempted == [auto_dungeon_daily.FIRE_TOWER_PURPLE_ROW_INDEX]
    assert alerts == []
    fake_db.mark_event_item_completed.assert_called_once_with(
        auto_dungeon_daily.FIRE_TOWER_EVENT_NAME,
        auto_dungeon_daily.FIRE_TOWER_PURPLE_ITEM_KEY,
        cycle_id="2027-01-01T06:00:00+08:00",
    )


def test_glued_parse_rejects_impossible_progress(monkeypatch) -> None:
    """粘滞解析只接受「当前 <= 所需」；离谱读数宁可返回 None，不拿来换错。"""
    manager = _build_manager(monkeypatch, REAL_OCR_GLUED_FIRST_ROW)

    assert manager._parse_exchange_progress("Q20140") == (20, 40)
    assert manager._parse_exchange_progress("Q90140") == (None, None)
    assert manager._parse_exchange_progress("10") == (None, None)
