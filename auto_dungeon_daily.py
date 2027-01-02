"""auto_dungeon 每日收集模块。

本模块提供每日收集相关的操作管理。
"""

import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

import cv2
import numpy as np
from airtest.core.api import snapshot, touch

from auto_dungeon_config import CLICK_INTERVAL
from auto_dungeon_container import get_container
from auto_dungeon_navigation import (
    GameNotForegroundError,
    back_to_main,
    get_last_screenshot_error,
    is_game_foreground,
    open_map,
    save_error_screenshot,
)
from auto_dungeon_notification import send_notification
from auto_dungeon_ui import (
    click_back,
    find_all_texts,
    find_text,
    find_text_and_click,
    find_text_and_click_safe,
    switch_to,
    text_exists,
)
from auto_dungeon_utils import sleep

# 坐标常量
from coordinates import (
    DAILY_REWARD_BOX_OFFSET_Y,
    DAILY_REWARD_CONFIRM,
    DEPLOY_CONFIRM_BUTTON,
    EVENT_EXCHANGE_TAB_BUTTON,
    MAIL_CLAIM_ALL_BUTTON,
    ONE_KEY_DEPLOY,
    ONE_KEY_REWARD,
    QUICK_AFK_COLLECT_BUTTON,
)

FIRE_TOWER_EVENT_NAME = "fire_tower_ticket_exchange"

# 「领取主题奖励」里重新打开活动面板的尝试次数与每次的等待秒数。
#
# 2026-10-27 06:02 真机：OCR 把右侧「活动」图标与旁边一条聊天飘字框成**同一个**
# 检测框（text='暴击：（;)活动'、center=(585,235)），而该图标 10-16~10-26 十天真机
# 坐标稳定在 (667~671, 234~235) —— 取框中心点击偏了 84 像素，面板根本没打开，
# 于是「未识别到目标活动卡片」→ 整个步骤判失败，当天的券兑换也被一并跳过。
#
# 判据：**面板没打开 ≠ 活动卡片不存在**。重试落点优先取「文本恰好等于『活动』」
# 或**最窄**的检测框（同框噪声只会让框变宽、把中心推走）。
# 重试不会把已打开的面板点关：面板一旦真的打开，那个图标就被它盖住，
# 第二次查找必然落空，直接返回失败。
ACTIVITY_PANEL_RETRY_ATTEMPTS = 2
ACTIVITY_PANEL_SETTLE_SECONDS = 1.2

# 物品标识按**位置**命名而非颜色：每期活动可换的碎片会更换，
# 但那两行在列表里的位置固定不变，因此位置才是稳定的身份。
FIRE_TOWER_PURPLE_ITEM_KEY = "purple_first"
FIRE_TOWER_BLUE_ITEM_KEY = "blue_second"

# 目标行序：界面顺序每期固定不变，兑换后该行也不会从列表下架。
# 第一行 = 当期随从碎片（40 张券），第二行 = 蓝色随从碎片（30 张券）。
FIRE_TOWER_PURPLE_ROW_INDEX = 0
FIRE_TOWER_BLUE_ROW_INDEX = 1

# 两行的券价（真机观测值）。除了给界面一致性告警做参照，
# 它还是**行序的校验位**：行序是定位目标的唯一依据，而 OCR 偶发漏检
# 会让剩余行重新编号、把靠后的行当成「第 1 行」，此时按券价就能识破。
FIRE_TOWER_PURPLE_REQUIRED = 40
FIRE_TOWER_BLUE_REQUIRED = 30

# 兑换页应有的**行锚点**（「兑换」按钮）个数（2026-09-18 / 09-21 两次真机实测均为 5 行）。
# 读到的锚点数少于它说明 OCR 漏检了整行，行序已经不可信 ——
# 宁可整轮跳过，也不能赌「漏的不是前几行」而换错物品。
#
# ⚠️ 判据必须是「锚点数」而不是「带券价的行数」：真机 2026-10-16 实测
# 第 5 行是**一次性、已拥有**的物品，按钮区只显示「已拥有」、压根没有券价文字，
# 于是带券价的行只有 4 行。旧判据把它算成「少读一行」→ 整轮跳过兑换 +
# 误发「每日任务未完成」告警，而截图里 5 个「兑换」按钮一个不少。
# 锚点（按钮）是行序的唯一依据，券价只是它的校验位，二者不能混为一谈。
FIRE_TOWER_EXCHANGE_EXPECTED_ROWS = 5

# 兑换页读取的重试预算。
# 2026-10-02 真机实测：页面 5 行都已渲染、截图里券进度清晰可读，
# 但 OCR 只认出其中 3 行，只读一次就接受 → 行序闸门整轮跳过兑换 +
# 误发「每日任务未完成」告警。读到行数不足时重试，
# 并且**只重读、不点击**「兑换」标签（那个标签是开关，重复点会退回活动主页）。
EXCHANGE_STATE_READ_MAX_ATTEMPTS = 3
EXCHANGE_STATE_READ_RETRY_INTERVAL_SECONDS = 0.8

# 券进度文本的提取判据。
# 真机实测 OCR 会把券进度与其左侧紧邻的图标/描边噪声框进同一个检测框，
# 于是读成带前缀字符的文本：2026-10-02 行 0/行 2 读成「通10/40」「#10/30」，
# 2026-10-03 行 4 读成「临20/50」。这些行**检测到了**、只是文本带噪声，
# 而旧判据「整段必须恰好是 x/y」（全匹配）会把整行丢掉 → 读到行数不足 →
# 行序闸门整轮跳过兑换并误发告警（10-02、10-03 各一次，且重读补不齐，
# 因为噪声是稳定的而非抖动）。因此改为「文本中出现 x/y 即可」，
# 再用关键词排除「剩余次数：13/13」这类同样长得像 x/y 的干扰项。
EXCHANGE_PROGRESS_PATTERN = re.compile(r"(\d+)\s*/\s*(\d+)")
EXCHANGE_PROGRESS_IGNORE_KEYWORDS = ("次数",)

# 「/」被 OCR 认成「1」形态时的退化匹配（2027-01-02 真机）。
# 第 1 行（紫色目标）的「20/40」被读成「Q20140」：前缀噪声同 10-02/10-03，
# 而分隔符「/」变成了「1」。该行检测到了、锚点（兑换按钮）也齐备，
# 但文本不含「/」→ 被旧判据丢成非进度项 → 第 1 行状态缺失 →
# 「未读到第 1 行（紫色目标），本次跳过兑换」，券够了也会白丢一天。
# 券进度两侧都是两位数（券价 20~50，当前券数 ≤ 每周上限 70），
# 因此「前缀噪声 + 两位数字 + 1/l/I/| + 两位数字 + 后缀噪声」可安全视作 x/y。
EXCHANGE_PROGRESS_GLUED_PATTERN = re.compile(r"^\D*(\d{2})[1lI|](\d{2})\D*$")

# 「兑换」按钮与其内部券进度文字的纵坐标最大容差。
# 实测进度文字就印在按钮内部（按钮文字在上、券进度在下），
# 两者 y 差约 30px，相邻行的 y 差约 120px，40 足以区分。
EXCHANGE_BUTTON_PROGRESS_MAX_DY = 40

# 点击兑换后等待页面刷新、再复读状态确认券数变化的秒数
EXCHANGE_VERIFY_DELAY = 1.5

# 兑换/领奖成功后的奖励结算弹窗。它盖在兑换页上，
# 会让紧接着的复读读到 0 行（明明成功却被判成失败），需要先关掉。
EXCHANGE_REWARD_POPUP_TITLE = "恭喜获得"
EXCHANGE_REWARD_POPUP_MAX_CLOSE = 2

# 邮箱面板存在入场渲染延迟，首次找不到「一键领取」时的等待秒数
MAIL_PANEL_WAIT_SECONDS = 2.0

# 活动面板存在入场渲染延迟，首次找不到「兑换」标签时的等待秒数
EXCHANGE_TAB_WAIT_SECONDS = 2.0

# 活动主页「每上缴(N/5)次领取一次宝箱」里的上缴进度。
# 这是页面上唯一能反映「某一次点击是否真的缴上了」的反馈信号
# （真机 OCR 实测置信度 0.998，括号与 `/5` 都能稳定读出），
# 因此每次点击后复读它，发现「点了没缴上」就补点。
DONATE_PROGRESS_PATTERN = re.compile(r"每上缴\s*[（(]\s*(\d+)\s*/\s*(\d+)\s*[)）]")

# 点击上缴后等待页面刷新、再复读进度的秒数
DONATE_VERIFY_DELAY = 2.0

# 读不到进度文本时的退化上缴次数（与「每日可获得物资x5」对应）
DONATE_TARGET_TIMES = 5

# 同一次上缴允许的连续无进展补点次数。连续补点仍无进展说明界面
# 已不是预期的活动主页（弹窗遮挡、页面切换等），继续乱点会点到别处，
# 因此到此为止并告警，留待下次运行 —— 与兑换流程的保守原则一致。
DONATE_MAX_STALLS = 3

# 上缴次数上限的合理范围，用于剔除 OCR 把 `/5` 读成离谱数字的情况
DONATE_REQUIRED_MIN = 1
DONATE_REQUIRED_MAX = 20

# 找不到「上缴」按钮时的兜底点击坐标（位于上缴按钮中心附近）
DONATE_FALLBACK_CENTER = (360, 640)

# 「物资宝箱」领取按钮所在的 3x3 区域编号（右下）
DONATE_CLAIM_REGION = 9
# 上缴刚满额时宝箱按钮还在刷新，需等待后重试；单次查找超时与最多尝试次数
DONATE_CLAIM_WAIT_SECONDS = 2.0
DONATE_CLAIM_TIMEOUT = 3
DONATE_CLAIM_MAX_ATTEMPTS = 3
# 标记按钮已不可领取的文字。子串匹配「领取」会命中「已领取」，
# 必须在点击前排除，否则每天白点一次。
DONATE_CLAIM_DONE_MARK = "已领取"

# ====== 宝箱存量与挂机补充 ======

# 宝库面板里每个宝箱格子下方的存量行，形如「504/5」：
# 斜杠前是**当前存量**（靠挂机累积），斜杠后是每日可开启次数（固定 5）。
# OCR 真机实测 9 个格子全部读出且置信度 0.976~0.999。
CHEST_STOCK_PATTERN = re.compile(r"^(\d+)\s*/\s*(\d+)$")

# 存量行必须与所属「宝箱名」落在**同一个格子**里。
# 真机实测 3x3 布局：格子宽约 180px、同列纵向间距约 210px，
# 存量行在宝箱名正下方 34px 处。
# 只按纵向距离（容差 40px）不够 —— 左邻格的存量行与本格宝箱名
# dy 恰好也是 34px，会取到隔壁的箱子（2026-10-12 实测把军团宝箱的
# 422 当成了亡灵宝箱的存量）。因此纵向容差收紧到 40px 之内再叠一个
# 横向约束：|dx| 必须小于半格宽。
CHEST_STOCK_MAX_DY = 40
CHEST_STOCK_MAX_DX = 60

# 存量低于该值时，先在野外挂机一段时间再领。
# 大王定义：存量不足 400 就挂半小时，否则领几天就把存量领空、
# 每天开不满 30 个（面板底部「今日开启数量30/30」就是上限）。
CHEST_STOCK_TARGET = 400
CHEST_AFK_SECONDS = 30 * 60

# 挂机期间的轮询片长与心跳间隔。心跳必须显著小于编排器的日志停滞阈值
# （cron_run_all_dungeons.LOG_IDLE_TIMEOUT_SECONDS = 180），否则半小时的
# 静默挂机会被看门狗判成僵死，连模拟器一起杀掉重启。
CHEST_AFK_POLL_SECONDS = 5
CHEST_AFK_HEARTBEAT_SECONDS = 60

# 读取存量前进入宝库的面板渲染等待秒数
CHEST_VAULT_SETTLE_SECONDS = 2.0

# 进入「主城 → 宝库」的尝试次数上限。
# 2026-12-07 06:55 实测：挂机 1800 秒结束后**第一次** OCR 读取耗时 23.17 秒
# （AutoStopProxy 的空闲回收阈值恰好也是 30 分钟，与挂机时长撞在同一秒，
# 请求撞上容器冷启动），返回的却是一份**残缺结果** —— 整个区域只识别出
# 「宝库」1 条文本，底部导航的「主城」没识别到，于是被判「未能进入宝库」，
# 当天 5 次开箱直接放弃并误发「每日任务未完成」。容器热起来后紧接着的读取
# 就是正常的，所以重读即可恢复；但重读必须绕开 OCR 缓存（残缺结果已被缓存，
# dhash 相同会被直接命中 —— 实测 1.4 秒后的第二次尝试正是这样二次失败的）。
CHEST_VAULT_ENTER_ATTEMPTS = 3

# ====== 灵魂之塔签到 ======

