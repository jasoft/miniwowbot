"""进宝库时「主城菜单已展开」的回归测试（2027-01-02 真机）。

背景：
    挂机前关宝库时 ``back_to_main()`` 停在「主城」建筑菜单层（「礼包」图标在
    菜单层仍可见，``is_main_world()`` 误以为已在主界面），菜单层一直开到
    挂机 1800 秒结束。此时底部「主城」页签是**高亮态**（白字金底），
    OCR 完全读不到 —— 2027-01-02 失败截图 ``error_daily_step_open_chests_*``
    离线复跑 34 条文本里没有「主城」，但「宝库」以 0.999 置信度稳稳读出。

    旧 ``_enter_vault()`` 硬性要求先点到「主城」→ 6 次尝试全部失败 →
    当天 5 次开箱放弃 + 误发「每日任务未完成」。

判据：
    菜单层已展开时直接点菜单里的「宝库」也能进宝库；「主城」读不到不应
    成为放弃开箱的理由。本文件用例在旧代码上以行为断言失败（返回 False），
    而不是 AttributeError。
"""

from __future__ import annotations

import auto_dungeon_daily


def _setup(monkeypatch, *, main_visible: bool, grid_open: bool):
    """构造注入了可控「主城 / 宝库」可见性的 manager。

    Args:
        monkeypatch: pytest monkeypatch 夹具。
        main_visible: 「主城」页签 OCR 是否读得到（菜单层高亮态为 False）。
        grid_open: 主城建筑菜单层是否已经展开。

    Returns:
        tuple: ``(manager, clicks, state)``，``clicks`` 为点击过的文本序列，
        ``state["grid_open"]`` 表示调用过程中菜单层状态。
    """
    clicks: list[tuple[str, dict]] = []
    state = {"grid_open": grid_open}

    def fake_find_and_click(text, **kwargs):
        clicks.append((text, kwargs))
        if text == "主城":
            if not main_visible:
                return False
            state["grid_open"] = True
            return True
        if text == "宝库":
            return state["grid_open"]
        return False

    monkeypatch.setattr(auto_dungeon_daily, "find_text_and_click_safe", fake_find_and_click)
    monkeypatch.setattr(auto_dungeon_daily, "back_to_main", lambda *a, **k: None)
    return auto_dungeon_daily.DailyCollectManager(), clicks, state


def test_enter_vault_clicks_vault_directly_when_grid_already_open(monkeypatch):
    """菜单层已展开、高亮「主城」读不到时，仍要能直接点「宝库」进宝库。"""
    manager, clicks, _ = _setup(monkeypatch, main_visible=False, grid_open=True)

    assert (
        manager._enter_vault() is True
    ), f"菜单层已展开却进不去宝库，点击序列={[text for text, _ in clicks]}"
    assert any(text == "宝库" for text, _ in clicks)


def test_enter_vault_uses_cache_free_lookup_when_grid_open(monkeypatch):
    """直接点「宝库」必须绕开 OCR 相似缓存（冷启动残缺结果会被缓存毒化）。"""
    manager, clicks, _ = _setup(monkeypatch, main_visible=False, grid_open=True)

    assert manager._enter_vault() is True
    vault_calls = [kwargs for text, kwargs in clicks if text == "宝库"]
    assert vault_calls and all(kwargs.get("use_cache") is False for kwargs in vault_calls)


def test_enter_vault_keeps_main_city_then_vault_order_when_grid_closed(monkeypatch):
    """菜单层未展开时沿用原路径：先点「主城」展开菜单，再点「宝库」。"""
    manager, clicks, _ = _setup(monkeypatch, main_visible=True, grid_open=False)

    assert manager._enter_vault() is True
    assert [text for text, _ in clicks] == ["主城", "宝库"]


def test_enter_vault_gives_up_after_bounded_attempts(monkeypatch):
    """主城读不到且菜单层也没展开时，有界重试后返回 False（不会死循环）。"""
    manager, clicks, _ = _setup(monkeypatch, main_visible=False, grid_open=False)

    assert manager._enter_vault() is False
    assert sum(1 for text, _ in clicks if text == "主城") == (
        auto_dungeon_daily.CHEST_VAULT_ENTER_ATTEMPTS
    )
    assert sum(1 for text, _ in clicks if text == "宝库") == (
        auto_dungeon_daily.CHEST_VAULT_ENTER_ATTEMPTS
    )
