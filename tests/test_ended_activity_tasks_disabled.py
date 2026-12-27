"""已下架活动的日常任务必须处于关闭状态。

背景：游戏里的限时活动会随版本下架，主界面入口随之消失。项目里所有
``daily_tasks`` 都挂在 ``configs/*.json`` 上，活动下架后如果忘了改配置，
脚本每天都会在「入口找不到」这一步失败并推一条「每日任务未完成」告警，
但**记录不到任何真实故障**（纯噪音）。

本项目已经踩过两次同类坑：

* 「猎魔试炼」——活动结束后置 ``selected: false``；
* 「灵魂之塔签到」——2026-10-04 起主界面入口消失（``Found: '灵魂之塔'``
  连续 10 天可读、当天两个会话同时读不到），当时置 ``false``。
  **2026-11-18 活动重开，已重新启用并从这里移除**：活动重新上线时
  必须同时做两件事——把配置改回 ``true``、把名字从 ``ENDED_ACTIVITY_TASKS``
  里删掉，否则本测试会拦下这次恢复。
  **2026-12-27 再次下架**：原入口 (575,137) 被新活动「冰雪大作战」占据，
  当日签到失败并告警，重新置 ``false`` 并加回名单。

同时锁一条「多个配置必须一致」的不变量：历史上出现过只改
``warrior.json``、漏掉另一个配置，导致次日另一个会话继续告警。
（2026-10-13 mage_alt 下线后只剩 warrior 一个配置定义 daily_tasks，
因此下限从 2 放宽到 1。）
"""

import json
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "configs"

#: 已下架活动的日常任务名 -> 下架说明（新增时把原因写在这里）。
ENDED_ACTIVITY_TASKS = {
    "猎魔试炼": "活动已结束，主界面入口消失",
    "灵魂之塔签到": "2026-12-27 起主界面入口消失（原位被新活动「冰雪大作战」占据）",
}


def _load_daily_tasks(config_name: str) -> dict:
    """读取某个配置里的日常任务选中状态。

    Args:
        config_name: 配置文件名（不含 ``.json``）。

    Returns:
        dict: ``{任务名: selected}``；未定义 ``daily_tasks`` 时为空字典。
    """
    path = CONFIG_DIR / f"{config_name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return {item["name"]: item.get("selected", False) for item in data.get("daily_tasks") or []}


def _configs_with_daily_tasks() -> list:
    """列出所有定义了 ``daily_tasks`` 的配置名。

    Returns:
        list: 配置名（不含扩展名），按字典序排列。
    """
    names = []
    for path in sorted(CONFIG_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("daily_tasks"):
            names.append(path.stem)
    return names


@pytest.mark.parametrize("config_name", _configs_with_daily_tasks())
def test_ended_activity_tasks_are_disabled(config_name: str) -> None:
    """已下架活动的日常任务在每个配置里都必须是 ``selected: false``。"""
    tasks = _load_daily_tasks(config_name)
    enabled = [name for name in ENDED_ACTIVITY_TASKS if tasks.get(name)]

    assert not enabled, (
        f"{config_name}.json 仍启用了已下架活动的日常任务 {enabled}；"
        "活动结束后必须置 selected: false，否则每天产生一条无意义的告警"
    )


def test_daily_tasks_selection_is_consistent_across_configs() -> None:
    """多个配置的日常任务选中集合必须一致（防止只改一个配置）。

    只有一个配置时该断言自动通过（集合无法互相对比），但扫描逻辑照常执行，
    恢复第二个配置时立即恢复横向校验。
    """
    configs = _configs_with_daily_tasks()
    assert len(configs) >= 1, f"预期至少一个配置定义 daily_tasks，实际 {configs}"

    baseline_name = configs[0]
    baseline = _load_daily_tasks(baseline_name)
    for other_name in configs[1:]:
        other = _load_daily_tasks(other_name)
        assert other == baseline, (
            f"{other_name}.json 与 {baseline_name}.json 的日常任务选中状态不一致："
            f"{other_name}={other} vs {baseline_name}={baseline}"
        )