# 主界面右侧的活动入口文字（实际为「灵魂之塔II」，OCR 偶发读成
# 「灵魂之塔!」，子串匹配「灵魂之塔」两种读法都能命中）。
# 该入口随活动下架而消失，找不到时按「活动已结束」显式告警，
# 与「猎魔试炼」的处理口径一致。
SOUL_TOWER_ENTRY_TEXT = "灵魂之塔"
# 入口的固定坐标兜底（主界面右侧第二列图标，2026-09-23 真机实测）。
SOUL_TOWER_ENTRY_FALLBACK = (577, 205)
# 面板打开的校验文字：底部标签行有「兑换」，主界面没有。
SOUL_TOWER_PANEL_MARK = "兑换"
# 面板底部「签到」标签（左一）的固定坐标兜底。页面标题也是「签到」，
# OCR 查找必须用区域限定到底部标签行（region 7）。
SOUL_TOWER_SIGNIN_TAB_FALLBACK = (118, 1030)
# 签到页已打开的校验文字：日历里的状态与底部累计进度文案。
SOUL_TOWER_CLAIMABLE_MARK = "可签到"
SOUL_TOWER_CLAIMED_MARK = "解锁"
SOUL_TOWER_PROGRESS_MARK = "累计签到"
# 签到页「一键签到」按钮（底部居中）的固定坐标兜底。
#
# 取值依据：日志里 OCR 真正读到的「键签到」共 5 次，坐标为
# (369, 1052) / (371, 1052) / (369, 1052) / (371, 1052) / (369, 1052)，
# 中心约 (370, 1052)；同期的底部标签行「签到」一直是 (138, 1025)，
# 说明面板布局未变。旧值 (368, 1015) 比按钮中心高 37px、落在按钮上沿之外，
# 2026-09-24 起 8 次兜底里有 5 次点不中（点完仍能读到「可签到」），
# 只能靠后面补点格子救回，多耗约 13 秒并产生一条误导性告警。
SOUL_TOWER_ONE_KEY_FALLBACK = (370, 1052)
# 签到日历第一个格子（第 1 天）图标的固定坐标兜底：
# 状态文字（解锁/可签到）偶尔不渲染，此时先点它刷新显示再复读。
SOUL_TOWER_FIRST_SLOT_FALLBACK = (76, 250)
# 签到成功后的奖励结算弹窗，与兑换流程共用关闭逻辑。
SOUL_TOWER_REWARD_POPUP_TITLE = "恭喜获得"
SOUL_TOWER_REWARD_POPUP_MAX_CLOSE = 2


@dataclass(frozen=True)
class EventExchangeItemState:
    """主题兑换项状态。

    Attributes:
        row_index: 列表中的行序号，从 0 开始。
        item_key: 兑换物品标识。
        required_tickets: 兑换所需奖券数量。
        current_tickets: 当前识别到的奖券数量。
        button_center: 对应“兑换”按钮的中心坐标。
        is_affordable_by_color: 价格颜色是否表现为可买状态。
    """

    row_index: int
    item_key: str
    required_tickets: int
    current_tickets: Optional[int]
    button_center: Optional[tuple[int, int]]
    is_affordable_by_color: Optional[bool]


class DailyCollectManager:
    """
    每日收集管理器
    负责处理所有每日收集相关的操作，包括：
    - 每日挂机奖励领取
    - 快速挂机领取
    - 随从派遣
    - 每日免费地下城领取
    """

    def __init__(self, config_loader=None, db=None):
        """初始化每日收集管理器。

        Args:
            config_loader: 配置加载器实例。
            db: DungeonProgressDB 实例。
        """
        self.config_loader = config_loader
        self.db = db
        self.logger = logging.getLogger(__name__)

        # 最近一次读取兑换页时数到的**行锚点**（「兑换」按钮）个数。
        # 由 :meth:`_load_fire_tower_exchange_states` 维护；为 None 表示
        # 调用方直接给了行状态、没有经过页面读取（此时判据退化为按行数比较）。
        self._exchange_anchor_count: Optional[int] = None

        # 任务映射：任务名称 -> (方法, 步骤key)
        self.TASK_MAPPING = {
            "领取挂机奖励": (self._collect_idle_rewards, "idle_rewards"),
            "购买商店每日": (self._buy_market_items, "buy_market_items"),
            "随从派遣": (self._handle_retinue_deployment, "retinue_deployment"),
            "每日免费地下城": (self._collect_free_dungeons, "free_dungeons"),
            "开启宝箱": (self._open_chests_wrapper, "open_chests"),
            "世界BOSS": (self._kill_world_boss_wrapper, "world_boss"),
            "领取邮件": (self._receive_mails, "receive_mails"),
            "领取主题奖励": (self._claim_event_rewards, "small_cookie"),
            "领取礼包": (self._collect_gifts, "collect_gifts"),
            # "领取广告奖励": (self._buy_ads_items, "buy_ads_items"),
            "猎魔试炼": (self._demonhunter_exam, "demonhunter_exam"),
            "灵魂之塔签到": (self._soul_tower_signin, "soul_tower_signin"),
        }

    def execute_task(self, task_name: str) -> bool:
        """根据任务名称执行每日任务。

        ``GameNotForegroundError`` 会被**放行**而不是当成单个任务的失败：
        它意味着游戏已经不在前台，此时后面每一个日常任务都会以同样的方式失败
        （各自白等一次 ``back_to_main`` 超时，2026-09-25 实测 8 个任务白耗
        约 2 分钟），并且都会发出一次内容相同、与真实原因无关的告警。
        直接抛给 ``main_wrapper`` 去走「超时 → 重启游戏」这条恢复路径，
        才是这个状态唯一有效的处理方式。

        这里只是最后一道闸门：各 step 方法内部的 ``except Exception`` 也必须
        先放行该异常，否则它会被就地降级成「本步骤失败」并补发一条与真实原因
        无关的告警（2026-09-26 实测记成「未找到商店: back_to_main 中止…」
        「兑换碎片失败, 请立即检查」）。

        Args:
            task_name: 任务名称。

        Returns:
            bool: 执行是否成功。

        Raises:
            GameNotForegroundError: 游戏已不在前台，需要重启游戏。
        """
        if task_name not in self.TASK_MAPPING:
            self.logger.warning(f"⚠️ 未知的每日任务: {task_name}")
            return False

        method, step_key = self.TASK_MAPPING[task_name]
        try:
            self.logger.info(f"🚀 执行每日任务: {task_name}")
            return self._run_step(step_key, method)
        except GameNotForegroundError:
            self.logger.error(
                f"🛑 游戏已不在前台，中止日常任务区并交由外层重启游戏（当前任务: {task_name}）"
            )
            raise
        except Exception as e:
            self.logger.error(f"❌ 执行每日任务 {task_name} 失败: {e}")
            save_error_screenshot(f"daily_{task_name}")
            # 异常路径绕过了 _run_step 的失败处理，这里补发告警
            self._notify_step_failure(step_key, f"抛出异常: {e}")
            return False

    def _open_chests_wrapper(self) -> bool:
        """开启宝箱。

        Returns:
            bool: 宝箱开启流程是否完成；未配置宝箱名称视为无需执行，返回 True。
        """
        if self.config_loader and self.config_loader.get_chest_name():
            return self._open_chests(self.config_loader.get_chest_name())

        self.logger.info("ℹ️ 未配置宝箱名称，跳过开启宝箱")
        return True

    def _kill_world_boss_wrapper(self) -> bool:
        """世界BOSS：最多尝试 3 次，任意一次成功即视为完成。

        Returns:
            bool: 3 次尝试中是否有一次成功。
        """
        for attempt in range(1, 4):
            if self._kill_world_boss():
                return True
            if attempt < 3:
                self.logger.info(f"🔁 世界BOSS 第 {attempt} 次未完成，准备重试")

        self.logger.warning("⚠️ 世界BOSS 连续 3 次未完成")
        return False

    @staticmethod
    def _summarize_match_result(result: Optional[dict[str, Any]]) -> str:
        """格式化 OCR/控件查找结果，便于日志输出。

        Args:
            result: 查找结果字典。

        Returns:
            适合日志打印的摘要文本。
        """
        if not result:
            return "None"

        center = result.get("center")
        text = result.get("text")
        confidence = result.get("confidence")
        return (
            f"text={text!r}, center={center}, confidence={confidence}"
            if text is not None or confidence is not None
            else f"center={center}"
        )

    def _run_step(self, step_name: str, func, *args, **kwargs) -> bool:
        """执行单个步骤，并按显式结果记录进度。

        只有步骤函数**显式返回 True** 才算成功：返回 False 或 None 一律视为未完成。
        历史上这里用 ``raw_result is not False`` 判定，而多数任务方法并不返回值
        （返回 None），于是无论实际做没做成都被记成完成 —— 数据库显示“已完成”，
        游戏里其实没领到，属于静默的假完成。收紧判定后，任何未显式声明成功的
        步骤都会保留未完成状态，并通过 :meth:`_notify_step_failure` 发出告警。

        Args:
            step_name: 步骤标识。
            func: 需要执行的步骤函数。
            *args: 传递给步骤函数的位置参数。
            **kwargs: 传递给步骤函数的关键字参数。

        Returns:
            bool: 步骤是否成功完成。
        """
        if self.db and self.db.is_daily_step_completed(step_name):
            self.logger.info(f"⏭️ 步骤 {step_name} 已完成，跳过")
            return True

        self.logger.info(f"🧩 开始执行步骤: {step_name}")
        raw_result = func(*args, **kwargs)
        step_succeeded = raw_result is True
        self.logger.info(
            "🧾 步骤 %s 执行结束，返回值=%r，判定成功=%s",
            step_name,
            raw_result,
            step_succeeded,
        )

        if not step_succeeded:
            self.logger.warning(f"⚠️ 步骤 {step_name} 未完成，本次不写入完成记录")
            self._notify_step_failure(step_name, raw_result)
            return False

        if self.db:
            self.db.mark_daily_step_completed(step_name)
            self.logger.info(f"💾 已记录每日步骤完成: {step_name}")

        return True

    @staticmethod
    def _failure_notice_marker(step_name: str, today: str) -> str:
        """返回“该步骤当天是否已告警”的标记文件路径。

        Args:
            step_name: 步骤标识。
            today: 逻辑日期（``YYYY-MM-DD``）。

        Returns:
            str: 标记文件的绝对路径。
        """
        # 基于项目根而不是 cwd：cron、测试、临时脚本的工作目录各不相同，
        # 用 cwd 会让「今天已告警过」的标记写散，去重失效 → 反复推送。
        from project_paths import resolve_project_path

        return str(resolve_project_path("log", "notify_state", f"{today}_{step_name}.flag"))

    def _resolve_notice_date(self) -> str:
        """返回告警去重用的逻辑日期（``YYYY-MM-DD``）。

        这里必须自己校验一遍再用：``db`` 在测试里常被换成替身对象，
        ``get_today_date()`` 会返回一个非字符串，拼进文件名后带 ``<>`` 等
        非法字符，在 Windows 上写标记直接失败。而去重标记写不进去，
        告警就会在每轮重试时反复推送。

        Returns:
            str: ``YYYY-MM-DD`` 格式的日期；读取异常时退回系统当天。
        """
        candidate = self.db.get_today_date() if self.db else None
        if isinstance(candidate, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            return candidate
        return datetime.now().strftime("%Y-%m-%d")

    def _notify_step_failure(self, step_name: str, raw_result: Any) -> None:
        """每日任务未完成时发送告警（Pushover），并附带现场截图。

        同一天内同一步骤只告警一次：整轮失败会触发 ``FLOW_MAX_RETRIES`` 次重试，
        若无去重会让同一个问题反复推送。标记文件写在
        ``log/notify_state/<逻辑日期>_<步骤>.flag``。

        Args:
            step_name: 步骤标识。
            raw_result: 步骤函数的原始返回值，用于区分“显式失败”与“未声明成功”。
        """
        today = self._resolve_notice_date()
        marker = self._failure_notice_marker(step_name, today)
        if os.path.exists(marker):
            self.logger.info(f"🔕 步骤 {step_name} 今日已告警过，跳过重复通知")
            return

        screenshot = save_error_screenshot(f"daily_step_{step_name}")
        if screenshot:
            screenshot_desc = os.path.basename(screenshot)
        else:
            # 「截图失败」本身不是可排查的信息，必须带上原因
            reason = get_last_screenshot_error() or "原因未知"
            screenshot_desc = f"（截图失败：{reason}）"
        if raw_result is False:
            result_desc = "返回 False（显式判定失败）"
        elif isinstance(raw_result, str):
            result_desc = raw_result
        else:
            result_desc = f"返回 {raw_result!r}（未声明成功）"

        message = (
            f"每日任务未完成：{step_name}\n" f"结果：{result_desc}\n" f"截图：{screenshot_desc}"
        )
        payload: dict[str, Any] = {"image": screenshot} if screenshot else {}

        try:
            sent = send_notification(
                title="⚠️ 每日任务未完成",
                message=message,
                provider="pushover",
                priority=1,
                **payload,
            )
            self.logger.info(f"📱 失败通知发送结果: {sent}")
        except Exception as e:
            # 通知失败不应影响主流程，更不应阻断后续任务的执行
            self.logger.warning(f"⚠️ 发送失败通知异常: {e}")
            return

        try:
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(f"{datetime.now().isoformat(timespec='seconds')} step={step_name}\n")
        except Exception as e:
            self.logger.debug(f"写入告警标记失败: {e}")

    def _parse_exchange_progress(self, text: str) -> tuple[Optional[int], Optional[int]]:
        """解析奖券进度文本。

        优先按 `x/y` 解析；若分隔符「/」被 OCR 认成「1」形态（真机 2027-01-02
        把「20/40」读成「Q20140」），退化为 :data:`EXCHANGE_PROGRESS_GLUED_PATTERN`
        解析，但要求 `当前券数 <= 所需券数`，否则判为无法解析（宁可留到下次也不换错）。

        Args:
            text: OCR 识别出的文本，例如 `40/40`。

        Returns:
            tuple[Optional[int], Optional[int]]: 当前奖券和所需奖券；
            无法解析时返回 `(None, None)`。
        """
        normalized_text = text.replace("O", "0").replace("o", "0").replace(" ", "").strip()
        match = EXCHANGE_PROGRESS_PATTERN.search(normalized_text)
        if match is not None:
            return int(match.group(1)), int(match.group(2))
        glued = EXCHANGE_PROGRESS_GLUED_PATTERN.match(normalized_text)
        if glued is not None:
            current_tickets, required_tickets = int(glued.group(1)), int(glued.group(2))
            if current_tickets <= required_tickets:
                return current_tickets, required_tickets
        return None, None

    @staticmethod
    def _extract_bbox(item: dict[str, Any]) -> Optional[list[list[int]]]:
        """提取 OCR 项的边界框。

        Args:
            item: OCR 结果项。

        Returns:
            Optional[list[list[int]]]: 标准化后的四点边界框。
        """
        bbox = item.get("bbox") or item.get("poly")
        if not bbox:
            return None
        return [[int(point[0]), int(point[1])] for point in bbox]

    def _capture_full_ocr(self, prefix: str) -> tuple[list[dict[str, Any]], Optional[str]]:
        """截取当前屏幕并返回全量 OCR 结果。

        Args:
            prefix: 临时截图文件名前缀，便于排查时区分来源。

        Returns:
            tuple[list[dict[str, Any]], Optional[str]]: OCR 结果及截图路径。
        """
        container = get_container()
        ocr_helper = container.ocr_helper
        if ocr_helper is None:
            self.logger.warning(f"⚠️ OCRHelper 未初始化，无法读取页面（{prefix}）")
            return [], None

        screenshot_path = os.path.join(
            ocr_helper.temp_dir,
            f"{prefix}_{uuid.uuid4().hex[:8]}.png",
        )
        snapshot_func = ocr_helper.snapshot_func or snapshot
        snapshot_func(filename=screenshot_path)
        return ocr_helper.find_all_matching_texts(
            screenshot_path, "", confidence_threshold=0.0
        ), screenshot_path

    def _capture_exchange_screen(self) -> tuple[list[dict[str, Any]], Optional[str]]:
        """截取当前兑换页并返回 OCR 结果。

        Returns:
            tuple[list[dict[str, Any]], Optional[str]]: OCR 结果及截图路径。
        """
        return self._capture_full_ocr("exchange")

    def _cleanup_temp_screenshot(self, screenshot_path: Optional[str]) -> None:
        """清理临时截图文件。

        Args:
            screenshot_path: 临时截图路径。

        Returns:
            None.
        """
        if screenshot_path and os.path.exists(screenshot_path):
            os.remove(screenshot_path)

    def _match_exchange_progress_for_button(
        self,
        button_item: dict[str, Any],
        progress_items: list[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        """为某个「兑换」按钮匹配它同一行的券进度文字。

        以按钮为锚点、按纵向距离找最近的进度文字，而不是反过来要求
        「按钮在进度文字右侧」。实测进度文字（如 `10/40`）就印在兑换按钮
        内部、位于按钮文字下方，按钮中心反而比进度文字更靠左，
        旧的「按钮 x 必须大于进度 x」判据会导致永远匹配不到按钮。

        Args:
            button_item: 「兑换」按钮 OCR 项。
            progress_items: 全部 `x/y` 形式的券进度 OCR 项。

        Returns:
            Optional[dict[str, Any]]: 匹配到的进度 OCR 项；找不到时返回 None。
        """
        button_center = button_item.get("center")
        if not button_center:
            return None

        candidates = []
        for item in progress_items:
            center = item.get("center")
            if not center:
                continue
            dy = abs(center[1] - button_center[1])
            if dy > EXCHANGE_BUTTON_PROGRESS_MAX_DY:
                continue
            candidates.append((dy, abs(center[0] - button_center[0]), item))

        if not candidates:
            return None

        candidates.sort(key=lambda candidate: (candidate[0], candidate[1]))
        return candidates[0][2]

    @staticmethod
    def _exchange_click_point(
        button_item: dict[str, Any],
        progress_item: dict[str, Any],
    ) -> Optional[tuple[int, int]]:
        """计算兑换按钮上的点击点。

        取按钮文字与券进度文字的中点：两者同在一个按钮内，
        中点是按钮内部最不容易点到相邻行的位置。

        Args:
            button_item: 「兑换」按钮 OCR 项。
            progress_item: 同行券进度 OCR 项。

        Returns:
            Optional[tuple[int, int]]: 点击坐标；缺少坐标时返回 None。
        """
        button_center = button_item.get("center")
        progress_center = progress_item.get("center")
        if not button_center or not progress_center:
            return None
        return (
            (button_center[0] + progress_center[0]) // 2,
            (button_center[1] + progress_center[1]) // 2,
        )

    @staticmethod
    def _resolve_fire_tower_item_key(row_index: int) -> str:
        """把行序映射为物品标识。

        页面顺序每期固定，因此标识取**行序**而非券价：券价在页面上并不唯一
        （实测有两行都是 30 张），而且每期可换的碎片会更换，用券价命名会错位。

        Args:
            row_index: 该行在列表中的序号，从 0 开始。

        Returns:
            str: 物品标识；非目标行时返回 `row_<n>` 形式。
        """
        if row_index == FIRE_TOWER_PURPLE_ROW_INDEX:
            return FIRE_TOWER_PURPLE_ITEM_KEY
        if row_index == FIRE_TOWER_BLUE_ROW_INDEX:
            return FIRE_TOWER_BLUE_ITEM_KEY
        return f"row_{row_index}"

    def _detect_exchange_affordable_by_color(
        self,
        screenshot_path: Optional[str],
        progress_item: dict[str, Any],
    ) -> Optional[bool]:
        """根据价格颜色辅助判断是否可兑换。

        Args:
            screenshot_path: 当前截图路径。
            progress_item: 奖券进度 OCR 项。

        Returns:
            Optional[bool]: `True` 表示更像白色可买态，`False` 表示更像红色不可买态，
            `None` 表示无法判断。
        """
        if screenshot_path is None:
            return None

        bbox = self._extract_bbox(progress_item)
        if bbox is None:
            return None

        image = cv2.imread(screenshot_path)
        if image is None:
            return None

        xs = [point[0] for point in bbox]
        ys = [point[1] for point in bbox]
        x_min, x_max = max(0, min(xs)), min(image.shape[1], max(xs))
        y_min, y_max = max(0, min(ys)), min(image.shape[0], max(ys))
        if x_max <= x_min or y_max <= y_min:
            return None

        region = image[y_min:y_max, x_min:x_max]
        if region.size == 0:
            return None

        hsv_region = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        white_mask = cv2.inRange(
            hsv_region,
            np.array([0, 0, 180]),
            np.array([180, 70, 255]),
        )
        red_mask_1 = cv2.inRange(
            hsv_region,
            np.array([0, 70, 80]),
            np.array([10, 255, 255]),
        )
        red_mask_2 = cv2.inRange(
            hsv_region,
            np.array([160, 70, 80]),
            np.array([180, 255, 255]),
        )
        red_mask = cv2.bitwise_or(red_mask_1, red_mask_2)

        total_pixels = region.shape[0] * region.shape[1]
        if total_pixels == 0:
            return None

        white_ratio = float(cv2.countNonZero(white_mask)) / float(total_pixels)
        red_ratio = float(cv2.countNonZero(red_mask)) / float(total_pixels)

        if white_ratio >= 0.08 and white_ratio > red_ratio:
            return True
        if red_ratio >= 0.08 and red_ratio > white_ratio:
            return False
        return None

    @staticmethod
    def _is_exchange_progress_text(text: str) -> bool:
        """判断 OCR 文本是否可作为一行的券进度。

        判据刻意放宽：只要文本中出现 `x/y` 即可，允许前后粘连 OCR 噪声字符
        （真机实测「通10/40」「#10/30」「临20/50」）。用「整段恰好是 x/y」的
        全匹配会把这些**已经检测到**的行丢掉，导致读到的行数不足、整轮跳过兑换。

        干扰项「剩余次数：13/13」同样是 `x/y` 形式，用关键词排除。

        另外「/」被认成「1」的「Q20140」这类（2027-01-02 真机）也要接受，
        见 :data:`EXCHANGE_PROGRESS_GLUED_PATTERN`；是否真的能解析成合法
        `(当前, 所需)` 由 :meth:`_parse_exchange_progress` 把关。

        Args:
            text: OCR 识别出的文本。

        Returns:
            bool: 该文本是否可作为券进度使用。
        """
        normalized = (text or "").strip()
        if not normalized:
            return False
        if any(keyword in normalized for keyword in EXCHANGE_PROGRESS_IGNORE_KEYWORDS):
            return False
        if EXCHANGE_PROGRESS_PATTERN.search(normalized) is not None:
            return True
        return EXCHANGE_PROGRESS_GLUED_PATTERN.match(normalized) is not None

    def _load_fire_tower_exchange_states(self) -> list[EventExchangeItemState]:
        """读取兑换页每一行的兑换状态。

        以页面上每个「兑换」按钮作为行锚点（按钮文字是整个列表里 OCR 最稳的元素），
        再为按钮匹配同一行内的券进度文字，最后按从上到下的顺序输出各行状态。

        券进度的识别对 OCR 噪声容忍（见 :meth:`_is_exchange_progress_text`）：
        真机实测进度文字常与左侧图标噪声粘连成「临20/50」这类文本，
        若用严格全匹配筛掉，会让**已检测到**的行凭空消失。

        Returns:
            list[EventExchangeItemState]: 兑换行状态列表，按行序排列。
                注意：**行序不等于列表下标** —— 没有券价文字的行（真机实测
                「已拥有」的一次性物品）会被跳过，因此返回的行数可能少于
                页面的行锚点数。判「页面是否读全」请用
                :meth:`_exchange_rows_complete`，它看的是行锚点数。
        """
        self._exchange_anchor_count = None
        ocr_results, screenshot_path = self._capture_exchange_screen()
        try:
            button_items = [
                item
                for item in ocr_results
                if (item.get("text") or "").strip() == "兑换" and item.get("center")
            ]
            progress_items = [
                item
                for item in ocr_results
                if self._is_exchange_progress_text(item.get("text") or "") and item.get("center")
            ]
            button_items.sort(key=lambda item: (item["center"][1], item["center"][0]))
            self._exchange_anchor_count = len(button_items)

            states = []
            for row_index, button_item in enumerate(button_items):
                progress_item = self._match_exchange_progress_for_button(
                    button_item,
                    progress_items,
                )
                if progress_item is None:
                    continue

                current_tickets, required_tickets = self._parse_exchange_progress(
                    progress_item.get("text", "")
                )
                if required_tickets is None:
                    continue

                states.append(
                    EventExchangeItemState(
                        row_index=row_index,
                        item_key=self._resolve_fire_tower_item_key(row_index),
                        required_tickets=required_tickets,
                        current_tickets=current_tickets,
                        button_center=self._exchange_click_point(
                            button_item,
                            progress_item,
                        ),
                        is_affordable_by_color=self._detect_exchange_affordable_by_color(
                            screenshot_path,
                            progress_item,
                        ),
                    )
                )

            self.logger.info(
                "🔎 兑换页读取到 %d 行（行锚点 %d 个）: %s",
                len(states),
                self._exchange_anchor_count,
                [
                    f"行{state.row_index} {state.required_tickets}张 "
                    f"{state.current_tickets}/{state.required_tickets} "
                    f"按钮={state.button_center}"
                    for state in states
                ],
            )
            return states
        finally:
            self._cleanup_temp_screenshot(screenshot_path)

    def _exchange_rows_complete(
        self,
        states: list[EventExchangeItemState],
    ) -> bool:
        """兑换页是否已读全（按**行锚点数**判断，而不是按带券价的行数）。

        判据是「页面上数到几个『兑换』按钮」：按钮是行序的唯一依据，
        漏检整行（连按钮一起丢）才会让后续行整体前移；而**有行、只是没有
        券价文字**（真机 2026-10-16 的「已拥有」一次性物品）不影响行序，
        不该被判成漏检。

        2026-10-02/10-03 的教训（只读到 3~4 行）属于另一类：那是行**已检测到**、
        只是文本粘连噪声被筛掉，已由 :meth:`_read_exchange_states_until_complete`
        重读补齐 + 放宽 :data:`EXCHANGE_PROGRESS_PATTERN` 解决。

        Args:
            states: 已读取的兑换行状态。

        Returns:
            bool: 行锚点齐备时返回 True。
        """
        anchors = self._exchange_anchor_count
        if anchors is None:
            # 调用方直接给了行状态（没经过页面读取），无从知道锚点数，
            # 退化为按行数判断 —— 与旧行为一致，宁可保守。
            anchors = len(states)
        return anchors >= FIRE_TOWER_EXCHANGE_EXPECTED_ROWS

    @staticmethod
    def _row_state(
        states: list[EventExchangeItemState],
        row_index: int,
    ) -> Optional[EventExchangeItemState]:
        """按固定的行序取目标行。

        目标位置由界面顺序决定，与券价无关：页面上同一券价可能有多行
        （实测有两行都是 30 张），按券价取值会取到错误的那一行。

        Args:
            states: 兑换行状态列表。
            row_index: 目标行序，从 0 开始。

        Returns:
            Optional[EventExchangeItemState]: 该行的状态；该行没读到时为 None。
        """
        return next((state for state in states if state.row_index == row_index), None)

    def _verify_fire_tower_exchange(
        self,
        item_state: EventExchangeItemState,
    ) -> Optional[bool]:
        """兑换后复读页面，确认该行券数确实减少。

        Args:
            item_state: 兑换前的行状态。

        Returns:
            Optional[bool]: `True` 表示券数减少（兑换成功）；`False` 表示券数没变
            （点击未生效）；`None` 表示读取不到、无法判断。
        """
        if item_state.current_tickets is None:
            return None

        sleep(EXCHANGE_VERIFY_DELAY, "等待兑换结果刷新")
        after_states = self._load_fire_tower_exchange_states()
        after_state = next(
            (state for state in after_states if state.row_index == item_state.row_index),
            None,
        )
        if after_state is None or after_state.current_tickets is None:
            self.logger.warning("⚠️ 兑换后无法复读第 %d 行状态", item_state.row_index)
            return None

        if after_state.current_tickets < item_state.current_tickets:
            return True
        if after_state.current_tickets >= after_state.required_tickets:
            self.logger.warning(
                "⚠️ 兑换后第 %d 行券数未变化（%d/%d），点击可能未生效",
                item_state.row_index,
                after_state.current_tickets,
                after_state.required_tickets,
            )
            return False
        return None

    def _can_redeem_fire_tower_item(self, item_state: EventExchangeItemState) -> bool:
        """判断目标物品当前是否可兑换。

        Args:
            item_state: 兑换项状态。

        Returns:
            bool: 当前是否满足兑换条件。
        """
        if item_state.button_center is None:
            return False
        if item_state.current_tickets is not None:
            return item_state.current_tickets >= item_state.required_tickets
        return item_state.is_affordable_by_color is True

    def _attempt_fire_tower_item_exchange(
        self,
        item_state: EventExchangeItemState,
    ) -> bool:
        """尝试兑换指定物品。

        Args:
            item_state: 兑换项状态。

        Returns:
            bool: 是否完成点击并确认。
        """
        if item_state.button_center is None:
            self.logger.warning("⚠️ 兑换项 %s 缺少按钮坐标，跳过", item_state.item_key)
            return False

        self.logger.info(
            "👆 兑换 %s: 需 %d 张, 当前 %s, 点击坐标=%s",
            item_state.item_key,
            item_state.required_tickets,
            item_state.current_tickets,
            item_state.button_center,
        )
        touch(item_state.button_center)
        sleep(CLICK_INTERVAL)

        # 兑换不一定弹确认框，「确定」只做尽力点击，不作为成败依据。
        # 必须用 exact：确认框里的提示语是「确定要兑换这件商品吗？」，
        # 它的前两个字就是「确定」，子串匹配会点中提示语（实测点在 (359,462)）
        # 而不是下方真正的按钮（(359,830)）—— 结果是确认框一直没关，
        # 复读页面被它挡住读到 0 行，明明点对了却判定成「兑换未生效」。
        if find_text_and_click_safe("确定", regions=[5], timeout=3, use_cache=False, exact=True):
            self.logger.info("✅ 兑换项 %s 已点击确认弹窗", item_state.item_key)
            sleep(CLICK_INTERVAL)

        # 兑换成功会弹「恭喜获得」，它同样压住兑换页，先关掉再复读
        self._dismiss_reward_popup()

        verified = self._verify_fire_tower_exchange(item_state)
        if verified is None:
            self.logger.warning(
                "⚠️ 兑换项 %s 无法确认券数变化，按未成功处理，留待下次重试",
                item_state.item_key,
            )
            return False
        if not verified:
            self.logger.warning("⚠️ 兑换项 %s 券数未减少，判定点击未生效", item_state.item_key)
            return False

        self.logger.info("✅ 兑换项 %s 券数已减少，确认兑换成功", item_state.item_key)
        return True

    def _dismiss_reward_popup(self) -> None:
        """关掉「恭喜获得」奖励结算弹窗。

        兑换或领宝箱成功后游戏会弹出奖励结算，它整块盖在兑换页上面，
        导致紧接着的复读读不到任何行 —— 明明兑换成功却被判成
        「无法确认券数变化，按未成功处理」（2026-09-21 真机实测）。

        仅在确实探测到弹窗标题时才点击，没弹窗时不做任何动作。

        Returns:
            None.
        """
        for _ in range(EXCHANGE_REWARD_POPUP_MAX_CLOSE):
            popup = find_text(
                EXCHANGE_REWARD_POPUP_TITLE,
                regions=[5],
                use_cache=False,
                timeout=2,
                raise_exception=False,
            )
            if not popup:
                return
            self.logger.info("🎁 检测到奖励弹窗，点击「确定」关闭")
            # 同样用 exact：弹窗内可能还有「确定要兑换…」之类的长句，
            # 子串匹配会点错。
            find_text_and_click_safe(
                "确定",
                regions=[5],
                timeout=2,
                use_cache=False,
                exact=True,
            )
            sleep(CLICK_INTERVAL)

    def _notify_exchange_failure(
        self,
        item_key: str,
        item_state: EventExchangeItemState,
    ) -> None:
        """券数已够却没能兑换成功时告警，避免静默漏领。

        与「券不够、留到下次」不同：券已足够就说明本次应当换到手，
        换不成属于异常（点击未生效、兑换后读不到页面等），需要人工看一眼。

        Args:
            item_key: 兑换物品标识。
            item_state: 兑换项状态。

        Returns:
            None.
        """
        self.logger.warning(
            "⚠️ 兑换项 %s 券数已够（%s/%d）却未兑换成功，发送告警",
            item_key,
            item_state.current_tickets,
            item_state.required_tickets,
        )
        self._notify_step_failure(
            f"exchange_{item_key}",
            f"券已够（{item_state.current_tickets}/{item_state.required_tickets}）但兑换未生效",
        )

    def _warn_on_unexpected_layout(self, states: list[EventExchangeItemState]) -> None:
        """券价与历史观测不一致时告警。

        界面顺序每期固定，但可换的碎片会更换，券价也可能随之变化 ——
        所以这里只告警、不改变行为（兑换判定一律以页面读数为准）。
        它同时能兜住另一种更隐蔽的情况：券价文本被 OCR 误读。

        Args:
            states: 当前兑换页行状态。

        Returns:
            None.
        """
        expected_prices = {
            FIRE_TOWER_PURPLE_ROW_INDEX: FIRE_TOWER_PURPLE_REQUIRED,
            FIRE_TOWER_BLUE_ROW_INDEX: FIRE_TOWER_BLUE_REQUIRED,
        }
        for row_index, expected in expected_prices.items():
            state = self._row_state(states, row_index)
            if state is not None and state.required_tickets != expected:
                self.logger.warning(
                    "⚠️ 第 %d 行券价读到 %d（观测 %d），可能本期碎片更换，请核对",
                    row_index + 1,
                    state.required_tickets,
                    expected,
                )

    def _redeem_fire_tower_ticket_items(
        self,
        states: Optional[list[EventExchangeItemState]] = None,
    ) -> bool:
        """按顺序兑换目标奖券物品。

        目标按**固定行序**定位：第一行是当期随从碎片（40 张券），
        第二行是蓝色随从碎片（30 张券）。界面顺序每期不变，
        兑换后该行也不会从列表下架，因此行序是稳定的锚点；
        每期变化的只是可换的碎片内容。

        顺序固定为「先紫后蓝」，同一期只各兑一次，兑换结果按期次写库，
        避免重复消耗奖券。紫色没换到手之前不会去换蓝色 —— 否则券被消耗掉，
        紫色就永远攒不到 40 张。

        判据一律取**页面真实券数**而非本地累计，因此漏运行几天、
        一次攒够 70 张时也能在同一轮里把两个都换到，不会漏领。

        Args:
            states: 已读取的兑换页行状态；为 None 时自行读取
                （调用方刚读过时可直接传入，省掉一次 OCR）。

        Returns:
            bool: 本次是否至少成功兑换一个目标物品。
        """
        cycle_id = self.db.get_event_cycle_id() if self.db else None
        if states is None:
            states = self._load_fire_tower_exchange_states()
        self._warn_on_unexpected_layout(states)

        if not states:
            # 一行都读不到说明没切到兑换页、或页面变了、或 OCR 挂了 ——
            # 此时无法判断券数，也就无法判断是不是漏领，
            # 必须让大王看一眼，不能静默跳过。
            self.logger.warning("⚠️ 兑换页未读到任何行（可能没切到兑换页），发送告警")
            self._notify_step_failure("exchange_page", "兑换页未读到任何行")
            return False

        if not self._exchange_rows_complete(states):
            # 行序来自「按钮枚举」的序号：漏检任意一整行（连「兑换」按钮一起丢），
            # 后面的行都会整体前移，「第 1 行」就变成了列表里靠后的行 ——
            # 点下去会换错物品、白耗奖券（2026-09-21 真机实测：漏检前 3 行后
            # 只读到 2 行，「第 1 行」实为列表第 4 行）。
            # 锚点不足就整轮跳过，留到下次。
            #
            # ⚠️ 注意不能改回 `len(states) < N`：真机 2026-10-16 的第 5 行是
            # 「已拥有」的一次性物品、没有券价文字，行数天然只有 4，
            # 那种情况行序仍然可信（见 :meth:`_exchange_rows_complete`）。
            self.logger.warning(
                "⚠️ 兑换页只读到 %d 行、行锚点 %s 个（应有 %d 个），疑似 OCR 漏检导致行序错位，本次跳过兑换",
                len(states),
                self._exchange_anchor_count,
                FIRE_TOWER_EXCHANGE_EXPECTED_ROWS,
            )
            self._notify_step_failure(
                "exchange_incomplete_rows",
                f"兑换页只读到 {len(states)} 行、行锚点 {self._exchange_anchor_count} 个"
                f"（应有 {FIRE_TOWER_EXCHANGE_EXPECTED_ROWS} 个），"
                "疑似 OCR 漏检导致行序错位，已跳过兑换避免换错",
            )
            return False

        purple_completed = bool(
            self.db
            and self.db.is_event_item_completed(
                FIRE_TOWER_EVENT_NAME,
                FIRE_TOWER_PURPLE_ITEM_KEY,
                cycle_id=cycle_id,
            )
        )
        purple_state = self._row_state(states, FIRE_TOWER_PURPLE_ROW_INDEX)
        redeemed_any = False

        if not purple_completed:
            if purple_state is None:
                # 行序是定位目标的唯一依据，第 1 行读不到就无法确认行序映射
                # 是否完整，此时乱点会换错行、白耗奖券，宁可留到下次。
                self.logger.warning(
                    "⚠️ 兑换页未读到第 %d 行（紫色目标），本次跳过兑换",
                    FIRE_TOWER_PURPLE_ROW_INDEX + 1,
                )
                return False
            if purple_state.required_tickets != FIRE_TOWER_PURPLE_REQUIRED:
                # 行序是定位目标的唯一依据，而 OCR 偶发漏检几行时，剩下的行会
                # 重新编号 —— 「第 1 行」就变成了列表里靠后的那一行，此时点击
                # 会换错物品、白耗奖券（2026-09-21 真机出现过只读到 2 行、
                # 「第 1 行」实为列表第 4 行的情况）。券价就是行序的校验位，
                # 对不上说明看到的不是真正的第 1 行，宁可留到下次。
                self.logger.warning(
                    "⚠️ 兑换页第 %d 行券价读到 %d（期望 %d），疑似行序错位，本次跳过兑换",
                    FIRE_TOWER_PURPLE_ROW_INDEX + 1,
                    purple_state.required_tickets,
                    FIRE_TOWER_PURPLE_REQUIRED,
                )
                self._notify_step_failure(
                    "exchange_row_order",
                    f"兑换页疑似行序错位：第 1 行券价读到 {purple_state.required_tickets}"
                    f"（期望 {FIRE_TOWER_PURPLE_REQUIRED}），已跳过兑换避免换错",
                )
                return False
            if not self._can_redeem_fire_tower_item(purple_state):
                self.logger.info(
                    "ℹ️ 紫色物品本次不可兑换（券 %s/%d），停止后续兑换",
                    purple_state.current_tickets,
                    purple_state.required_tickets,
                )
                return False
            if not self._attempt_fire_tower_item_exchange(purple_state):
                self._notify_exchange_failure(FIRE_TOWER_PURPLE_ITEM_KEY, purple_state)
                return False
            if self.db:
                self.db.mark_event_item_completed(
                    FIRE_TOWER_EVENT_NAME,
                    FIRE_TOWER_PURPLE_ITEM_KEY,
                    cycle_id=cycle_id,
                )
            redeemed_any = True
            states = self._load_fire_tower_exchange_states()

        blue_completed = bool(
            self.db
            and self.db.is_event_item_completed(
                FIRE_TOWER_EVENT_NAME,
                FIRE_TOWER_BLUE_ITEM_KEY,
                cycle_id=cycle_id,
            )
        )
        if blue_completed:
            return redeemed_any

        blue_state = self._row_state(states, FIRE_TOWER_BLUE_ROW_INDEX)
        if blue_state is None:
            self.logger.info(
                "ℹ️ 兑换页未读到第 %d 行（蓝色目标），本次跳过",
                FIRE_TOWER_BLUE_ROW_INDEX + 1,
            )
            return redeemed_any
        if blue_state.required_tickets != FIRE_TOWER_BLUE_REQUIRED:
            # 同紫色目标：券价对不上说明行序错位，跳过而不是冒险点。
            self.logger.warning(
                "⚠️ 兑换页第 %d 行券价读到 %d（期望 %d），疑似行序错位，跳过蓝色兑换",
                FIRE_TOWER_BLUE_ROW_INDEX + 1,
                blue_state.required_tickets,
                FIRE_TOWER_BLUE_REQUIRED,
            )
            self._notify_step_failure(
                "exchange_row_order_blue",
                f"兑换页疑似行序错位：第 2 行券价读到 {blue_state.required_tickets}"
                f"（期望 {FIRE_TOWER_BLUE_REQUIRED}），已跳过兑换避免换错",
            )
            return redeemed_any
        if not self._can_redeem_fire_tower_item(blue_state):
            self.logger.info("ℹ️ 蓝色物品本次不可兑换")
            return redeemed_any

        if not self._attempt_fire_tower_item_exchange(blue_state):
            self._notify_exchange_failure(FIRE_TOWER_BLUE_ITEM_KEY, blue_state)
            return redeemed_any

        if self.db:
            self.db.mark_event_item_completed(
                FIRE_TOWER_EVENT_NAME,
                FIRE_TOWER_BLUE_ITEM_KEY,
                cycle_id=cycle_id,
            )
        return True

    def collect_daily_rewards(self):
        """执行所有每日收集操作。

        Returns:
            bool: 所有步骤是否全部完成。
        """
        self.logger.info("=" * 60)
        self.logger.info("🎁 开始执行每日收集操作")
        self.logger.info("=" * 60)

        all_steps_completed = True

        try:
            # 1. 领取每日挂机奖励
            all_steps_completed &= self._run_step(
                "idle_rewards",
                self._collect_idle_rewards,
            )

            # 2. 购买商店每日
            all_steps_completed &= self._run_step(
                "buy_market_items",
                self._buy_market_items,
            )

            # 3. 执行随从派遣
            all_steps_completed &= self._run_step(
                "retinue_deployment",
                self._handle_retinue_deployment,
            )

            # 4. 领取每日免费地下城
            all_steps_completed &= self._run_step(
                "free_dungeons",
                self._collect_free_dungeons,
            )

            # 5. 开启宝箱（如果配置了宝箱名称）
            if self.config_loader and self.config_loader.get_chest_name():
                all_steps_completed &= self._run_step(
                    "open_chests",
                    self._open_chests,
                    self.config_loader.get_chest_name(),
                )

            # 6. 打三次世界 boss
            all_steps_completed &= self._run_step(
                "world_boss",
                self._kill_world_boss_wrapper,
            )

            # 7. 领取邮件
            all_steps_completed &= self._run_step("receive_mails", self._receive_mails)

            # 8. 领取各种主题奖励
            all_steps_completed &= self._run_step(
                "small_cookie",
                self._claim_event_rewards,
            )

            # 9. 领取礼包
            all_steps_completed &= self._run_step("collect_gifts", self._collect_gifts)

            # 10. 领取广告奖励
            all_steps_completed &= self._run_step(
                "buy_ads_items",
                self._buy_ads_items,
            )

            # 11. 猎魔试炼
            all_steps_completed &= self._run_step(
                "demonhunter_exam",
                self._demonhunter_exam,
            )

            # 12. 灵魂之塔签到（限时活动，入口消失时显式告警）
            all_steps_completed &= self._run_step(
                "soul_tower_signin",
                self._soul_tower_signin,
            )

            self.logger.info("=" * 60)
            if all_steps_completed:
                self.logger.info("✅ 每日收集操作全部完成")
            else:
                self.logger.warning("⚠️ 每日收集存在未完成步骤，等待下次继续执行")
            self.logger.info("=" * 60)
            return all_steps_completed

        except Exception as e:
            self.logger.error(f"❌ 每日收集操作失败: {e}")
            raise

    def _collect_gifts(self) -> bool:
        """领取礼包。

        Returns:
            bool: 是否成功打开「礼包」界面并走完领取流程。
        """
        self.logger.info("领取礼包")
        back_to_main()
        if not find_text_and_click_safe("礼包", regions=[3]):
            self.logger.warning("⚠️ 未找到「礼包」入口，本次不记录完成")
            back_to_main()
            return False

        find_text_and_click_safe("旅行日志", regions=[3])
        find_text_and_click_safe("领取奖励", regions=[8])
        back_to_main()
        return True

    def _demonhunter_exam(self) -> bool:
        """猎魔试炼。

        该活动会下线。入口找不到即视为未完成，而不是静默记成成功。

        Returns:
            bool: 是否成功进入猎魔试炼并完成签到。
        """
        self.logger.info("猎魔试炼")
        back_to_main()

        try:
            if not find_text_and_click_safe("猎魔试炼"):
                self.logger.warning("⚠️ 未找到「猎魔试炼」入口，活动可能已结束，本次不记录完成")
                back_to_main()
                return False

            find_text_and_click_safe("签到")
            find_text_and_click_safe("一键签到")
            back_to_main()
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.error(f"❌ 猎魔试炼失败: {e}, 活动可能已结束")
            back_to_main()
            return False

    def _soul_tower_signin(self) -> bool:
        """灵魂之塔每日签到。

        流程：主界面点「灵魂之塔」入口 → 面板底部「签到」标签 →
        读到「可签到」格子时点「一键签到」→ 关掉奖励弹窗 →
        复读确认「可签到」已消失。页面上没有「可签到」但有「解锁」
        视为当天已签过；两种状态文字都没渲染时，先点第一个格子图标
        刷新显示再复读一次（大王 2026-09-23 给出的口径）。

        Returns:
            bool: 当天已签到或本次签到成功返回 True；入口消失（活动结束）、
            签到页打不开或签到未生效返回 False。
        """
        self.logger.info("🗼 灵魂之塔签到")
        back_to_main()

        try:
            if not self._enter_soul_tower_panel():
                back_to_main()
                return False

            if not self._open_soul_tower_signin_tab():
                back_to_main()
                return False

            if not self._claim_soul_tower_signin():
                back_to_main()
                return False

            back_to_main()
            self.logger.info("✅ 灵魂之塔签到完成")
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 灵魂之塔签到异常: {e}")
            back_to_main()
            return False

    def _enter_soul_tower_panel(self) -> bool:
        """从主界面进入灵魂之塔面板，点击后校验面板确实打开。

        入口是限时活动图标，活动结束后从主界面消失 —— 此时按「活动已结束」
        告警并返回 False，而不是静默记成成功。OCR 点击失败时退化为
        固定坐标兜底，兜底后同样要复读校验。

        Returns:
            bool: 面板是否成功打开。
        """
        if find_text_and_click_safe(SOUL_TOWER_ENTRY_TEXT, timeout=5, use_cache=False):
            sleep(2, "等待灵魂之塔面板打开")
            if find_text(SOUL_TOWER_PANEL_MARK, use_cache=False, timeout=3):
                return True

        touch(SOUL_TOWER_ENTRY_FALLBACK)
        sleep(2, "固定坐标兜底后等待面板打开")
        if find_text(SOUL_TOWER_PANEL_MARK, use_cache=False, timeout=3):
            self.logger.info("ℹ️ 灵魂之塔: OCR 入口未命中，固定坐标兜底成功")
            return True

        self.logger.warning("⚠️ 灵魂之塔: 未找到活动入口，活动可能已结束，本次不记录完成")
        return False

    def _open_soul_tower_signin_tab(self) -> bool:
        """切到灵魂之塔面板底部的「签到」标签并确认签到页已打开。

        页面标题同样是「签到」，直接全屏查找会命中标题，
        因此 OCR 查找限定在底部标签行（region 7）。

        Returns:
            bool: 签到页是否已打开。
        """
        if find_text_and_click_safe("签到", regions=[7], use_cache=False, timeout=3):
            sleep(1.5, "等待签到页渲染")
            if self._soul_tower_signin_page_loaded():
                return True

        touch(SOUL_TOWER_SIGNIN_TAB_FALLBACK)
        sleep(1.5, "固定坐标兜底后等待签到页渲染")
        if self._soul_tower_signin_page_loaded():
            self.logger.info("ℹ️ 灵魂之塔: 「签到」标签固定坐标兜底成功")
            return True

        self.logger.warning("⚠️ 灵魂之塔: 未能切到「签到」标签页")
        return False

    def _soul_tower_signin_page_loaded(self) -> bool:
        """判断灵魂之塔的签到页是否已经打开。

        以日历状态文字（解锁/可签到）与底部累计进度文案为信号，
        三者任一可见即认为页面已打开。

        Returns:
            bool: 签到页是否已打开。
        """
        return bool(
            find_text(SOUL_TOWER_PROGRESS_MARK, use_cache=False, timeout=3)
            or find_text(SOUL_TOWER_CLAIMED_MARK, use_cache=False, timeout=2)
            or find_text(SOUL_TOWER_CLAIMABLE_MARK, use_cache=False, timeout=2)
        )

    def _find_soul_tower_claimable_slot(self):
        """查找签到日历上「可签到」的格子。

        Returns:
            GameElement: 「可签到」格子元素；没有则返回空元素（falsy）。
        """
        return find_text(SOUL_TOWER_CLAIMABLE_MARK, use_cache=False, timeout=3)

    def _claim_soul_tower_signin(self) -> bool:
        """执行签到并复读确认「可签到」格子已消失。

        首选「一键签到」：OCR 偶发把「一键签到」读成「键签到」，
        而子串「键签到」同时兼容两种读法，且不会误命中
        「购买高级签到」（不含「键签到」）。一键按钮点不到时退化为
        固定坐标。签到后仍有「可签到」格子则补点该格子一次，
        仍在则判失败并告警，绝不无限补点。

        Returns:
            bool: 签到是否确认生效。
        """
        claimable = self._find_soul_tower_claimable_slot()
        if not claimable:
            if find_text(SOUL_TOWER_CLAIMED_MARK, use_cache=False, timeout=3):
                self.logger.info("ℹ️ 灵魂之塔: 无「可签到」格子，今日已签到")
                return True
            # 状态文字没渲染：点第一个格子图标刷新显示后再读一次
            self.logger.info("ℹ️ 灵魂之塔: 签到页状态文字未渲染，点击第一个格子图标刷新")
            touch(SOUL_TOWER_FIRST_SLOT_FALLBACK)
            sleep(1.5, "等待签到页状态刷新")
            claimable = self._find_soul_tower_claimable_slot()
            if not claimable:
                if find_text(SOUL_TOWER_CLAIMED_MARK, use_cache=False, timeout=3):
                    self.logger.info("ℹ️ 灵魂之塔: 刷新后确认今日已签到")
                    return True
                self.logger.warning("⚠️ 灵魂之塔: 既无「可签到」也无「解锁」，无法确认签到状态")
                return False

        pressed_by_ocr = bool(
            find_text_and_click_safe("键签到", regions=[8], use_cache=False, timeout=3)
        )
        if not pressed_by_ocr:
            self.logger.info(
                "ℹ️ 灵魂之塔: 未读到「一键签到」，固定坐标兜底 %s", SOUL_TOWER_ONE_KEY_FALLBACK
            )
            touch(SOUL_TOWER_ONE_KEY_FALLBACK)
        sleep(2, "等待签到请求完成")
        self._close_soul_tower_reward_popup()

        # 成功判据 = 复读页面，「可签到」格子确实消失
        remain = self._find_soul_tower_claimable_slot()
        if remain:
            # 兜底坐标点不中时，「仍可签到」与「一键签到没生效」是两码事，
            # 告警必须写清是按哪条路径点的，否则会把坐标问题误读成签到失败。
            pressed_via = "一键签到" if pressed_by_ocr else "固定坐标兜底"
            self.logger.warning(
                "⚠️ 灵魂之塔: %s后仍有「可签到」格子，补点该格子（仅一次）", pressed_via
            )
            remain.click()
            sleep(2, "等待补点签到完成")
            self._close_soul_tower_reward_popup()
            if self._find_soul_tower_claimable_slot():
                self.logger.warning("⚠️ 灵魂之塔: 补点后「可签到」格子仍在，签到未生效")
                return False

        return True

    def _close_soul_tower_reward_popup(self) -> None:
        """关闭灵魂之塔签到成功后的「恭喜获得」奖励弹窗。

        弹窗会盖住签到页，不关掉会让复读读到旧界面、把成功误判成失败。
        确认按钮用 ``exact=True`` 匹配「确定」，避免命中「确定要兑换…」
        一类的提示语（项目既定口径）。

        """
        for _ in range(SOUL_TOWER_REWARD_POPUP_MAX_CLOSE):
            if not find_text(SOUL_TOWER_REWARD_POPUP_TITLE, use_cache=False, timeout=2):
                return
            if not find_text_and_click_safe(
                "确定", exact=True, regions=[4, 5, 6], use_cache=False, timeout=3
            ):
                self.logger.warning("⚠️ 灵魂之塔: 奖励弹窗「确定」未命中，固定坐标兜底")
                touch((351, 758))
            sleep(1, "等待弹窗关闭")

    def _read_exchange_states_until_complete(
        self,
        existing: Optional[list[EventExchangeItemState]] = None,
        max_attempts: int = EXCHANGE_STATE_READ_MAX_ATTEMPTS,
    ) -> list[EventExchangeItemState]:
        """反复读取兑换页，直到读满预期行数或重试次数用尽。

        只重新截图 + OCR，**绝不点击**页面元素 —— 调用方可能已经停在兑换页，
        而切页的「兑换」标签是开关，重复点击会退回活动主页（见
        :meth:`_open_exchange_tab`），所以补齐行数只能靠重读。

        为什么需要它：2026-10-02 真机实测（法师小号实例，已下线，06:11），页面 5 行全部
        已渲染、错误截图里 `10/40`、`10/30`、`10/30`、`10/20`、`10/50` 肉眼
        清晰可读，OCR 却只认出 3 行。旧逻辑把「读到非空」当成成功，于是这次
        部分读取被直接采纳，行序闸门判定「行数不足」→ 整轮跳过兑换，还发了
        一条「每日任务未完成」告警（同刻另一个会话同代码路径读到 5 行，
        说明是 OCR 抖动而非页面问题）。多读一两次即可补齐。

        ⚠️ 「读满了没有」不能按带券价的行数算（真机 2026-10-16 的第 5 行是
        「已拥有」的一次性物品，天然没有券价文字），判据见
        :meth:`_exchange_rows_complete` —— 否则会为一个**稳定**的页面形态
        白打三次 OCR（重读永远补不齐，见 2026-10-03 的教训）。

        Args:
            existing: 已经读到的一次结果；为空时先自己读一次。
            max_attempts: 最多读取次数（`existing` 也计入其中）。

        Returns:
            list[EventExchangeItemState]: 行状态列表。始终返回**行数最多**的
                一次结果，因此即便始终读不满也不会比只读一次更差；
                读满时提前返回，不会白白多打 OCR。
        """
        best = list(existing) if existing else []
        if self._exchange_rows_complete(best):
            return best

        reads_done = 1 if existing else 0
        while reads_done < max_attempts:
            reads_done += 1
            self.logger.warning(
                "⚠️ 兑换页只读到 %d 行、行锚点 %s 个（应有 %d 个），重新读取（第 %d/%d 次）",
                len(best),
                self._exchange_anchor_count,
                FIRE_TOWER_EXCHANGE_EXPECTED_ROWS,
                reads_done,
                max_attempts,
            )
            sleep(EXCHANGE_STATE_READ_RETRY_INTERVAL_SECONDS, "等待兑换页重新渲染")
            current = self._load_fire_tower_exchange_states()
            if len(current) > len(best):
                best = current
            if self._exchange_rows_complete(best):
                self.logger.info(
                    "✅ 兑换页重新读取后补齐到 %d 行（共读取 %d 次）",
                    len(best),
                    reads_done,
                )
                return best

        return best

    def _open_exchange_tab(self) -> list[EventExchangeItemState]:
        """切到活动面板的兑换页并返回行状态。

        活动面板底部的「兑换」是**图形标签**，实测 OCR 读不出它的文字
        （底部只能读到「用海盗奖券兑换物品」这类描述），而兑换页每一行又各有
        一个「兑换」按钮。于是按文字查找会出两个问题：

        1. 找不到标签，历史上整个兑换流程因此被静默跳过（券够了也换不到）
        2. 行内按钮同样落在 3x3 网格的 region 9，会被当成标签点击 ——
           实测点中第 5 行按钮会弹出「确定要兑换这件商品吗？」，券够时就会买错东西

        所以标签只能按固定坐标点击。但该按钮是**开关**：已经停在兑换页时再点一次
        会退回活动主页（实测第 1 次点击后读不到行、第 2 次点击才回来）。
        因此先读一次页面 —— 已经在兑换页就直接复用，不在才点。

        读到但**行数不足**时不再直接交给行序闸门：那多半只是 OCR 漏检了一两个
        券进度文字（真机实测 2026-10-02），交给
        :meth:`_read_exchange_states_until_complete` 重读补齐（只重读、不点标签）。

        Returns:
            list[EventExchangeItemState]: 兑换页行状态；没能打开时返回空列表。
        """
        states = self._load_fire_tower_exchange_states()
        if states:
            states = self._read_exchange_states_until_complete(states)
            self.logger.info("🔎 主题奖励: 兑换页已打开，读到 %d 行", len(states))
            return states

        for attempt in (1, 2):
            sleep(
                EXCHANGE_TAB_WAIT_SECONDS,
                "等待活动面板渲染完成" if attempt == 1 else "等待兑换页切换完成",
            )
            touch(EVENT_EXCHANGE_TAB_BUTTON)
            sleep(CLICK_INTERVAL)
            states = self._load_fire_tower_exchange_states()
            if states:
                states = self._read_exchange_states_until_complete(states)
                self.logger.info(
                    "🔎 主题奖励: 已打开兑换页（第 %d 次点击标签，读到 %d 行）",
                    attempt,
                    len(states),
                )
                return states
            self.logger.warning(
                "⚠️ 主题奖励: 点击「兑换」标签后仍未读到兑换页（第 %d 次）",
                attempt,
            )
        return []

    def _read_donate_progress(self) -> Optional[tuple[int, int]]:
        """读取活动主页上的上缴进度。

        进度来自「每上缴(N/5)次领取一次宝箱」这行说明文字。用完全匹配的
        正则提取，不会把「上缴」按钮本身或其它含数字的文案误当成进度。

        一条候选越界（OCR 多认/认错一位数字）时**不再立刻放弃整页**：继续
        扫描后面的候选，只要有一条通过校验就采用它。全部候选都不合法时才
        判定为读不到，并且把原始文本一并写进日志 —— 否则事后只能看到
        「读到 15/5」，无从判断到底哪几个字被认错。

        Returns:
            Optional[tuple[int, int]]: `(已上缴次数, 需要上缴次数)`；
            读不到、或所有候选都不在合理范围内时返回 `None`。
        """
        ocr_results, screenshot_path = self._capture_full_ocr("donate")
        try:
            raw_candidates: list[str] = []
            for item in ocr_results:
                text = (item.get("text") or "").strip()
                match = DONATE_PROGRESS_PATTERN.search(text)
                if match is None:
                    continue
                raw_candidates.append(text)
                done_count = int(match.group(1))
                required_count = int(match.group(2))
                if not DONATE_REQUIRED_MIN <= required_count <= DONATE_REQUIRED_MAX:
                    self.logger.warning(
                        "⚠️ 主题奖励: 上缴次数上限读到 %d（原文 %r），超出合理范围，视为读错",
                        required_count,
                        text,
                    )
                    continue
                if done_count > required_count:
                    self.logger.warning(
                        "⚠️ 主题奖励: 上缴进度读到 %d/%d（原文 %r），已完成数超过上限，视为读错",
                        done_count,
                        required_count,
                        text,
                    )
                    continue
                if len(raw_candidates) > 1:
                    self.logger.info(
                        "🔎 主题奖励: 上缴进度有 %d 条候选，采用 %d/%d（原文 %r）",
                        len(raw_candidates),
                        done_count,
                        required_count,
                        text,
                    )
                return done_count, required_count
            if raw_candidates:
                self.logger.warning(
                    "⚠️ 主题奖励: 上缴进度 %d 条候选全部不合法，原始文本=%s",
                    len(raw_candidates),
                    raw_candidates,
                )
            return None
        finally:
            self._cleanup_temp_screenshot(screenshot_path)

    def _donate_event_materials(self, donate_center: tuple[int, int]) -> bool:
        """连续上缴活动物资，直到进度满额。

        每次点击后复读「每上缴(N/5)次」进度确认这一下是否真的生效：
        没生效就补点。这样即使某次点击被卡掉（网络抖动、界面还在动画），
        也能靠补点把次数补齐，不会再出现「点 5 次实际只缴上 3 次」。

        目标次数取页面读到的 `/N`，因此游戏调整每日次数时会自动适配。

        Args:
            donate_center: 「上缴」按钮中心坐标。

        Returns:
            bool: 是否确认达到目标上缴次数。
        """
        progress = self._read_donate_progress()
        if progress is None:
            # 页面上读不到进度就无法确认是否缴上。此时退化为原来的盲点行为
            # （不比改动前更差），但要告警，避免静默漏缴。
            self.logger.warning(
                "⚠️ 主题奖励: 读不到上缴进度，退化为盲点 %d 次，可能漏缴",
                DONATE_TARGET_TIMES,
            )
            for _ in range(DONATE_TARGET_TIMES):
                touch(donate_center)
                sleep(CLICK_INTERVAL)
            return False

        done_count, required_count = progress
        if done_count >= required_count:
            self.logger.info(
                "ℹ️ 主题奖励: 今日上缴已完成 %d/%d，无需再缴",
                done_count,
                required_count,
            )
            return True

        stalls = 0
        # 每次成功推进前最多允许 DONATE_MAX_STALLS-1 次失败（再失败就 break），
        # 因此推进一次最多消耗 DONATE_MAX_STALLS 次点击，乘上剩余次数即为上界。
        max_attempts = (required_count - done_count) * DONATE_MAX_STALLS
        attempts = 0
        while done_count < required_count and attempts < max_attempts:
            touch(donate_center)
            attempts += 1
            sleep(DONATE_VERIFY_DELAY, "等待上缴结果刷新")

            new_progress = self._read_donate_progress()
            if new_progress is None:
                # 偶尔是页面还在过渡（飘字动画、刷新未完成），再等一拍复读一次，
                # 仍读不到才判定界面已不是预期的主页（弹窗遮挡、页面切换等）——
                # 那种情况下继续点可能点到别处，停止补救留待下次。
                sleep(DONATE_VERIFY_DELAY, "上缴后未读到进度，再复读一次")
                new_progress = self._read_donate_progress()
            if new_progress is None:
                self.logger.warning(
                    "⚠️ 主题奖励: 上缴后读不到进度，停止补救（当前 %d/%d）",
                    done_count,
                    required_count,
                )
                return False

            if new_progress[0] > done_count:
                done_count = new_progress[0]
                stalls = 0
                self.logger.info(
                    "✅ 主题奖励: 上缴进度 %d/%d",
                    done_count,
                    required_count,
                )
                continue

            stalls += 1
            self.logger.warning(
                "⚠️ 主题奖励: 上缴未生效（仍 %d/%d），补点第 %d 次",
                done_count,
                required_count,
                stalls,
            )
            if stalls >= DONATE_MAX_STALLS:
                self.logger.warning(
                    "⚠️ 主题奖励: 连续 %d 次补点均未生效，放弃本次上缴",
                    stalls,
                )
                break

        if done_count >= required_count:
            self.logger.info(
                "✅ 主题奖励: 上缴完成 %d/%d",
                done_count,
                required_count,
            )
            return True

        self.logger.warning(
            "⚠️ 主题奖励: 上缴未完成 %d/%d，共点击 %d 次",
            done_count,
            required_count,
            attempts,
        )
        return False

    def _claim_event_chest_reward(self) -> Any:
        """领取上缴满额后的「物资宝箱」奖励。

        按钮文字会带上待领数量（实测「领取(1)」），因此**不能**用
        ``exact=True`` 精确匹配「领取」——那会漏掉带计数的形态，表现为
        上缴满 5 次后宝箱一直没被领走（2026-09-21 实测因此漏领 10 张券）。

        改用子串匹配后必须排除「已领取」，否则会命中海盗物资那行的
        已领取状态，每天白点一次。

        另外上缴进度刚满额时按钮还在渲染，只查一次会稳定失败，
        因此等待后重试若干次。

        Returns:
            Any: 命中并点击的元素；若为「已领取」则直接返回该元素
            （表示无需再点）；始终未出现时返回 ``False``。
        """
        for attempt in range(1, DONATE_CLAIM_MAX_ATTEMPTS + 1):
            element = find_text(
                "领取",
                regions=[DONATE_CLAIM_REGION],
                exact=False,
                use_cache=False,
                timeout=DONATE_CLAIM_TIMEOUT,
                raise_exception=False,
            )
            if element:
                text = element.text or ""
                if DONATE_CLAIM_DONE_MARK in text:
                    self.logger.info(
                        "ℹ️ 主题奖励: 物资宝箱已领取（按钮文字=%s），无需再点",
                        text,
                    )
                    return element
                self.logger.info(
                    "✅ 主题奖励: 点击物资宝箱「%s」（第 %d 次尝试）",
                    text,
                    attempt,
                )
                touch(element["center"])
                sleep(CLICK_INTERVAL)
                # 领取成功会弹「恭喜获得」，它压住活动面板、后面的
                # 兑换页读取会读到 0 行，这里顺手关掉。
                self._dismiss_reward_popup()
                return element

            if attempt < DONATE_CLAIM_MAX_ATTEMPTS:
                self.logger.info(
                    "⏳ 主题奖励: 未读到物资宝箱「领取」按钮，等待 %.1f 秒后重试（%d/%d）",
                    DONATE_CLAIM_WAIT_SECONDS,
                    attempt,
                    DONATE_CLAIM_MAX_ATTEMPTS,
                )
                sleep(DONATE_CLAIM_WAIT_SECONDS, "等待物资宝箱按钮渲染")

        self.logger.warning("⚠️ 主题奖励: 未读到物资宝箱「领取」按钮，本次未领取")
        return False

    @staticmethod
    def _bbox_width(element: dict[str, Any]) -> float:
        """返回 OCR 检测框的宽度（无法计算时返回正无穷，排序时排到最后）。

        Args:
            element: OCR 结果字典，可能带 ``bbox`` 多边形。

        Returns:
            检测框的像素宽度；取不到坐标时返回 ``float("inf")``。
        """
        bbox = element.get("bbox") or []
        xs = [point[0] for point in bbox if point]
        if len(xs) < 2:
            return float("inf")
        return float(max(xs) - min(xs))

    def _find_clean_activity_entry(self) -> Optional[dict[str, Any]]:
        """查找「活动」入口，优先取未被邻近文字污染的检测框。

        OCR 偶尔会把「活动」图标与旁边一条聊天/战斗飘字框进同一个检测框
        （2026-10-27 实测读成 ``'暴击：（;)活动'``），此时框中心已经离开图标本身，
        点下去打不开面板。同框噪声只会让框变宽、把中心推走，因此这里优先选
        「文本恰好等于『活动』」的框，其次选**宽度最小**的框。

        Returns:
            命中的 OCR 结果字典；找不到或查询异常时返回 ``None``（诊断路径不得
            反过来把整轮流程炸掉）。
        """
        try:
            candidates = find_all_texts("活动", regions=[3], use_cache=False)
        except Exception as exc:
            self.logger.warning("⚠️ 主题奖励: 重新查找「活动」入口失败: %s", exc)
            return None

        matched = [item for item in candidates if "活动" in (item.get("text") or "")]
        if not matched:
            return None
        matched.sort(
            key=lambda item: (
                (item.get("text") or "").strip() != "活动",
                self._bbox_width(item),
            )
        )
        return matched[0]

    def _reopen_activity_panel(
        self,
        event_names: list[str],
        first_click: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        """重试打开活动面板并返回命中的活动卡片。

        用于「点过入口但读不到卡片」的场景：面板没打开与卡片不存在是两件事，
        前者重试一次往往就能恢复（见 :data:`ACTIVITY_PANEL_RETRY_ATTEMPTS`）。

        Args:
            event_names: 目标活动名列表。
            first_click: 第一次点击命中的元素，只用于日志对照，便于看出落点是否偏移。

        Returns:
            命中的活动卡片 OCR 结果；重试预算用尽仍未打开时返回 ``None``。
        """
        for attempt in range(1, ACTIVITY_PANEL_RETRY_ATTEMPTS + 1):
            entry = self._find_clean_activity_entry()
            if not entry:
                self.logger.warning(
                    "⚠️ 主题奖励: 第 %d 次重试未找到「活动」入口（首次落点 %s）",
                    attempt,
                    self._summarize_match_result(first_click),
                )
                return None

            self.logger.info(
                "👆 主题奖励: 第 %d 次重试点击活动入口 text=%r center=%s",
                attempt,
                entry.get("text"),
                entry.get("center"),
            )
            touch(entry["center"])
            sleep(ACTIVITY_PANEL_SETTLE_SECONDS)

            result = text_exists(
                event_names,
                regions=[2, 3, 5, 6, 8, 9],
                use_cache=False,
            )
            self.logger.info(
                "🔎 主题奖励: 第 %d 次重试后卡片搜索结果=%s",
                attempt,
                self._summarize_match_result(result),
            )
            if result:
                return result

        return None

    def _claim_event_rewards(self) -> bool:
        """领取各种主题奖励。

        Returns:
            bool: 是否至少成功进入到活动奖励流程。
        """
        event_names = [
            "海盗船",
            "法师塔",
            "野蛮角斗场",
            "火焰塔",
            "狗头人世界",
            "冰霜骑士团",
        ]
        self.logger.info("领取各种主题奖励[%s]", ",".join(event_names))
        back_to_main()
        activity_clicked = find_text_and_click_safe(
            "活动",
            regions=[3],
            timeout=10,
            use_cache=False,
        )
        self.logger.info("🔎 主题奖励: 活动入口点击结果=%s", activity_clicked)
        if not activity_clicked:
            self.logger.warning("⚠️ 主题奖励: 未找到“活动”入口，本次不记录完成")
            back_to_main()
            return False

        res = text_exists(
            event_names,
            regions=[2, 3, 5, 6, 8, 9],
            use_cache=False,
        )
        self.logger.info(
            "🔎 主题奖励: 活动卡片搜索结果=%s",
            self._summarize_match_result(res),
        )
        if not res:
            # 「没读到卡片」不等于「没有卡片」：面板可能压根没打开（见
            # ACTIVITY_PANEL_RETRY_ATTEMPTS 说明），先重试打开面板再判失败。
            res = self._reopen_activity_panel(event_names, first_click=activity_clicked)
        if not res:
            self.logger.warning("⚠️ 主题奖励: 未识别到目标活动卡片，本次不记录完成")
            back_to_main()
            return False

        touch(res["center"])
        self.logger.info("👆 主题奖励: 已点击活动卡片 center=%s", res["center"])
        sleep(CLICK_INTERVAL)

        # exact=True：「领取」不能命中同一区域的「已领取」，否则会白点一次
        top_claim_clicked = find_text_and_click_safe(
            "领取",
            regions=[6],
            timeout=3,
            use_cache=False,
            exact=True,
        )
        self.logger.info("🔎 主题奖励: 首个领取按钮点击结果=%s", top_claim_clicked)

        donate_button = find_text(
            "上缴",
            regions=[5],
            raise_exception=False,
            use_cache=False,
            timeout=3,
        )
        self.logger.info(
            "🔎 主题奖励: 上缴按钮搜索结果=%s",
            self._summarize_match_result(donate_button),
        )
        donate_success = False
        if donate_button:
            self.logger.info("👆 主题奖励: 开始上缴物资（按页面进度补点）")
            donate_success = self._donate_event_materials(donate_button["center"])
        else:
            self.logger.warning("⚠️ 未找到上缴按钮, fallback to position click")
            donate_success = self._donate_event_materials(DONATE_FALLBACK_CENTER)

        bottom_claim_clicked = self._claim_event_chest_reward()
        self.logger.info("🔎 主题奖励: 底部领取按钮点击结果=%s", bottom_claim_clicked)

        exchange_tab_states = self._open_exchange_tab()

        exchange_success = False
        try:
            exchange_success = self._redeem_fire_tower_ticket_items(exchange_tab_states)
            if exchange_success:
                send_notification("奖券兑换成功", "目标物品兑换完成, 请检查")
        except GameNotForegroundError:
            raise
        except Exception as exc:
            self.logger.error("❌ 主题奖励: 兑换碎片失败: %s", exc)
            send_notification("兑换碎片失败", "兑换失败, 请立即检查")

        back_to_main()
        self.logger.info(
            "🧾 主题奖励流程结果: activity_clicked=%s, card_found=%s, "
            "top_claim_clicked=%s, donate_ok=%s, bottom_claim_clicked=%s, "
            "exchange_rows=%d, exchange_success=%s",
            activity_clicked,
            bool(res),
            top_claim_clicked,
            donate_success,
            bottom_claim_clicked,
            len(exchange_tab_states),
            exchange_success,
        )
        return True

    def _collect_idle_rewards(self) -> bool:
        """领取每日挂机奖励（含快速挂机领取）。

        Returns:
            bool: 是否成功进入「战斗」界面并走完领取流程。
        """
        self.logger.info("📦 开始领取每日挂机奖励")
        back_to_main()

        try:
            res = switch_to("战斗")
            if not res:
                self.logger.warning("⚠️ 未找到「战斗」入口，挂机奖励未领取")
                back_to_main()
                return False

            # 点击奖励箱子
            touch((res["center"][0], res["center"][1] + DAILY_REWARD_BOX_OFFSET_Y))
            sleep(CLICK_INTERVAL)
            touch(DAILY_REWARD_CONFIRM)
            sleep(CLICK_INTERVAL)
            find_text_and_click_safe("确定", regions=[5])
            self.logger.info("✅ 每日挂机奖励领取成功")
            # 2. 执行快速挂机领取（如果启用）
            self._collect_quick_afk()

            back_to_main()
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 未找到战斗按钮或点击失败: {e}")
            back_to_main()
            return False

    def _close_ads(self):
        """
        关闭广告
        """
        self.logger.info("点击广告")
        sleep(40)
        touch((654, 114))  # 右上角的关闭按钮

    def _collect_quick_afk(self):
        """
        执行快速挂机领取
        """
        self.logger.info("⚡ 开始快速挂机领取")
        if find_text_and_click_safe("快速挂机", regions=[4, 5, 6, 7, 8, 9]):
            # 多次点击领取按钮，确保领取所有奖励
            if self.config_loader and self.config_loader.is_quick_afk_enabled():
                for i in range(10):
                    touch(QUICK_AFK_COLLECT_BUTTON)
                    sleep(1)
            else:  # 点击广告
                self.logger.info("广告无法点击跳过")
                # for i in range(3):
                #     touch(QUICK_AFK_COLLECT_BUTTON)
                #     self._close_ads()
                #     sleep(3)

            self.logger.info("✅ 快速挂机领取完成")
        else:
            self.logger.warning("⚠️ 未找到快速挂机按钮")

    def _buy_ads_items(self) -> bool:
        """购买广告物品（领取广告奖励）。

        注意：该流程每件商品需等待约 150 秒才能点下一件，一轮约 37 分钟，
        且强依赖广告可正常播放。

        Returns:
            bool: 是否成功进入「商店」并走完购买流程。
        """
        self.logger.info("🛒 购买广告物品")
        back_to_main()
        if not (
            find_text_and_click_safe("主城", regions=[9])
            and find_text_and_click_safe("商店", regions=[4])
        ):
            self.logger.warning("⚠️ 未能进入「商店」，广告奖励未领取")
            back_to_main()
            return False

        first_item_pos = (111, 395)

        for i in range(3):
            for j in range(5):
                touch((first_item_pos[0] + i * 122, first_item_pos[1]))
                sleep(1)
                if text_exists(["已售罄", "已售馨"], use_cache=False, regions=[5]):
                    self.logger.warning("⚠️ 商品已售罄, 跳过")
                    click_back()
                    break
                touch((362, 783))  # 播放广告按钮
                self._close_ads()
                sleep(3)
                click_back()
                sleep(150)  # 2分半才能再点下一个

        back_to_main()
        self.logger.info("✅ 购买广告商品成功")
        return True

    def _handle_retinue_deployment(self) -> bool:
        """处理随从派遣（含招募与符文抽取）。

        Returns:
            bool: 是否成功进入「随从」界面。找不到入口说明界面或条件异常，
            本次不记录完成。
        """
        self.logger.info("👥 开始处理随从派遣")
        back_to_main()

        if not find_text_and_click_safe("随从", regions=[7]):
            self.logger.warning("⚠️ 未找到「随从」入口，本次不记录完成")
            back_to_main()
            return False

        # 领取派遣奖励
        find_text_and_click_safe("派遣", regions=[8])
        touch(ONE_KEY_REWARD)
        back_to_main()

        # 重新派遣
        find_text_and_click_safe("派遣", regions=[8])
        touch(ONE_KEY_DEPLOY)
        sleep(1)
        touch(DEPLOY_CONFIRM_BUTTON)
        back_to_main()

        self.logger.info("✅ 随从派遣处理完成")

        back_to_main()

        # 招募
        find_text_and_click_safe("酒馆", regions=[7])
        res = find_text(
            "招募10次",
            regions=[8, 9],
            occurrence=9999,
            raise_exception=False,
            use_cache=False,
        )
        if res:
            for _ in range(4):
                touch(res["center"])
                sleep(1)
        back_to_main()

        # 符文
        find_text_and_click_safe("符文", regions=[9])
        # 这里可能会没有这个按钮, 不应该抛出exception
        find_text_and_click_safe("抽取十次", regions=[8, 9], use_cache=False)
        back_to_main()
        return True

    def _collect_free_dungeons(self) -> bool:
        """领取每日免费地下城（试炼塔）。

        Returns:
            bool: 是否成功找到并进入「试炼塔」。
        """
        self.logger.info("🏰 开始领取每日免费地下城")
        back_to_main()
        open_map()

        if not find_text_and_click_safe("试炼塔", regions=[9]):
            self.logger.warning("⚠️ 未找到「试炼塔」入口，本次不记录完成")
            back_to_main()
            return False

        self.logger.info("✅ 进入试炼塔")

        # 领取消量奖励
        self._sweep_tower_floor("刻印", regions=[7, 8])
        self._sweep_tower_floor("宝石", regions=[8, 8])
        self._sweep_tower_floor("雕文", regions=[9, 8])

        self.logger.info("✅ 每日免费地下城领取完成")
        back_to_main()
        return True

    def _sweep_tower_floor(self, floor_name: str, regions):
        """
        扫荡试炼塔的特定楼层

        Args:
            floor_name: 楼层名称（刻印、宝石、雕文）
            regions: 搜索区域列表 [楼层区域, 按钮区域]
        """
        if find_text_and_click_safe(floor_name, regions=[regions[0]], use_cache=False):
            try:
                find_text_and_click("扫荡一次", regions=[regions[1]])
                find_text_and_click("确定", regions=[5])
                self.logger.info(f"✅ 完成{floor_name}扫荡")
            except Exception as e:
                self.logger.warning(f"⚠️ 扫荡{floor_name}失败: {e}")
        else:
            self.logger.warning(f"⚠️ 未找到{floor_name}楼层")

    def _kill_world_boss(self) -> bool:
        """参与并完成一次世界BOSS（协作模式）。

        Returns:
            bool: 是否成功走完“进入东部大陆 → 开战 → 退出”全流程。
        """
        self.logger.info("💀 开始杀死世界boss")
        back_to_main()
        open_map()
        try:
            if not (
                find_text_and_click_safe("切换区域", regions=[8])
                and find_text_and_click_safe("东部大陆", regions=[5])
            ):
                self.logger.warning("⚠️ 世界BOSS：未能进入「东部大陆」")
                back_to_main()
                return False

            touch((126, 922))
            sleep(1.5)
            find_text_and_click_safe("协助模式", regions=[8])
            find_text_and_click_safe("创建队伍", regions=[4, 5])
            find_text_and_click_safe("开始", regions=[5])

            # 「离开」按钮出现代表战斗已结束，是这条链路上的强完成信号
            if not find_text_and_click_safe("离开", regions=[5], timeout=20):
                self.logger.warning("⚠️ 世界BOSS：未出现「离开」按钮，判定未完成")
                back_to_main()
                return False

            self.logger.info("✅ 杀死世界boss成功")
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 未找到世界boss: {e}")
            back_to_main()
            return False

    def _buy_market_items(self) -> bool:
        """购买市场商品（商店每日）。

        Returns:
            bool: 是否成功进入「商店」界面并完成购买。
        """
        self.logger.info("🛒 开始购买市场商品")
        back_to_main()
        try:
            if not (
                find_text_and_click_safe("主城", regions=[9])
                and find_text_and_click_safe("商店", regions=[4])
            ):
                self.logger.warning("⚠️ 未能进入「商店」，本次不记录完成")
                back_to_main()
                return False

            touch((570, 258))
            sleep(1)
            find_text_and_click_safe("购买", regions=[8])
            back_to_main()
            self.logger.info("✅ 购买市场商品成功")
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 未找到商店: {e}")
            back_to_main()
            return False

    def _enter_vault(self) -> bool:
        """进入「主城 → 宝库」，失败时有界重试。

        为什么要重试（2026-12-07 真机证据链）：

        1. 日志：挂机结束时（06:55:19）之后的第一次 OCR 读取耗时 **23.17 秒**
           （当天其余两次慢读只有 2.4/2.8 秒，三个月里没有第三个 20 秒以上的读数）；
        2. 缓存：那次读取的结果只识别出 **1 条**文本「宝库」，而同一区域正常应该有
           底部导航若干条（全屏读里「主城」稳定落在 (655,1212)，就在该区域内）；
        3. 时间线：AutoStopProxy 的空闲回收阈值正是 30 分钟，与 ``CHEST_AFK_SECONDS``
           撞在同一秒 —— 容器刚被停掉，请求撞上冷启动，热起来之前的那一帧不可信。

        重读必须 ``use_cache=False``：那份残缺结果已经写进 OCR 缓存，dhash 相同会被
        直接命中 —— 实测 06:55:43 的第二次尝试就是这样 1.4 秒返回同样结果、二次失败。

        Returns:
            bool: 是否成功进入宝库。
        """
        for attempt in range(1, CHEST_VAULT_ENTER_ATTEMPTS + 1):
            back_to_main()
            clicked_main = find_text_and_click_safe("主城", regions=[9], use_cache=False)
            if not clicked_main:
                # 2027-01-02 真机：挂机前关宝库时 back_to_main 停在「主城」建筑菜单层
                # （「礼包」图标在菜单层仍可见，is_main_world() 误以为已在主界面），
                # 于是菜单层一直开着。此时底部「主城」页签是高亮态（白字金底），
                # OCR 完全读不到（错误截图离线复跑 34 条文本里没有「主城」，
                # 但「宝库」以 0.999 置信度读出）。菜单里的「宝库」本就可直接点击，
                # 所以「主城」读不到时退一步直接找「宝库」，不要因高亮页签读不到就放弃。
                self.logger.info("ℹ️ 未读到「主城」页签，尝试直接点击主城菜单里的「宝库」")
            if find_text_and_click_safe("宝库", regions=[9], use_cache=False):
                return True
            if attempt < CHEST_VAULT_ENTER_ATTEMPTS:
                self.logger.warning(
                    "⚠️ 第 %d/%d 次未能进入宝库，重读（OCR 冷启动可能返回残缺结果）",
                    attempt,
                    CHEST_VAULT_ENTER_ATTEMPTS,
                )
        return False

    def _read_chest_stock(self, chest_name: str) -> Optional[int]:
        """进宝库读取指定宝箱的当前存量。

        判据以**宝箱名为锚点**去找同一格下方的存量行：面板里 9 个宝箱
        都有形如「504/5」的存量行，只按"第一个 x/y"会读到别的格子
        （2026-10-12 实测把军团宝箱的 422 当成亡灵宝箱的存量）。

        **必须 ``use_cache=False``**：OCR 缓存对整屏做 dhash 比对，汉明距离
        ≤10（64 位里的 10 位，约 16%）就判为同一张图并直接返回**旧截图**的
        识别结果（``vibe_ocr.ocr_helper._find_similar_in_cache``）。挂机前后
        两次读的是同一个宝库面板，画面只有那几位数字变了，距离必然远小于 10
        ⇒ 第二次读会被旧结果顶掉，表现为「挂机 1800 秒存量纹丝不动」。
        2026-10-19 实测：缓存条目 06:27:07 创建、06:57:15 被再次命中
        （hit_count 1→2、没有新增条目），日志因此记成「270 → 270」。
        存量是本流程的**判断依据 + 前后对比量**，不能来自缓存。

        Args:
            chest_name: 宝箱名称。

        Returns:
            Optional[int]: 读到的存量；进不去宝库或读不到该行时返回 None
            （None 表示"读不到"，不是"存量为 0"，调用方必须区别对待）。
        """
        back_to_main()
        if not self._enter_vault():
            self.logger.warning("⚠️ 未能进入宝库，读不到%s存量", chest_name)
            return None
        sleep(CHEST_VAULT_SETTLE_SECONDS, "等待宝库面板渲染")

        items = find_all_texts(use_cache=False)
        name_pos = next(
            (it["center"] for it in items if it.get("text") == chest_name),
            None,
        )
        if name_pos is None:
            self.logger.warning("⚠️ 宝库里未读到「%s」，读不到存量", chest_name)
            return None

        for it in items:
            match = CHEST_STOCK_PATTERN.match((it.get("text") or "").strip())
            if not match:
                continue
            dx = it["center"][0] - name_pos[0]
            dy = it["center"][1] - name_pos[1]
            if abs(dy) > CHEST_STOCK_MAX_DY or abs(dx) > CHEST_STOCK_MAX_DX:
                continue
            stock = int(match.group(1))
            self.logger.info(
                "📦 %s 当前存量 %d（每日可开 %s 次），位置 %s",
                chest_name,
                stock,
                match.group(2),
                it["center"],
            )
            return stock

        self.logger.warning("⚠️ 读到「%s」但未读到其下方存量行", chest_name)
        return None

    def _afk_for_chest_stock(self, seconds: int = CHEST_AFK_SECONDS) -> None:
        """在野外挂机一段时间，让宝箱存量自然累积。

        存量只在挂机时增长；任务跑完立刻下线的话存量长期不涨，
        每天就开不满（面板底部「今日开启数量 30/30」是每日上限）。

        等待**必须**切成 ``CHEST_AFK_POLL_SECONDS`` 的小片并按
        ``CHEST_AFK_HEARTBEAT_SECONDS`` 打心跳：编排器把「会话日志 180 秒
        无更新」当作僵死的唯一信号（``cron_run_all_dungeons`` 的
        ``LOG_IDLE_TIMEOUT_SECONDS``），半小时静默必然被误杀并重启模拟器。
        整段 ``sleep(seconds)`` 不可用 —— 心跳写在阻塞调用之后等价于没有。

        同时每片探测一次前台：游戏被顶到后台就抛
        :class:`GameNotForegroundError` 提前结束（继承 ``TimeoutError``，
        复用 main_wrapper 的重启路径），而不是空等半小时。

        Args:
            seconds: 挂机总秒数。

        Raises:
            GameNotForegroundError: 挂机期间游戏被明确探测到不在前台。
        """
        self.logger.info("🌙 回到野外挂机 %d 秒，让宝箱存量累积", seconds)
        back_to_main()
        start_time = time.time()
        deadline = start_time + seconds
        last_heartbeat = start_time
        while True:
            now = time.time()
            if now >= deadline:
                break
            # 前台感知：None（探测抖动/无设备）不计数，明确不在前台立刻中止
            if is_game_foreground() is False:
                raise GameNotForegroundError(
                    f"挂机期间游戏被顶到后台（已挂 {now - start_time:.0f} 秒）"
                )
            remaining = deadline - now
            sleep(min(CHEST_AFK_POLL_SECONDS, remaining), "挂机分片等待")
            now = time.time()
            if now >= deadline:
                break
            if now - last_heartbeat >= CHEST_AFK_HEARTBEAT_SECONDS:
                last_heartbeat = now
                self.logger.info(
                    "⏳ 挂机中...（已挂 %.0f 秒，剩余 %.0f 秒）",
                    now - start_time,
                    deadline - now,
                )

        self.logger.info("🌙 挂机结束，共 %.0f 秒", time.time() - start_time)

    def _ensure_chest_stock(self, chest_name: str) -> None:
        """领宝箱前保证存量充足：不足目标值就先挂机补充。

        顺序是**先补后领**：先领会把存量花掉，补到目标线的意义就丢了。

        读不到存量时按"存量未知"处理，只告警不挂机 —— 盲目挂半小时的
        代价（时间）远大于跳过一次的代价。

        Args:
            chest_name: 宝箱名称。
        """
        stock = self._read_chest_stock(chest_name)
        if stock is None:
            self.logger.warning(
                "⚠️ 读不到 %s 存量，本次跳过挂机补充（宁可少领也不盲挂）", chest_name
            )
            return
        if stock >= CHEST_STOCK_TARGET:
            self.logger.info(
                "✅ %s 存量 %d ≥ %d，无需挂机补充", chest_name, stock, CHEST_STOCK_TARGET
            )
            return

        self.logger.info(
            "⚠️ %s 存量仅 %d，低于 %d，先挂机 %d 秒再领",
            chest_name,
            stock,
            CHEST_STOCK_TARGET,
            CHEST_AFK_SECONDS,
        )
        self._afk_for_chest_stock(CHEST_AFK_SECONDS)

        new_stock = self._read_chest_stock(chest_name)
        if new_stock is None:
            self.logger.warning("⚠️ 挂机后仍读不到 %s 存量", chest_name)
        else:
            self.logger.info(
                "🌙 挂机后 %s 存量 %d → %d（目标 %d）",
                chest_name,
                stock,
                new_stock,
                CHEST_STOCK_TARGET,
            )
            if new_stock <= stock:
                # 挂了半小时一点没涨：要么游戏侧本就按其它规则累积（挂机收益
                # 只有这么多），要么读数又被缓存顶掉。打一条显式告警，别让
                # 这 30 分钟白烧还看不出原因。
                self.logger.warning(
                    "⚠️ 挂机 %d 秒后 %s 存量未增长（%d → %d），本次按现有存量开箱",
                    CHEST_AFK_SECONDS,
                    chest_name,
                    stock,
                    new_stock,
                )

    def _open_chests(self, chest_name: str) -> bool:
        """开启指定宝箱。

        领之前先看存量：不足 ``CHEST_STOCK_TARGET`` 时先在野外挂机补充，
        否则任务跑完立刻下线、存量不涨，连着几天就把存量领空，
        每天开不满 30 个。

        Args:
            chest_name: 宝箱名称。

        Returns:
            bool: 是否成功进入「宝库」并找到目标宝箱。
        """
        self.logger.info(f"🎁 开始开启{chest_name}")
        try:
            self._ensure_chest_stock(chest_name)
        except GameNotForegroundError:
            raise

        back_to_main()
        try:
            if not (
                self._enter_vault()
                and find_text_and_click_safe(chest_name, regions=[4, 5, 6, 7, 8], use_cache=False)
            ):
                self.logger.warning(f"⚠️ 未能进入宝库或未找到「{chest_name}」，本次不记录完成")
                back_to_main()
                return False

            res = find_text("开启10次", regions=[8, 9], use_cache=False, timeout=5)
            if res:
                for _ in range(6):
                    touch(res["center"])
                    sleep(0.2)
                    click_back()
                sleep(0.2)
                touch((359, 879))  # 不满 10 个点击一次最后的打开
            back_to_main()

            find_text_and_click_safe("宝库", regions=[9])
            find_text_and_click_safe(chest_name, regions=[4, 5, 6, 7, 8])
            touch((359, 879))  # 不满 10 个点击一次最后的打开
            back_to_main()

            self.logger.info("✅ 打开宝箱成功")
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 未找到宝箱: {e}")
            back_to_main()
            return False

    def _locate_mail_claim_button(self) -> tuple[int, int]:
        """定位邮箱面板的「一键领取」按钮，带等待重试与固定坐标兜底。

        查找一律传 ``use_cache=False``：邮箱面板是点开「邮箱」之后新出现的界面，
        而 OCR 感知哈希缓存会把历史某一帧的结果（连同其中的单次识别误差）当作
        当前界面返回，导致屏幕上明明有「一键领取」却查不到。

        Returns:
            tuple[int, int]: 用于点击的按钮中心坐标。查找失败时返回固定坐标
            ``MAIL_CLAIM_ALL_BUTTON``。
        """
        res = find_text("一键领取", regions=[8, 9], use_cache=False, timeout=5)
        if res:
            center = res["center"]
            self.logger.info(f"🔎 找到「一键领取」按钮: {center}")
            return center

        # 邮箱面板有入场渲染延迟，首次没找到时再等一轮
        self.logger.warning(f"⚠️ 首次未找到「一键领取」，等待 {MAIL_PANEL_WAIT_SECONDS} 秒后重试")
        sleep(MAIL_PANEL_WAIT_SECONDS, "等待邮箱面板渲染完成")

        res = find_text("一键领取", regions=[8, 9], use_cache=False, timeout=5)
        if res:
            center = res["center"]
            self.logger.info(f"🔎 重试后找到「一键领取」按钮: {center}")
            return center

        # 按钮位置固定，OCR 不可靠时退化为固定坐标点击
        self.logger.warning(
            f"⚠️ 重试后仍未找到「一键领取」，改用固定坐标 " f"{MAIL_CLAIM_ALL_BUTTON} 点击"
        )
        return MAIL_CLAIM_ALL_BUTTON

    def _receive_mails(self) -> bool:
        """领取邮件。

        流程：回主界面 → 进入主城 → 打开邮箱 → 点击「一键领取」。

        按钮定位采用三级兜底：正常查找 → 等待重试 → 固定坐标点击，
        详见 :meth:`_locate_mail_claim_button`。

        Returns:
            bool: 是否成功执行了领取点击。
        """
        self.logger.info("✉️ 信件 开始领取邮件")
        back_to_main()
        try:
            find_text_and_click("主城", regions=[9], use_cache=False)
            find_text_and_click("邮箱", regions=[5], use_cache=False)

            claim_center = self._locate_mail_claim_button()
            for _ in range(3):
                touch(claim_center)
                sleep(1, "点击邮箱一键领取")

            back_to_main()
            self.logger.info("✅ 领取邮件成功")
            return True
        except GameNotForegroundError:
            raise
        except Exception as e:
            self.logger.warning(f"⚠️ 领取邮件异常: {e}")
            back_to_main()
            return False

    # 向后兼容的函数名
    def daily_collect(self):
        """
        向后兼容的函数名
        """
        self.collect_daily_rewards()


def execute_daily_collect() -> bool:
    """执行整套每日收集并按结果决定是否记为完成。

    Returns:
        bool: 本次是否完整完成每日收集。
    """
    from database import DungeonProgressDB

    _container = get_container()
    if _container.config_loader is None:
        raise RuntimeError("配置加载器未初始化，无法执行每日收集")

    config_name = _container.config_loader.get_config_name() or "default"
    logger = logging.getLogger(__name__)

    with DungeonProgressDB(config_name=config_name) as db:
        if db.is_daily_collect_completed():
            logger.info("⏭️ 今日每日收集已完成，跳过重复执行")
            return False

        manager = DailyCollectManager(_container.config_loader, db)
        all_steps_completed = manager.collect_daily_rewards()
        if not all_steps_completed:
            logger.warning("⚠️ 今日每日收集存在未完成步骤，本次不记录总完成")
            return False

        db.mark_daily_collect_completed()
        logger.info("💾 已记录今日每日收集完成")
        return True
