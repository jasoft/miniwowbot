# -*- encoding=utf8 -*-
"""每周挑战「秘境」自动闯关脚本。

背景
----
主界面左上角「领取任务>>」打开「任务清单」，里面按区域分组列出悬赏 / 地下城等
条目，每周重置的秘境挑战是 ``【秘境】<副本名>-史诗N``（金橙色边框，其余条目是紫/蓝框）。
**列表是可滚动的长列表，秘境不一定在首屏**（2026-12-03 复核：首屏 5 条全是悬赏与地下城，
第 5 条还被面板下沿截断），所以 ``find_quest_in_list`` 会逐屏下滑再判「没找到」。
接取后左侧任务追踪栏出现该条目，之后每次开打都走同一条链路：

    点追踪条目 → 任务详情弹窗「前往」→ 副本详情页「前往」→ 进入战斗（挂机自动打）

**每周是连续 14 层的史诗链**，下一层不由任务清单给出，而是交付弹窗「同框换页」：
点「完成」后弹窗不关，原地换成下一层详情（标题 ``【秘境】xx-史诗N``），按钮变
「接受任务」。2026-12-18 实机取证：当日清单 15 条全是悬赏 / 地下城 / 支线，
**一条秘境都没有** —— 所以「回清单找下一层」必然失败。这正是过去每周只推进 1 层、
看起来"永远停在第 11 关"的根因（每层都真的打完了，只是打完就收工）。

**打不过的判据**（大王定义）：战斗结束回到野外后，任务追踪条目右侧的感叹号
**仍然是灰的**。金黄 = 可交付 = 这一层过了；灰 = 没打完 = 打不过，本轮结束。
识别复用 ``quest_claimer.py`` 的颜色掩膜（R>200 & G>170 & B<110、
面积 1600~4200 px —— 该按钮是**动画元素**，上限刻意留了余量），不看 OCR 文本。
单次灰不立刻收工：会再打一遍确认（一场自动战斗的代价，远低于漏掉一整层）。

主循环::

    接取「秘境」→ 前往 → 等回到野外
        ├─ 感叹号变金黄 → 交付「完成」→ 弹窗里「接受任务」接下一层 → 继续
        └─ 感叹号仍是灰 → 重打一次 → 仍灰 → 打不过 → 结束

层数一律从界面文本解析（追踪栏 / 弹窗标题），打到第 14 层交付后即收工。

硬超时默认 3600 秒（``--max-seconds``），到点无条件收工。

模拟器不在线时自动拉起：先用现成的 ``scripts/bluestack-tool.py status`` 判主进程
死活 —— 没起就**立即拉起**（那种情况下 ``adb connect`` 必然徒劳，不空转）；在跑但
设备没就绪才重试 ``adb connect``。拉起走 ``emulators.json`` 的 ``emulator_start_cmd``
（``pwsh -File c:\\tools\\scripts\\start_bluestacks.ps1 -Id 1``，幂等，已在跑就跳过），
仍不上线再退化为 ``emulator_control.restart_emulator`` 完整重启。
**结束时只关本次自己拉起的实例**（跑之前就在线的不动），``--keep-emulator`` 可保留。

用法::

    python weekly_soul_land.py                     # 完整跑一轮
    python weekly_soul_land.py --max-seconds 600   # 只跑 10 分钟
    python weekly_soul_land.py --dry-run           # 只探测界面，不进战斗
    python weekly_soul_land.py --skip-start        # 游戏已在主世界时不重启
    python weekly_soul_land.py --keep-game         # 结束后不关游戏
    python weekly_soul_land.py --keep-emulator     # 结束后不关模拟器
    python weekly_soul_land.py --no-start-emulator # 模拟器离线时不要自动拉起
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import requests
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from auto_dungeon_notification import send_notification  # noqa: E402
from logger_config import (  # noqa: E402
    attach_file_handler_to_loggers,
    setup_logger,
    update_log_context,
)
from project_paths import resolve_project_path  # noqa: E402

LOGGER_NAME = "weekly_soul_land"

DEVICE_DEFAULT = "192.168.1.150:5555"
PACKAGE = "com.ms.ysjyzr"
OCR_URL = os.getenv("OCR_SERVER_URL", "http://192.168.1.150:8311/ocr")
# 秘境任务识别：
# 副本名每周会换（实测：聚魂之地 → 凋零废墟），所以不能用副本名当关键词 ——
# 任务清单里的秘境条目统一以「【秘境】」开头，追踪栏 / 副本标题统一含「史诗」。
QUEST_LIST_KEYWORD = "【秘境】"  # 任务清单里识别秘境条目
QUEST_KEYWORD = "史诗"  # 追踪栏 / 副本标题里的秘境任务标记

# —— 模拟器自动拉起（复用 emulators.json 的会话命令 + 现成的 bluestack-tool）——
EMULATORS_CONFIG = PROJECT_ROOT / "emulators.json"
EMULATOR_BOOT_TIMEOUT = 180  # 启动命令执行后等设备上线的秒数

# 判断「模拟器主进程是否存活」不自己撸进程列表，直接用项目现成的实例控制工具：
# 它用「命令行 --instance / 窗口标题 / 端口反查」三重识别，比 tasklist 匹配进程名准，
# 还能顺带给出 player_running / adb_connected / status 等字段。
BLUESTACK_TOOL = PROJECT_ROOT / "scripts" / "bluestack-tool.py"
EMULATOR_PROBE_TIMEOUT = 60  # 调 bluestack-tool status 探测实例状态的超时（秒）

# —— 坐标（基准 720x1280 / 320dpi）——
ENTRY_QUEST_LIST = (50, 99)  # 主界面「领取任务>>」（仅在左侧追踪栏为空时可用）
TRACK_CLICK_X = 150  # 任务追踪条目的点击 x（y 由 OCR 定位）
DIALOG_ACTION = (359, 865)  # 任务详情弹窗底部按钮（「接受任务」/「前往」）
DUNGEON_GO = (359, 921)  # 副本详情页「前往」
NAV_BATTLE = (362, 1245)  # 底部导航「战斗」（也用来关面板）
CHAR_ENTER = (359, 571)  # 角色选择页「进入游戏」

# —— 角色选择页 ——
# ⚠️ 2026-12-18 踩坑：职业**文字标签**在图标下方，点文字中心只是点到标签，
# 不会切换角色 —— 脚本"选了战士"却进了上一次选中的萨满祭司，追踪栏自然没有
# 秘境任务，整轮在「任务清单里没有秘境」处失败。点击点必须上移到图标中心
# （实测文字中心 (107,786) → 图标中心 (107,726)，偏移 60px）。
CHAR_ICON_OFFSET_Y = 60
# 选中态校验：选中的职业图标外圈有一圈金色高亮。实测同一张图里
# 选中的环带暖色像素 905~958、平均亮度 111~115；未选中的只有 0~5、
# 平均亮度 72~74 —— 两个量级差得很开，阈值取中间即可。
CHAR_RING_RADIUS = 52  # 环带检测半径（像素）
CHAR_RING_INNER_RATIO, CHAR_RING_OUTER_RATIO = 0.78, 0.99
CHAR_RING_MIN_WARM = 500  # 环带内「暖色」像素下限
CHAR_RING_MIN_LUMA = 90  # 环带平均亮度下限
CHAR_SELECT_ATTEMPTS = 3  # 选中校验失败时的重试次数
CHAR_FIND_ATTEMPTS = 4  # 角色格未渲染时的重拍次数（每次间隔 2 秒）

# —— 交付弹窗里的「下一层」链路 ——
# ⚠️ 2026-12-18 真机实测：交付某一层后，弹窗**不关闭**，而是原地换成下一层的详情
# （标题「【秘境】起源之地-史诗12」），底部按钮从「完成」变成「接受任务」。
# 旧实现交付后固定回「任务清单」找下一层，而清单里根本没有秘境条目 ——
# 于是每周只打 1 层就报「没有下一层『秘境』任务了」。实测清单里 15 条任务
# （悬赏/地下城/支线）一条秘境都没有，秘境只能靠这个弹窗推进。
NEXT_LEVEL_ACCEPT_MAX = 2  # 弹窗里最多连点几次「接受任务」（正常 1 次，留 1 次容错）
NEXT_LEVEL_TITLE_BOX = (40, 400, 680, 520)  # 弹窗标题行（「【秘境】xx-史诗N」）
LEVEL_MAX = 14  # 每周史诗共 14 层，超过即认为界面已切换到其它任务，停止本轮
LEVEL_RETRY_MAX = 1  # 同一层打不过时的重试次数（偶发卡帧 / 秒退会误判灰感叹号）

# —— 识别区域 ——
# 左侧任务追踪栏。高度按「最多 4 条」给足：每条 57px，第 4 条会落到 y≈353，
# 旧框只到 260 —— 追踪栏挂满时秘境若排在最后一条就会被漏判成「没有秘境」，
# 然后去清单里白找 3 轮。上界与下面 TRACK_ITEM_BOX 对齐。
TRACK_BOX = (0, 60, 300, 390)
TRACK_MARKERS = ("通关", "史诗")  # 任务条目被 OCR 拆行时的定位词（只用副本无关的稳定词）
# 「领取任务>>」的搜索框。入口挂在追踪条目**下方**，会随条目数整体下移 ——
# 2026-12-07 真机实测：0 条 y≈108、1 条 y≈188、3 条 y≈342；**4 条时整条不渲染**
# （全屏 OCR 37 条文本里没有它）。旧搜索框上界 320 恰好卡在 3 条时的入口之下，
# 于是「3 条也找不到、4 条更没有」，任务清单永远打不开。
ENTRY_BOX = (0, 60, 290, 430)
ENTRY_TEXT = "领取任务"
# 清栏时要知道「追踪栏里都有哪几条」：4 条时最后一条已落到 y≈353。
# 区域与 TRACK_BOX 对齐；两者都按「最多 4 条」给高度，避免第 4 条漏判。
TRACK_ITEM_BOX = (0, 60, 300, 390)
TRACK_ITEM_MARKERS = ("通关", "击败", "史诗", "悬赏")
# 追踪条目的详情弹窗：标题在 y≈430、按钮在 y≈865（2026-12-07 实拍坐标）
DIALOG_BOX = (40, 400, 680, 900)
TRACK_CLAIM_TEXT = "完成"  # 已完成待领取的条目，详情底部按钮恰好是「完成」
# 领奖前必须排除的「要花钱」弹窗文案：宁可不清栏，也不能误点付费完成
TRACK_SPEND_KEYWORDS = ("钻石", "立即完成", "花费", "购买")
TRACK_CLAIM_MAX = 3  # 一轮最多领掉几条（够腾出入口即可，别把追踪栏清空改变游戏状态）
LIST_BOX = (150, 300, 540, 950)  # 任务清单条目区（排除标题栏）
# 任务清单是**按区域分组、可滚动**的长列表：面板一次只显示 5 条，第 5 条常被下沿截断，
# 底部还有「切换区域」按钮（2026-12-03 复核 2026-10-05 截图「任务清单(亡灵之地)」）。
# 秘境条目经常排在首屏之外，所以必须逐屏下滑后再判「没找到」。
LIST_SCROLL_PAGES = 3  # 首屏之外最多再翻几屏
LIST_SCROLL_FROM = (360, 850)  # 翻页手势起点（落在条目区内、避开底部「切换区域」）
LIST_SCROLL_TO = (360, 380)  # 翻页手势终点
LIST_SCROLL_DURATION_MS = 400  # 手势时长：太短会变成 fling、直接甩过好几条
LIST_SCROLL_SETTLE_SECONDS = 1.2  # 翻页后等列表停稳再截图
GIFT_BOX = (600, 290, 720, 380)  # 主世界专属：「礼包」按钮
TOP_BOX = (0, 0, 720, 84)  # 顶部标题区（副本名 / 波次计数）

# —— 金黄感叹号的判据（与 quest_claimer.py 保持一致）——
# ⚠️ 该按钮是**动画元素**：实测同一位置 26 帧真实截图，金黄连通域面积在
# 2226~2846 px 之间跳动（极差 620px，约 ±12%），而同一批截图里的普通静态
# UI 元素（技能图标等）面积极差为 0。因此上限留出余量吸收光晕峰值，
# 避免动画峰值帧越界漏判。下限维持 1600：实测真感叹号最小 2226，余量充足。
YELLOW_R, YELLOW_G, YELLOW_B = 200, 170, 110
BADGE_MIN_AREA, BADGE_MAX_AREA = 1600, 4200

# 感叹号是动画 → 单帧截图可能恰好落在「暗相位」而漏判（实测面积极差 620px）。
# 故取多帧判定，任一帧命中即算命中。间隔取 1.2s（非整数）以尽量错开动画相位。
CLAIM_BADGE_ATTEMPTS = 3
CLAIM_BADGE_INTERVAL = 1.2

# 关面板 / 结算弹窗的候选按钮文字
DISMISS_KEYS = ("确定", "继续", "挑战完成", "领取奖励", "确定领取")

logger = setup_logger(name=LOGGER_NAME, level="INFO")


def resolve_adb_path() -> str:
    """解析 adb 可执行文件路径。

    与 ``emulator_manager._resolve_adb_path`` 保持一致的策略：优先系统 PATH，
    找不到就回落到字面量 ``adb``（计划任务环境的 PATH 与交互式 shell 不同，
    写死绝对路径反而更脆）。

    Returns:
        str: adb 可执行文件路径。
    """
    name = "adb.exe" if os.name == "nt" else "adb"
    return shutil.which(name) or "adb"


ADB_BIN = resolve_adb_path()


def load_emulator_session_cmds(device: str) -> Dict[str, Optional[str]]:
    """从 ``emulators.json`` 读取指定设备所属会话的启停命令。

    Args:
        device: 模拟器地址，如 ``192.168.1.150:5555``。

    Returns:
        Dict[str, Optional[str]]: ``{"start_cmd": ..., "shutdown_cmd": ...}``，
        缺项或读取失败时对应值为 ``None``。
    """
    empty: Dict[str, Optional[str]] = {"start_cmd": None, "shutdown_cmd": None}
    try:
        with open(EMULATORS_CONFIG, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        logger.warning(f"⚠️ 未找到 {EMULATORS_CONFIG.name}，无法自动启动模拟器")
        return empty
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(f"⚠️ 读取 {EMULATORS_CONFIG.name} 失败: {type(exc).__name__}: {exc}")
        return empty

    sessions = data.get("sessions") if isinstance(data, dict) else data
    if not isinstance(sessions, list):
        logger.warning(f"⚠️ {EMULATORS_CONFIG.name} 里没有 sessions 列表")
        return empty

    for sess in sessions:
        if not isinstance(sess, dict) or sess.get("emulator") != device:
            continue
        return {
            "start_cmd": str(sess.get("emulator_start_cmd", "")).strip() or None,
            "shutdown_cmd": str(sess.get("emulator_shutdown_cmd", "")).strip() or None,
        }

    logger.warning(f"⚠️ {EMULATORS_CONFIG.name} 里没有设备 {device} 对应的会话")
    return empty


def emulator_instance_id(device: str) -> Optional[str]:
    """从会话命令里解析出 BlueStacks 实例 id。

    ``emulators.json`` 的 ``emulator_shutdown_cmd`` 形如
    ``python scripts/bluestack-tool.py stop --id 1``，优先用它（``--id N``
    语义明确）；回落到 ``emulator_start_cmd`` 的 ``-Id N``。

    Args:
        device: 模拟器地址，如 ``192.168.1.150:5555``。

    Returns:
        Optional[str]: 实例 id 字符串；两处都解析不到时返回 ``None``。
    """
    cmds = load_emulator_session_cmds(device)
    for cmd in (cmds.get("shutdown_cmd"), cmds.get("start_cmd")):
        match = re.search(r"(?:--id|-Id)\s+(\d+)", cmd or "")
        if match:
            return match.group(1)
    return None


def emulator_player_running(device: str) -> Optional[bool]:
    """查询模拟器实例的主进程是否存活。

    走项目现成的 ``scripts/bluestack-tool.py status --format json``（只读，无副作用），
    它的三重识别比裸查进程名可靠。

    用途是区分两种「离线」，避免无谓等待：

    - 主进程根本没起 → ``adb connect`` 必然徒劳，应立即拉起模拟器；
    - 主进程在跑但系统没就绪 → 值得重试 ``adb connect`` 等它 boot 完。

    Args:
        device: 模拟器地址。

    Returns:
        Optional[bool]: ``True``/``False`` 为探测结果；``None`` 表示探测不了
        （实例 id 解析失败 / 子进程异常 / 输出非 JSON），调用方应退回保守路径。
    """
    instance_id = emulator_instance_id(device)
    if not instance_id:
        logger.warning("⚠️ 无法从会话命令解析实例 id，跳过进程存活探测")
        return None

    try:
        result = subprocess.run(
            [
                sys.executable,
                str(BLUESTACK_TOOL),
                "status",
                "--id",
                instance_id,
                "--format",
                "json",
            ],
            capture_output=True,
            timeout=EMULATOR_PROBE_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败只影响快慢，不该中断主流程
        logger.warning(f"⚠️ 实例状态探测失败: {type(exc).__name__}: {exc}")
        return None

    raw = result.stdout.decode("utf-8", errors="replace")
    try:
        info = json.loads(raw).get("instance") or {}
    except json.JSONDecodeError:
        logger.warning(f"⚠️ 实例状态输出不是 JSON: {raw[:200]!r}")
        return None

    running = bool(info.get("player_running"))
    logger.info(
        f"🔎 实例 {instance_id} 进程存活={running}，状态={info.get('status')}，"
        f"PID 数={info.get('pid_count')}"
    )
    return running


# --------------------------------------------------------------------------- #
# 基础 IO：adb / 截图 / OCR
# --------------------------------------------------------------------------- #
def adb(*args: str, timeout: int = 30) -> str:
    """执行 adb 子命令。

    Args:
        *args: 传给 adb 的参数（不含设备串）。
        timeout: 秒级超时。

    Returns:
        str: 标准输出（解码失败时用替换字符兜底）。
    """
    result = subprocess.run(
        [ADB_BIN, "-s", DEVICE_DEFAULT, *args],
        capture_output=True,
        timeout=timeout,
    )
    return result.stdout.decode("utf-8", errors="replace")


def tap(x: int, y: int, wait: float = 1.2) -> None:
    """点击屏幕坐标并等待界面稳定。

    Args:
        x: 横坐标。
        y: 纵坐标。
        wait: 点击后等待秒数。
    """
    adb("shell", "input", "tap", str(x), str(y))
    time.sleep(wait)


def scroll_list_once() -> None:
    """把「任务清单」条目区向下翻一屏。

    只在 :func:`find_quest_in_list` 里使用；手势落在条目区内部，避开面板底部的
    「切换区域」按钮，时长刻意放慢以免变成 fling 甩过目标条目。
    """
    adb(
        "shell",
        "input",
        "swipe",
        str(LIST_SCROLL_FROM[0]),
        str(LIST_SCROLL_FROM[1]),
        str(LIST_SCROLL_TO[0]),
        str(LIST_SCROLL_TO[1]),
        str(LIST_SCROLL_DURATION_MS),
    )
    time.sleep(LIST_SCROLL_SETTLE_SECONDS)


def screenshot(name: str, image_dir: Path) -> Path:
    """截图并落盘。

    Args:
        name: 文件名（不含扩展名）。
        image_dir: 存放目录。

    Returns:
        Path: 截图路径。
    """
    image_dir.mkdir(parents=True, exist_ok=True)
    path = image_dir / f"{name}.png"
    data = b""
    for _ in range(3):
        data = subprocess.run(
            [ADB_BIN, "-s", DEVICE_DEFAULT, "exec-out", "screencap", "-p"],
            capture_output=True,
            timeout=60,
        ).stdout
        if len(data) > 1000:
            break
        time.sleep(1.5)
    path.write_bytes(data)
    return path


def ocr_items(path: Path) -> List[Dict]:
    """对截图调用 OCR 服务，返回文本 + 坐标列表。

    Args:
        path: 截图路径。

    Returns:
        List[Dict]: 每项含 ``text`` / ``score`` / ``center`` / ``box``；
            OCR 失败时返回空列表。
    """
    payload = {
        "file": base64.b64encode(path.read_bytes()).decode("utf-8"),
        "fileType": 1,
        "useDocOrientationClassify": False,
        "useDocUnwarping": False,
        "useTextlineOrientation": False,
    }
    data = None
    for attempt in range(2):
        try:
            resp = requests.post(OCR_URL, json=payload, timeout=90)
            resp.raise_for_status()
            data = resp.json()
            break
        except Exception as exc:  # noqa: BLE001 - 网络异常要重试一次再放弃
            if attempt == 1:
                logger.warning(f"⚠️ OCR 请求失败: {type(exc).__name__}: {exc}")
                return []
            time.sleep(2)
    if not data:
        return []

    results = data.get("result", {}).get("ocrResults", [])
    if not results:
        return []
    pruned = results[0].get("prunedResult", {})
    items: List[Dict] = []
    for text, score, poly in zip(
        pruned.get("rec_texts", []),
        pruned.get("rec_scores", []),
        pruned.get("dt_polys", []),
    ):
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        items.append(
            {
                "text": text,
                "score": round(float(score), 3),
                "center": (int(sum(xs) / len(xs)), int(sum(ys) / len(ys))),
                "box": [int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))],
            }
        )
    return items


class Frame:
    """一帧截图 + 其 OCR 结果，避免同一帧反复请求 OCR。"""

    def __init__(self, image_dir: Path) -> None:
        """初始化空帧。

        Args:
            image_dir: 截图存放目录。
        """
        self.image_dir = image_dir
        self.path: Optional[Path] = None
        self.items: List[Dict] = []

    def refresh(self, name: str = "frame") -> "Frame":
        """重新截图并 OCR。

        Args:
            name: 截图名。

        Returns:
            Frame: 自身，便于链式调用。
        """
        self.path = screenshot(name, self.image_dir)
        self.items = ocr_items(self.path)
        return self

    def find(
        self,
        keyword: str,
        box: Optional[Sequence[int]] = None,
        min_score: float = 0.6,
    ) -> Optional[Dict]:
        """在（可选的）区域内按子串查找第一条命中文本。

        Args:
            keyword: 关键词（子串匹配）。
            box: ``(x1, y1, x2, y2)`` 限定搜索区域；``None`` 表示整屏。
            min_score: 置信度下限。

        Returns:
            Optional[Dict]: 命中的 OCR 项；未命中返回 ``None``。
        """
        for item in self.items:
            if item["score"] < min_score or keyword not in item["text"]:
                continue
            if box is not None:
                x1, y1, x2, y2 = box
                cx, cy = item["center"]
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            return item
        return None

    def find_exact(
        self,
        text: str,
        box: Optional[Sequence[int]] = None,
        min_score: float = 0.6,
    ) -> Optional[Dict]:
        """按**完全相等**查找文本（去首尾空白后比较）。

        ``find()`` 是子串匹配，用它找弹窗按钮会把「已完成」「完成度」之类一起命中 ——
        清栏时要判断"这条追踪任务的按钮是不是可领奖的「完成」"，必须全等。

        Args:
            text: 目标文本（比较前两侧都去空白）。
            box: ``(x1, y1, x2, y2)`` 限定搜索区域；``None`` 表示整屏。
            min_score: 置信度下限。

        Returns:
            Optional[Dict]: 命中的 OCR 项；未命中返回 ``None``。
        """
        target = (text or "").strip()
        for item in self.items:
            if item["score"] < min_score or (item["text"] or "").strip() != target:
                continue
            if box is not None:
                x1, y1, x2, y2 = box
                cx, cy = item["center"]
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            return item
        return None

    def find_all(self, keyword: str, box: Optional[Sequence[int]] = None) -> List[Dict]:
        """按子串查找区域内全部命中项。

        Args:
            keyword: 关键词（子串匹配）。
            box: 限定区域。

        Returns:
            List[Dict]: 命中列表。
        """
        hits = []
        for item in self.items:
            if keyword not in item["text"]:
                continue
            if box is not None:
                x1, y1, x2, y2 = box
                cx, cy = item["center"]
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            hits.append(item)
        return hits

    def find_any(self, keywords: Sequence[str], box: Optional[Sequence[int]] = None) -> List[Dict]:
        """区域内命中**任一**关键词的项（用于定位被 OCR 拆行的条目）。

        Args:
            keywords: 关键词集合。
            box: 限定区域。

        Returns:
            List[Dict]: 命中列表。
        """
        hits = []
        for item in self.items:
            if not any(k in item["text"] for k in keywords):
                continue
            if box is not None:
                x1, y1, x2, y2 = box
                cx, cy = item["center"]
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            hits.append(item)
        return hits

    def region_text(self, box: Optional[Sequence[int]] = None) -> str:
        """把区域内（或整屏）的 OCR 文本按阅读顺序拼成一个串。

        任务名经常被 OCR 拆成多行 —— 实测「通关史诗7-聚魂之地」会被切成
        ``通关史诗7-聚`` + ``魂之地``。逐条做子串匹配永远匹配不到完整任务名，
        拼起来再匹配才稳。

        Args:
            box: ``(x1, y1, x2, y2)`` 限定区域；``None`` 表示整屏。

        Returns:
            str: 拼接后的文本。
        """
        parts: List[str] = []
        for item in sorted(self.items, key=lambda d: (d["box"][1], d["box"][0])):
            if box is not None:
                x1, y1, x2, y2 = box
                cx, cy = item["center"]
                if not (x1 <= cx <= x2 and y1 <= cy <= y2):
                    continue
            parts.append(item["text"])
        return "".join(parts)

    def has(self, keyword: str, box: Optional[Sequence[int]] = None) -> bool:
        """区域内（文本拼接后）是否出现关键词。

        Args:
            keyword: 关键词（子串匹配）。
            box: 限定区域。

        Returns:
            bool: 是否命中。
        """
        return keyword in self.region_text(box)


# --------------------------------------------------------------------------- #
# 金黄感叹号（颜色掩膜）
# --------------------------------------------------------------------------- #
def find_yellow_badges(image_path: Path, box: Sequence[int] = TRACK_BOX) -> List[Tuple[int, int]]:
    """定位区域内所有金黄色的「!」按钮。

    判据与 ``quest_claimer.py`` 一致：``R>200 & G>170 & B<110``，
    连通域面积 1600~3200 px、长宽比接近 1。

    Args:
        image_path: 720x1280 截图路径。
        box: ``(x1, y1, x2, y2)`` 搜索区域。

    Returns:
        List[Tuple[int, int]]: 按 y 排序的按钮中心坐标。
    """
    if image_path is None or not image_path.exists():
        return []
    arr = np.asarray(Image.open(image_path).convert("RGB")).astype(np.int16)
    x1, y1, x2, y2 = box
    region = arr[y1:y2, x1:x2]
    mask = (
        (region[:, :, 0] > YELLOW_R) & (region[:, :, 1] > YELLOW_G) & (region[:, :, 2] < YELLOW_B)
    )
    if not mask.any():
        return []

    height, width = mask.shape
    labels = np.zeros((height, width), dtype=np.int32)
    current = 0
    stack: List[Tuple[int, int]] = []
    for sy in range(height):
        for sx in range(width):
            if not mask[sy, sx] or labels[sy, sx]:
                continue
            current += 1
            stack.append((sy, sx))
            labels[sy, sx] = current
            while stack:
                cy, cx = stack.pop()
                for ny in (cy - 1, cy, cy + 1):
                    for nx in (cx - 1, cx, cx + 1):
                        if 0 <= ny < height and 0 <= nx < width:
                            if mask[ny, nx] and not labels[ny, nx]:
                                labels[ny, nx] = current
                                stack.append((ny, nx))

    badges: List[Tuple[int, int]] = []
    for label in range(1, current + 1):
        ys, xs = np.nonzero(labels == label)
        area = len(ys)
        if not (BADGE_MIN_AREA <= area <= BADGE_MAX_AREA):
            continue
        box_w = xs.max() - xs.min() + 1
        box_h = ys.max() - ys.min() + 1
        if box_w < 35 or box_h < 35:
            continue
        if not (0.7 <= box_w / box_h <= 1.4):
            continue
        badges.append((int(xs.mean()) + x1, int(ys.mean()) + y1))
    return sorted(badges, key=lambda p: p[1])


# --------------------------------------------------------------------------- #
# 执行器
# --------------------------------------------------------------------------- #
class SoulLandRunner:
    """「秘境」每周挑战的执行器。"""

    def __init__(self, args: argparse.Namespace) -> None:
        """初始化执行器。

        Args:
            args: 命令行参数。
        """
        self.device = args.device
        self.char_name = args.char
        self.config_name = args.config
        self.max_seconds = args.max_seconds
        self.dry_run = args.dry_run
        self.skip_start = args.skip_start
        self.keep_game = args.keep_game
        self.start_emulator = args.start_emulator
        self.keep_emulator = args.keep_emulator
        self.emulator_launched = False  # 本次运行是否由本脚本拉起了模拟器
        self.image_dir = (
            Path(args.image_dir)
            if args.image_dir
            else resolve_project_path(
                "log", "weekly_soul_land", datetime.now().strftime("%Y-%m-%d")
            )
        )
        self.frame = Frame(self.image_dir)
        self.cleared = 0
        self.attempts = 0
        # 层数记账：周任务是 14 层连续的史诗链，必须知道「打完的是第几层」才能
        # 判断该继续还是收工。两个值都来自界面文本（追踪栏 / 交付弹窗标题），
        # 从不自己推算 —— 推算一旦错位就会少打或多打。
        self.current_level: Optional[int] = None  # 当前挂在追踪栏、准备打的那一层
        self.completed_level: Optional[int] = None  # 本次交付掉的那一层
        self.deadline = 0.0
        self.stop_reason = ""

    # ---------------------------- 流程 ---------------------------- #
    def run(self) -> int:
        """执行完整的一轮每周挑战。

        Returns:
            int: 进程退出码，0 表示流程正常跑完（含「打不过」）。
        """
        global DEVICE_DEFAULT
        DEVICE_DEFAULT = self.device
        update_log_context({"config": self.config_name, "emulator": self.device})

        self.deadline = time.monotonic() + self.max_seconds
        logger.info("=" * 60)
        logger.info("🏰 每周挑战「秘境」自动闯关")
        logger.info(f"   设备={self.device}  职业={self.char_name}  硬超时={self.max_seconds}s")
        logger.info(f"   截图目录={self.image_dir}")
        logger.info("=" * 60)

        try:
            if not self.ensure_emulator_online():
                self.stop_reason = f"模拟器 {self.device} 离线"
                return self.finish(1)

            if not self.ensure_in_game():
                self.stop_reason = "未能进入游戏主世界"
                return self.finish(1)

            if self.dry_run:
                self.probe()
                self.stop_reason = "dry-run 探测完成"
                return self.finish(0)

            if not self.ensure_quest_accepted():
                self.stop_reason = "任务清单里没有可接的「秘境」"
                return self.finish(1)

            self.main_loop()
        except Exception as exc:  # noqa: BLE001 - 顶层兜底，保证能发通知
            logger.error(f"❌ 运行异常: {type(exc).__name__}: {exc}", exc_info=True)
            self.stop_reason = f"运行异常: {type(exc).__name__}"
            return self.finish(1)

        return self.finish(0)

    def main_loop(self) -> None:
        """主循环：打一层 → 看感叹号 → 交付并接下一层 → 继续，直到打完或打不过。

        秘境是**连续 14 层**的史诗链，每层的下一层都由交付弹窗直接给出。因此
        本循环唯一的退出条件是：打不过（含重试仍灰）、层级超界、或硬超时 ——
        不再靠「任务清单里还有没有下一条」判断（清单里根本没有秘境条目）。

        Returns:
            None
        """
        while time.monotonic() < self.deadline:
            # 上一轮战斗结束但还没交付（例如上次运行被超时打断）：先交付再接下一层
            if self.quest_is_claimable():
                if not self.claim_and_take_next():
                    return
                continue

            if self.current_level and self.current_level > LEVEL_MAX:
                self.stop_reason = f"已到第 {self.current_level} 层，超出每周 {LEVEL_MAX} 层上限"
                logger.info(f"🏁 {self.stop_reason}")
                return

            cleared_this_level = False
            for retry in range(LEVEL_RETRY_MAX + 1):
                self.attempts += 1
                suffix = f"，第 {retry + 1} 次尝试" if retry else ""
                logger.info(
                    f"\n⚔️ 第 {self.attempts} 次出击{suffix}"
                    f"（本轮已通关 {self.cleared} 层，当前第 {self.current_level or '?'} 层）"
                )
                if not self.goto_fight():
                    self.stop_reason = "无法进入战斗（界面异常）"
                    return

                if not self.wait_fight_over():
                    self.stop_reason = "等待战斗结束超时"
                    return

                if self.quest_is_claimable():
                    cleared_this_level = True
                    logger.info("🎉 这一层过了（感叹号已变金黄）")
                    break

                if retry < LEVEL_RETRY_MAX:
                    # 感叹号是动画元素，理论上可能整段落在暗相位；但更常见的是
                    # 「战斗开始即被秒」或「刚回野外界面还没刷新」。重试一次成本
                    # 只有一场自动战斗，比误判收工（漏掉整整一层）划算得多。
                    logger.warning("⚠️ 感叹号仍是灰色，再打一次确认是否真的打不过")
                    time.sleep(3)
                else:
                    self.stop_reason = "打不过（重试后感叹号仍是灰色）"
                    logger.info("🛑 打不过，本轮结束")
                    return

            if cleared_this_level and not self.claim_and_take_next():
                return

        self.stop_reason = f"达到硬超时 {self.max_seconds}s"

    def finish(self, code: int) -> int:
        """收尾：汇总日志、发通知、可选关游戏。

        Args:
            code: 退出码。

        Returns:
            int: 退出码（原样返回）。
        """
        elapsed = int(time.monotonic() - (self.deadline - self.max_seconds))
        summary = (
            f"时间: {elapsed // 60} 分 {elapsed % 60} 秒\n"
            f"出击次数: {self.attempts}\n"
            f"通关层数: {self.cleared}\n"
            f"结束原因: {self.stop_reason or '正常结束'}"
        )
        logger.info("=" * 60)
        logger.info("📊 本轮小结\n" + summary)
        logger.info("=" * 60)

        if self.dry_run:
            logger.info("dry-run 结束：不发通知、不动游戏")
            return code

        title = "秘境" + ("✅" if self.cleared else "⚠️")
        try:
            ok = send_notification(title, summary, provider="bark")
            logger.info(f"📱 通知发送{'成功' if ok else '失败'}: {title}")
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响退出
            logger.error(f"❌ 发送通知异常: {type(exc).__name__}: {exc}")

        if not self.keep_game:
            logger.info("关闭游戏…")
            adb("shell", "am", "force-stop", PACKAGE)
        if self.emulator_launched and not self.keep_emulator:
            self._shutdown_emulator()
        return code

    def _shutdown_emulator(self) -> None:
        """关闭本次由脚本自己拉起的模拟器。

        计划任务环境下不像 Agent 沙箱会回收派生进程，不主动关就会留下一个常驻
        BlueStacks。**只关自己拉起的**：跑之前就在线的实例不动。

        Returns:
            None
        """
        cmds = load_emulator_session_cmds(self.device)
        shutdown_cmd = cmds["shutdown_cmd"]
        if not shutdown_cmd:
            logger.warning("⚠️ emulators.json 里没有该会话的 emulator_shutdown_cmd，模拟器保持运行")
            return

        # 会话命令里写的是裸 `python`，计划任务环境的 PATH 未必有 —— 换成当前解释器
        if not shutil.which("python"):
            shutdown_cmd = re.sub(r"^\s*python\b", f'"{sys.executable}"', shutdown_cmd)
        logger.info(f"🧹 关闭本次拉起的模拟器: {shutdown_cmd}")
        try:
            subprocess.run(shutdown_cmd, shell=True, capture_output=True, timeout=180)
        except Exception as exc:  # noqa: BLE001 - 关不掉不该影响退出码
            logger.error(f"❌ 关闭模拟器异常: {type(exc).__name__}: {exc}")
        if self._device_online():
            logger.warning("⚠️ 关闭命令已执行，但设备仍在 online 状态")
        else:
            logger.info("✅ 模拟器已关闭")

    # ---------------------------- 步骤 ---------------------------- #
    def ensure_emulator_online(self, timeout: int = 120) -> bool:
        """确保模拟器在线（``adb devices`` 里是 ``device`` 状态）。

        先判主进程死活，再决定要不要等 —— **不无条件空转**：

        1. 设备已在线 → 直接返回；
        2. 主进程根本没起（``bluestack-tool status`` 的 ``player_running=False``）
           → ``adb connect`` 必然徒劳，**立即拉起**；
           主进程在跑但系统没就绪 → 值得重试 ``adb connect`` 直到 ``timeout``；
        3. 拉起走两级兜底：先 ``emulators.json`` 的 ``emulator_start_cmd``
           （``start_bluestacks.ps1`` 是幂等的，不打扰已在跑的实例），
           仍不上线再用 ``emulator_control.restart_emulator`` 完整重启。

        ⚠️ 早先版本无条件先重试 ``timeout``（120）秒才拉起：模拟器压根没开时
        要白等 2 分钟，用户会误以为「不会自动启动」。改成先探进程后，
        冷启动路径省掉整段空转。

        启动动作由本进程承载，拉起的实例会在 ``finish()`` 里关掉（见
        ``_shutdown_emulator``）。``--no-start-emulator`` 可只保留第 1 级。

        Args:
            timeout: 主进程在跑时 ``adb connect`` 重试总时长（秒）。

        Returns:
            bool: 是否在线。
        """
        if self._device_online():
            logger.info(f"✅ 模拟器在线: {self.device}")
            return True
        if not self.start_emulator:
            logger.error("❌ 模拟器离线，且已禁用自动启动（--no-start-emulator）")
            return False

        running = emulator_player_running(self.device)
        if running is False:
            logger.warning("⚠️ 未发现该实例的模拟器进程，直接启动（省去无谓的 adb 重试）…")
        else:
            if running:
                logger.warning(
                    f"⚠️ 模拟器进程在跑但 {self.device} 未就绪，"
                    f"重试 adb connect（最长 {timeout}s）…"
                )
            else:
                logger.warning(f"⚠️ 进程存活未知，先重试 adb connect（最长 {timeout}s）…")
            if self._wait_online(timeout):
                return True
            logger.warning("⚠️ adb 重试耗尽，仍走启动命令兜底…")

        self._run_emulator_start_cmd()
        if self._wait_online(EMULATOR_BOOT_TIMEOUT):
            self.emulator_launched = True
            return True

        logger.warning("⚠️ 幂等启动后仍离线，退化为完整重启…")
        self._restart_emulator()
        if self._wait_online(EMULATOR_BOOT_TIMEOUT):
            self.emulator_launched = True
            return True

        logger.error(f"❌ 自动拉起后 {self.device} 仍离线")
        return False

    def _wait_online(self, timeout: int) -> bool:
        """等待设备上线，期间反复 ``adb connect``。

        Args:
            timeout: 等待总时长（秒）。

        Returns:
            bool: 是否在线。
        """
        started = time.monotonic()
        while True:
            if self._device_online():
                logger.info(f"✅ 模拟器在线: {self.device}")
                return True
            if time.monotonic() - started > timeout:
                return False
            logger.warning(f"⚠️ 模拟器 {self.device} 未就绪，尝试 adb connect…")
            adb("connect", self.device)
            time.sleep(8)

    def _run_emulator_start_cmd(self) -> None:
        """执行 ``emulators.json`` 里该会话的模拟器启动命令。

        与 ``emulator_manager._run_start_cmd`` 同构（shell 执行），额外收集
        输出用于排错；失败不抛异常 —— 后面还有完整重启兜底。

        Returns:
            None
        """
        start_cmd = load_emulator_session_cmds(self.device)["start_cmd"]
        if not start_cmd:
            logger.warning("⚠️ emulators.json 里没有该会话的 emulator_start_cmd")
            return
        logger.info(f"🚀 执行启动命令: {start_cmd}")
        try:
            subprocess.run(
                start_cmd,
                shell=True,
                capture_output=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            logger.warning("⚠️ 启动命令 120 秒未返回，继续等设备上线")
        except Exception as exc:  # noqa: BLE001 - 启动失败后面有重启兜底
            logger.error(f"❌ 执行启动命令失败: {type(exc).__name__}: {exc}")

    def _restart_emulator(self) -> None:
        """用 ``emulator_control.restart_emulator`` 完整重启模拟器。

        Returns:
            None
        """
        cmds = load_emulator_session_cmds(self.device)
        try:
            from emulator_control import EmulatorRestartConfig, restart_emulator
        except Exception as exc:  # noqa: BLE001 - 导入失败不该中断主流程
            logger.error(f"❌ 导入 emulator_control 失败: {type(exc).__name__}: {exc}")
            return
        try:
            restart_emulator(
                EmulatorRestartConfig(
                    emulator=self.device,
                    shutdown_cmd=cmds["shutdown_cmd"],
                    start_cmd=cmds["start_cmd"],
                ),
                logger,
            )
        except Exception as exc:  # noqa: BLE001 - 同上
            logger.error(f"❌ 重启模拟器异常: {type(exc).__name__}: {exc}")

    def _device_online(self) -> bool:
        """判断目标设备在 ``adb devices`` 里是否为可用状态。

        Returns:
            bool: 是否在线。
        """
        try:
            out = adb("devices")
        except Exception as exc:  # noqa: BLE001 - adb 自身异常按离线处理
            logger.warning(f"⚠️ adb devices 失败: {type(exc).__name__}: {exc}")
            return False
        for line in out.splitlines():
            if line.startswith(self.device) and "\tdevice" in line:
                return True
        return False

    def ensure_in_game(self) -> bool:
        """确保游戏处于野外主世界。

        ``--skip-start`` 只表示"不重启游戏"，**不等于**"游戏一定在跑"：模拟器刚被
        冷启动时游戏还停在桌面，旧实现会在这段空等满 180 秒再报「未进入主世界」。
        因此跳过重启时也先看一眼前台包名，不是游戏就主动拉起。

        Returns:
            bool: 是否就绪。
        """
        if self.skip_start:
            logger.info("跳过重启，直接确认界面…")
            if not self._game_in_foreground():
                logger.info("游戏不在前台，直接拉起（跳过重启 ≠ 不启动）")
                self._launch_game()
        else:
            logger.info("重启游戏…")
            adb("shell", "am", "force-stop", PACKAGE)
            time.sleep(2)
            self._launch_game()

        started = time.monotonic()
        # 角色选择页可能中途回弹（选错角色 / 加载失败），所以不设"只选一次"的
        # 标志位：只要页面上还有「进入游戏」，就重新走一遍选角流程。但要有上限 ——
        # 游戏卡在选角页时无限重选只会把 180 秒预算烧光，还刷一堆无用点击。
        pick_attempts = 0
        while time.monotonic() - started < 180:
            frame = self.frame.refresh("boot")
            if self.is_field(frame):
                logger.info("已在野外主世界")
                return True
            if frame.has("进入游戏"):
                pick_attempts += 1
                if pick_attempts > 3:
                    self.stop_reason = "角色选择页反复回弹，未能进入主世界"
                    logger.error(f"❌ 连续 {pick_attempts - 1} 次进入游戏失败，放弃")
                    return False
                logger.info(f"到达角色选择页（第 {pick_attempts} 次尝试）")
                if not self.select_character(frame):
                    self.stop_reason = f"角色选择页上找不到职业「{self.char_name}」"
                    return False
                continue
            time.sleep(3)

        logger.error("❌ 180 秒内未进入主世界")
        return False

    def _launch_game(self) -> None:
        """通过 LAUNCHER 意图启动游戏。

        Returns:
            None
        """
        adb("shell", "monkey", "-p", PACKAGE, "-c", "android.intent.category.LAUNCHER", "1")

    def _game_in_foreground(self) -> bool:
        """判断游戏当前是否在前台。

        用 ``dumpsys window`` 读 ``mCurrentFocus``。读不到时不报错、返回 ``True``
        （保守假设游戏在跑），避免在某些 ROM 上因权限/字段差异误拉起正在玩的游戏。

        Returns:
            bool: 前台包名是否为游戏包。
        """
        try:
            out = adb("shell", "dumpsys", "window", timeout=20)
        except Exception as exc:  # noqa: BLE001 - 探测失败不该中断主流程
            logger.warning(f"⚠️ 读取前台窗口失败: {type(exc).__name__}: {exc}")
            return True
        for line in out.splitlines():
            if "mCurrentFocus" in line or "mFocusedApp" in line:
                if PACKAGE in line:
                    return True
                logger.info(f"🔎 当前前台: {line.strip()}")
                return False
        return True

    def select_character(self, frame: Optional[Frame] = None) -> bool:
        """在角色选择页选中指定职业，确认选中后再点「进入游戏」。

        ⚠️ 2026-12-18 踩坑复现：职业名文字标签在图标**下方**，点文字中心
        只是点到标签文字，角色并不会切换 —— 游戏仍停在原来的角色上。旧实现
        只点文字中心，于是"选了战士"却进了上次选中的萨满祭司，整轮因为追踪栏
        没有秘境任务而在「任务清单里没有秘境」处结束。

        现在按 ``auto_dungeon_account.select_character`` 的既有做法点上移
        60px 的图标，并且**读颜色确认选中环已亮**才进游戏：宁愿多等两秒，
        也不要带着错角色进游戏（错角色 = 整轮白跑）。

        Args:
            frame: 角色选择页的帧；``None`` 时重新截图。

        Returns:
            bool: 是否已成功选择并点击「进入游戏」。
        """
        # 角色选择页是**逐步渲染**的：刚拉起游戏时「进入游戏」按钮先出来，
        # 职业格和名字要再等一两秒（2026-12-18 冷启动实测：按钮已在，名字还没有）。
        # 所以找不到职业就原地重拍几帧，而不是立刻判失败。
        target = None
        frame = frame or self.frame.refresh("char_select")
        for attempt in range(CHAR_FIND_ATTEMPTS):
            target = frame.find(self.char_name)
            if target is not None:
                break
            if attempt == CHAR_FIND_ATTEMPTS - 1:
                break
            logger.info(f"⏳ 角色格子还在渲染，等 2 秒重拍（{attempt + 1}/{CHAR_FIND_ATTEMPTS}）")
            time.sleep(2)
            frame = self.frame.refresh(f"char_select_{attempt + 1}")
        if target is None:
            logger.error(
                f"❌ 角色选择页上没找到职业「{self.char_name}」"
                f"（重拍 {CHAR_FIND_ATTEMPTS} 帧）"
            )
            return False

        label_x, label_y = target["center"]
        icon_point = (label_x, label_y - CHAR_ICON_OFFSET_Y)
        logger.info(
            f"👆 选择职业「{self.char_name}」：点图标 {icon_point}"
            f"（文字标签在 {target['center']}，点标签不会切换角色）"
        )
        tap(*icon_point, wait=2.0)

        for attempt in range(CHAR_SELECT_ATTEMPTS):
            frame = self.frame.refresh(f"char_selected_{attempt}")
            if self._character_is_selected(frame.path, frame, icon_point):
                logger.info(f"✅ 已选中「{self.char_name}」（选中环已亮）")
                break
            if attempt == CHAR_SELECT_ATTEMPTS - 1:
                logger.error(f"❌ {CHAR_SELECT_ATTEMPTS} 次点击后「{self.char_name}」仍未选中")
                return False
            logger.warning("⚠️ 选中环没亮，重点一次职业图标")
            tap(*icon_point, wait=2.0)

        logger.info("👆 点击「进入游戏」")
        tap(*CHAR_ENTER, wait=3)
        return True

    def _character_is_selected(
        self,
        image_path: Optional[Path],
        frame: Frame,
        icon_point: Tuple[int, int],
    ) -> bool:
        """判断指定职业图标是否处于选中态（外圈金色高亮）。

        用颜色而不是 OCR：职业名文字在被选中前后完全一样，只有图标外圈的
        高亮环会变（实测暖色像素 0~5 → 905~958）。

        Args:
            image_path: 该帧的截图路径（颜色分析用）；``None`` 时退回 OCR。
            frame: 该帧（找不到职业文字时用来兜底判定）。
            icon_point: 职业图标中心坐标。

        Returns:
            bool: 是否已选中。
        """
        if image_path is None or not Path(image_path).exists():
            # 没有截图就只能看文字：至少确认职业标签还在屏幕上
            return self.char_name in frame.region_text()

        arr = np.asarray(Image.open(image_path).convert("RGB")).astype(np.int16)
        cx, cy = icon_point
        r = CHAR_RING_RADIUS
        if not (r <= cx < arr.shape[1] - r and r <= cy < arr.shape[0] - r):
            return False

        sub = arr[cy - r : cy + r, cx - r : cx + r]
        yy, xx = np.mgrid[-r:r, -r:r]
        dist = np.sqrt(xx**2 + yy**2)
        ring = (dist > r * CHAR_RING_INNER_RATIO) & (dist < r * CHAR_RING_OUTER_RATIO)
        pixels = sub[ring]
        if pixels.size == 0:
            return False

        warm = int(
            (
                (pixels[:, 0] > 170)
                & (pixels[:, 1] > 140)
                & (pixels[:, 2] < 150)
            ).sum()
        )
        luma = float(pixels.mean(axis=1).mean())
        selected = warm >= CHAR_RING_MIN_WARM and luma >= CHAR_RING_MIN_LUMA
        logger.info(
            f"🔍 选中环检测: 暖色像素={warm}（阈值 {CHAR_RING_MIN_WARM}），"
            f"平均亮度={luma:.1f}（阈值 {CHAR_RING_MIN_LUMA}）→ "
            f"{'已选中' if selected else '未选中'}"
        )
        return selected

    def is_field(self, frame: Frame) -> bool:
        """判断当前是否为野外主世界。

        Args:
            frame: 当前帧。

        Returns:
            bool: 主世界特征（右侧有「礼包」按钮）且顶部没有副本标题。
        """
        if not frame.has("礼包", GIFT_BOX):
            return False
        return not frame.has(QUEST_KEYWORD, TOP_BOX)

    def has_quest_in_track(self, frame: Optional[Frame] = None) -> bool:
        """任务追踪栏里是否已有「秘境」。

        Args:
            frame: 可复用的帧；``None`` 时重新截图。

        Returns:
            bool: 是否存在。
        """
        frame = frame or self.frame.refresh("track")
        return frame.has(QUEST_KEYWORD, TRACK_BOX)

    def locate_claim_badge(self) -> Optional[Tuple[int, int]]:
        """多帧定位金黄感叹号，返回其中心坐标。

        感叹号按钮是**动画元素**：实测同一位置 26 帧真实截图，金黄连通域
        面积在 2226~2846 px 之间跳动（极差 620px）。单帧截图可能恰好落在
        暗相位而漏判，导致「明明通关却判成打不过」的假阴性 —— 这里连取
        多帧，任一帧命中即返回。

        只做截图 + 颜色分析，不调 OCR，所以每帧约 0.5 秒。

        Returns:
            Optional[Tuple[int, int]]: 感叹号中心坐标；多帧均未命中时返回 ``None``。
        """
        for i in range(CLAIM_BADGE_ATTEMPTS):
            path = screenshot(f"badge_{i}", self.image_dir)
            badges = find_yellow_badges(path)
            if badges:
                if i:
                    logger.info(f"🔔 金黄感叹号在第 {i + 1} 帧命中（前 {i} 帧撞上动画暗相位）")
                else:
                    logger.info(f"🔔 任务追踪栏发现金黄感叹号: {badges}")
                return badges[0]
            if i < CLAIM_BADGE_ATTEMPTS - 1:
                time.sleep(CLAIM_BADGE_INTERVAL)
        logger.info(f"⚪ 连续 {CLAIM_BADGE_ATTEMPTS} 帧未发现金黄感叹号")
        return None

    def quest_is_claimable(self) -> bool:
        """任务追踪条目的感叹号是否已变金黄（= 这一层过了）。

        走多帧判定：感叹号是动画元素，单帧可能撞上暗相位而漏判。

        Returns:
            bool: 是否可交付。
        """
        return self.locate_claim_badge() is not None

    def track_entry_point(self, frame: Frame) -> Tuple[int, int]:
        """算出任务追踪条目的点击点。

        任务名会被 OCR 拆行，所以用「通关/史诗」这类行标记词定位，
        再取这些片段的外接 y 中心。

        Args:
            frame: 当前帧（需已含任务追踪栏文本）。

        Returns:
            Tuple[int, int]: 点击坐标；找不到时回落到固定坐标。
        """
        hits = frame.find_any(TRACK_MARKERS, TRACK_BOX)
        if not hits:
            return (TRACK_CLICK_X, 111)
        top = min(h["box"][1] for h in hits)
        bottom = max(h["box"][3] for h in hits)
        return (TRACK_CLICK_X, (top + bottom) // 2)

    def ensure_quest_accepted(self) -> bool:
        """确保任务追踪栏里挂着「秘境」。

        追踪栏已经挂着秘境时（最常见：上周停在某一层、或本轮前置任务刚接完），
        顺手从条目文本里解析出「当前第几层」，主循环据此判断是否已到 14 层上限。
        追踪栏文本是「通关史诗11-凋零废墟」这种两行拼接，正则容忍中间的换行碎片。

        Returns:
            bool: 是否接取成功（或本来就有）。
        """
        frame = self.frame.refresh("quest_check")
        if self.has_quest_in_track(frame):
            self.current_level = self._parse_level(frame, TRACK_BOX) or self.current_level
            logger.info(
                f"任务追踪栏已有「秘境」"
                f"（当前第 {self.current_level or '?'} 层），直接开打"
            )
            return True
        return self.accept_from_list()

    def find_quest_in_list(self) -> Optional[Dict]:
        """在「任务清单」里逐屏查找「【秘境】」条目。

        任务清单是**按区域分组、可滚动**的长列表（2026-12-03 复核 2026-10-05 的
        ``quest_list.png``：标题「任务清单(亡灵之地)」、一屏只显示 5 条且第 5 条被
        面板下沿截断、底部另有「切换区域」按钮）。旧实现只读首屏一帧，秘境条目
        排在首屏之外时永远找不到 —— 2026-09-28 起连续 11 周都是
        「任务清单里没找到秘境条目」，而清单其实已经正常打开了。

        Returns:
            Optional[Dict]: 命中的 OCR 条目（坐标为当前屏，可直接点击）；
                翻满 ``LIST_SCROLL_PAGES`` 屏仍未命中则返回 ``None``。
        """
        frame = self.frame.refresh("quest_list")
        seen: List[str] = []
        for page in range(LIST_SCROLL_PAGES + 1):
            entry = frame.find(QUEST_LIST_KEYWORD, LIST_BOX)
            if entry is not None:
                if page:
                    logger.info(f"✅ 第 {page + 1} 屏找到「{QUEST_LIST_KEYWORD}」条目")
                return entry
            # 记下这一屏所有「【…】」标题：下一次失败时能一眼分清
            # 「秘境没刷新出来」与「刷新了但没翻到」，不必再靠人工开模拟器复核。
            seen.extend(it["text"] for it in frame.find_all("【", LIST_BOX))
            if page == LIST_SCROLL_PAGES:
                break
            logger.info(f"📜 任务清单第 {page + 1} 屏没有「{QUEST_LIST_KEYWORD}」，向下翻一屏")
            scroll_list_once()
            frame = self.frame.refresh(f"quest_list_p{page + 1}")
        logger.warning(
            f"📋 清单里一共看到 {len(seen)} 条任务标题（去重后 {len(set(seen))}）：{seen}"
        )
        return None

    def accept_from_list(self) -> bool:
        """打开任务清单，接取第一条含「秘境」的任务。

        Returns:
            bool: 是否接取成功。
        """
        for attempt in range(3):
            self.reset_view()
            logger.info(f"📋 打开任务清单找「{QUEST_LIST_KEYWORD}」（第 {attempt + 1} 次）")

            frame = self.frame.refresh("quest_entry")
            entry_point = self.quest_list_entry_point(frame)
            if entry_point is None:
                # 追踪栏挂满时入口根本不渲染，先自己清出一条再重试（不盲点坐标）
                freed = self.clear_track_for_entry()
                if freed:
                    logger.info(f"🧹 已领掉 {freed} 条已完成追踪任务，入口应已腾出，重定位")
                    frame = self.frame.refresh("quest_entry")
                    entry_point = self.quest_list_entry_point(frame)
            if entry_point is None:
                logger.warning("⚠️ 界面上定位不到「领取任务」入口（追踪栏已占满且无可领条目）")
                return False
            tap(*entry_point, wait=3)

            entry = self.find_quest_in_list()
            if not entry:
                logger.warning(
                    f"⚠️ 任务清单里没找到「{QUEST_LIST_KEYWORD}」条目"
                    f"（已翻 {LIST_SCROLL_PAGES + 1} 屏）"
                )
                continue

            logger.info(f"👆 点击任务条目: {entry['text']!r} @ {entry['center']}")
            tap(*entry["center"], wait=3)
            tap(*DIALOG_ACTION, wait=3)

            frame = self.frame.refresh("quest_accepted")
            if frame.has(QUEST_KEYWORD, TRACK_BOX):
                logger.info("✅ 已接取「秘境」")
                self.reset_view()  # 关掉任务清单面板
                return True
            logger.warning("⚠️ 点了接受任务但追踪栏没出现该任务")

        return False

    def reset_view(self, rounds: int = 2) -> None:
        """把界面拉回野外：点底部「战斗」逐层关掉可能残留的面板。

        Args:
            rounds: 点击次数（面板可能叠了多层）。
        """
        for _ in range(rounds):
            tap(*NAV_BATTLE, wait=1.5)

    def quest_list_entry_point(self, frame: Frame) -> Optional[Tuple[int, int]]:
        """定位「领取任务>>」入口。

        该入口挂在追踪条目下方，会随条目数整体下移：空追踪栏时在 y≈108，
        1 条时 y≈188，3 条时 y≈342（2026-12-07 真机实测），所以不能写死坐标，
        搜索框也要覆盖到下移后的位置（:data:`ENTRY_BOX`）。

        Args:
            frame: 当前帧。

        Returns:
            Optional[Tuple[int, int]]: 入口坐标；定位不到时，**只有追踪栏完全为空**
                才回落到固定坐标，否则返回 ``None``（宁可不点，也不要把追踪栏
                第一条任务当成入口点开）。
        """
        item = frame.find(ENTRY_TEXT, ENTRY_BOX)
        if item:
            return item["center"]
        # 追踪栏只要还挂着任何任务条目，就**不能**用空栏兜底坐标：
        # y≈99 恰好压在第一条追踪条目的中段。2026-11-30 实测追踪栏被 4 条
        # 悬赏（通关5/1次权力高塔…）占满、「领取任务」入口被挤掉，兜底坐标
        # 点开的是「【悬赏】权力高塔」详情弹窗（见当日 quest_list.png），
        # 任务清单根本没打开，却只报「没找到秘境条目」，方向被误导了两个月。
        if frame.find_any(TRACK_ITEM_MARKERS, TRACK_ITEM_BOX):
            logger.warning("⚠️ 左侧追踪栏已被其它任务占满，「领取任务」入口不可见")
            return None
        return ENTRY_QUEST_LIST

    def _claim_tracked_item(self, item: Dict) -> bool:
        """点开一条追踪任务，若已「完成」待领取就领掉它，然后关掉弹窗。

        只认弹窗底部**恰好是**「完成」的按钮；出现「钻石 / 立即完成 / 花费 / 购买」
        之类文案一律不点 —— 宁可少清一条追踪栏，也不能误触付费完成。

        Args:
            item: 追踪条目（OCR 项，含 ``center``）。

        Returns:
            bool: 是否真的领掉了一条（``False`` 表示这条还没完成，或弹窗形态不认识）。
        """
        tap(TRACK_CLICK_X, item["center"][1], wait=2.0)
        detail = self.frame.refresh("track_detail")
        button = detail.find_exact(TRACK_CLAIM_TEXT, DIALOG_BOX)
        spendy = any(kw in detail.region_text(DIALOG_BOX) for kw in TRACK_SPEND_KEYWORDS)
        claimed = False
        if button is not None and not spendy:
            tap(*button["center"], wait=2.5)  # 领奖后弹窗会推进到下一条（按钮变「接受任务」）
            claimed = True
            logger.info(f"🎁 领掉已完成追踪任务: {item['text']!r} @ {item['center']}")
        elif button is not None:
            logger.warning("⚠️ 追踪任务详情里出现付费文案，放弃领取以免误触消费")
        self.reset_view(rounds=2)  # 用底部「战斗」页签关弹窗，绝不用系统返回键
        return claimed

    def clear_track_for_entry(self) -> int:
        """领掉追踪栏里已完成的任务，腾出「领取任务>>」入口的位置。

        2026-12-07 真机实测：追踪栏最多渲染 4 条，挂满后「领取任务>>」**整条不渲染**
        （全屏 OCR 37 条文本里没有它），任务清单因此永远打不开 —— 这是 11-30 与
        12-07 两周失败的直接原因。领掉任意一条后条目上移，入口随即出现在
        (49, 342)（3 条时的位置）。

        Returns:
            int: 实际领掉的条数；``0`` 表示一条都清不掉，调用方应放弃。
        """
        claimed = 0
        tried: set[str] = set()
        for _ in range(TRACK_CLAIM_MAX):
            frame = self.frame.refresh("track_clear")
            if frame.find(ENTRY_TEXT, ENTRY_BOX):
                break
            hits = sorted(
                frame.find_any(TRACK_ITEM_MARKERS, TRACK_ITEM_BOX),
                key=lambda d: d["center"][1],
            )
            target = next((h for h in hits if h["text"] not in tried), None)
            if target is None:
                break
            tried.add(target["text"])
            if self._claim_tracked_item(target):
                claimed += 1
        return claimed

    def claim_and_take_next(self) -> bool:
        """交付已完成的任务，并用弹窗里的「接受任务」接下一层。

        秘境是 14 层连续的史诗链：交付后弹窗**不关闭**，原地换成下一层详情
        （标题「【秘境】起源之地-史诗12」），按钮从「完成」变「接受任务」。

        ⚠️ 旧实现交付后固定回「任务清单」找下一层。2026-12-18 真机复核：
        清单里 15 条任务（悬赏 / 地下城 / 支线）**一条秘境都没有**，秘境链
        只能由这个弹窗推进。所以每周都会在这里断掉，只打 1 层就报
        「没有下一层『秘境』任务了」——这正是「每周都停在同一层」的根因。

        Returns:
            bool: ``True`` 表示已接好下一层可以继续；``False`` 表示本轮结束
                （交付失败、弹窗没给出下一层、或已是最后一层）。
        """
        # 交付前追踪栏上挂的就是「这一场要打的那层」，先以它为准记账，
        # 后面若弹窗标题解析出更准确的数字会被覆盖。
        level_before = self.current_level
        if not self.claim_quest():
            logger.warning("⚠️ 交付任务失败，本轮结束")
            self.stop_reason = "交付任务失败"
            return False
        self.cleared += 1
        self.completed_level = level_before or self.current_level
        logger.info(
            f"✅ 第 {self.completed_level or '?'} 层已交付（本轮累计 {self.cleared} 层，"
            f"当前第 {self.current_level or '?'} 层）"
        )

        # 层数由 claim_quest 从弹窗标题里解析（解析成功时会大于 level_before）。
        # 已经到第 14 层就没有下一层了，直接收工，不必再等一次空弹窗。
        if self.completed_level and self.completed_level >= LEVEL_MAX:
            self.stop_reason = f"已通关第 {LEVEL_MAX} 层，本周秘境全部打完"
            logger.info(f"🏁 {self.stop_reason}")
            return False
        if self.current_level and self.current_level > LEVEL_MAX:
            self.stop_reason = f"层数 {self.current_level} 超出每周 {LEVEL_MAX} 层，停止"
            logger.warning(f"⚠️ {self.stop_reason}")
            return False

        # claim_quest 已经点过「接受任务」；这里确认追踪栏确实挂上了新一层。
        # 弹窗若没给出下一层（周任务已打完 / 界面异常），追踪栏会是空的。
        frame = self.frame.refresh("next_level_check")
        if self.has_quest_in_track(frame):
            logger.info(f"✅ 已接取第 {self.current_level or '?'} 层，继续出击")
            return True

        # 兜底：弹窗可能因延迟没渲染出「接受任务」，再回清单试一次（旧路径仍保留，
        # 若某周游戏改成回清单生成下一层，这里还能救回来）。
        logger.warning("⚠️ 弹窗没给出下一层，回任务清单兜底查找")
        if self.accept_from_list():
            return True

        self.stop_reason = "没有下一层「秘境」任务了"
        logger.info("🏁 已无下一层「秘境」，本轮结束")
        return False

    def claim_quest(self) -> bool:
        """点击金黄感叹号交付任务，并连续处理弹窗（完成 → 接受任务）。

        交付弹窗是**同框换页**的：点「完成」后不关，原地显示下一层并出现
        「接受任务」。所以这里最多连点 ``NEXT_LEVEL_ACCEPT_MAX`` 次，并记下
        标题里解析出的层数，供主循环判断「是否已到第 14 层上限」。

        Returns:
            bool: 是否成功交付。
        """
        point = self.locate_claim_badge()
        if point is None:
            logger.warning("⚠️ 多帧均未找到金黄感叹号，无法交付")
            return False

        x, y = point
        logger.info(f"👆 点击金黄感叹号 ({x}, {y})")
        tap(x, y, wait=3)

        accepted_levels: set[int] = set()
        for _ in range(3):
            frame = self.frame.refresh("claim_dialog")
            self._update_level_from_title(frame)
            button = self._find_dialog_button(frame)
            if not button:
                break
            text, (bx, by) = button
            if text == "接受任务":
                level = self._parse_level(frame)
                # 连点「接受任务」有两重风险：一是弹窗已关、同坐标落到野外面板上；
                # 二是接错任务（这片区域弹窗都是同一个坐标）。所以只有在
                # 「标题仍是秘境、且层数没接过」时才点。
                if not self._is_soul_land_dialog(frame) or level is None:
                    logger.warning("⚠️ 弹窗里的任务不是「秘境」，不点「接受任务」")
                    break
                if level in accepted_levels or len(accepted_levels) >= NEXT_LEVEL_ACCEPT_MAX:
                    logger.info("🛑 弹窗未推进（层数没变），停止连点避免误操作")
                    break
                accepted_levels.add(level)
                self.current_level = level
                logger.info(f"👆 接取第 {level} 层「接受任务」({bx}, {by})")
            else:
                logger.info(f"👆 点击「{text}」({bx}, {by})")
            tap(bx, by, wait=3)

        return True

    def _is_soul_land_dialog(self, frame: Frame) -> bool:
        """当前弹窗是不是「秘境」的详情弹窗。

        秘境弹窗的标题行固定是「【秘境】xx-史诗N」，用它挡住「接错任务」：
        本区域所有任务弹窗的底部按钮都在同一坐标，光看按钮文字分不出来。

        Args:
            frame: 当前帧。

        Returns:
            bool: 标题里同时出现「秘境」与「史诗」时为 ``True``。
        """
        text = frame.region_text(NEXT_LEVEL_TITLE_BOX)
        return QUEST_LIST_KEYWORD in text and QUEST_KEYWORD in text

    def _update_level_from_title(self, frame: Frame) -> None:
        """从弹窗标题里解析当前层数并记下（解析不到就不动）。

        Args:
            frame: 含弹窗的当前帧。

        Returns:
            None
        """
        level = self._parse_level(frame)
        if level:
            self.current_level = level

    def _parse_level(
        self,
        frame: Frame,
        box: Sequence[int] = NEXT_LEVEL_TITLE_BOX,
    ) -> Optional[int]:
        """解析「【秘境】xx-史诗N」/「通关史诗N-xx」里的层数 N。

        标题与追踪条目都常被 OCR 拆行（实测「通关史诗7-聚」+「魂之地」），
        所以对拼接后的整段文本做正则，而不是逐条匹配。

        正则刻意只吃 1~2 位数字：层数上限就是 14。数字后面要求紧跟「-」或
        行尾，避免把「史诗」后面的其它数字（伤害、波次）吞进来。

        Args:
            frame: 当前帧。
            box: ``(x1, y1, x2, y2)`` 限定搜索区域；默认交付弹窗标题行，
                追踪栏调用时传 :data:`TRACK_BOX`。

        Returns:
            Optional[int]: 层数；解析不到返回 ``None``。
        """
        text = frame.region_text(box)
        match = re.search(r"史诗\s*(\d{1,2})(?=\s*[-－—]|\D|$)", text)
        if not match:
            return None
        return int(match.group(1))

    def _find_dialog_button(self, frame: Frame) -> Optional[Tuple[str, Tuple[int, int]]]:
        """在弹窗里找可点的确认按钮（完全匹配，避免点到描述文字）。

        Args:
            frame: 当前帧。

        Returns:
            Optional[Tuple[str, Tuple[int, int]]]: ``(按钮文字, 坐标)``。
        """
        labels = ("完成", "接受任务") + DISMISS_KEYS
        for item in frame.items:
            text = item["text"].strip()
            if item["score"] > 0.85 and item["center"][1] > 700 and text in labels:
                return text, item["center"]
        return None

    def goto_fight(self) -> bool:
        """走到副本并进入战斗。

        链路：任务追踪条目 → 详情「前往」→ 副本详情「前往」→ 战斗。

        Returns:
            bool: 是否成功进入战斗。
        """
        frame = self.frame.refresh("goto_track")
        if not self.has_quest_in_track(frame):
            logger.warning("⚠️ 追踪栏没有「秘境」，先重新接取")
            if not self.accept_from_list():
                return False
            frame = self.frame.refresh("goto_track_retry")

        point = self.track_entry_point(frame)
        logger.info(f"👆 打开任务详情 {point}")
        tap(*point, wait=3)

        frame = self.frame.refresh("task_detail")
        if not (
            frame.find("前往", (300, 800, 460, 960)) or frame.find("接受任务", (300, 800, 460, 960))
        ):
            logger.warning("⚠️ 任务详情弹窗未出现「前往」按钮，重试一次")
            tap(*point, wait=3)
            frame = self.frame.refresh("task_detail_retry")

        logger.info(f"👆 点任务详情「前往」{DIALOG_ACTION}")
        tap(*DIALOG_ACTION, wait=4)

        frame = self.frame.refresh("dungeon_detail")
        if frame.has("地下城等级") or frame.has("高难度秘境"):
            logger.info(f"👆 副本详情页，点「前往」{DUNGEON_GO}")
            tap(*DUNGEON_GO, wait=8)
        else:
            logger.info("已在战斗或直接进入副本")

        return self.wait_fight_start()

    def wait_fight_start(self, timeout: int = 90) -> bool:
        """等战斗界面出现。

        Args:
            timeout: 最长等待秒数。

        Returns:
            bool: 是否已开打。
        """
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            frame = self.frame.refresh("fight_start")
            if frame.has(QUEST_KEYWORD, TOP_BOX):
                logger.info("⚔️ 已进入战斗")
                return True
            if self.is_field(frame):
                time.sleep(5)
                continue
            time.sleep(3)
        logger.warning("⚠️ 未能确认进入战斗")
        return False

    def wait_fight_over(self, timeout: int = 900) -> bool:
        """等战斗结束、回到野外。

        中途若出现结算弹窗（「确定」/「继续」等），顺手点掉。

        Args:
            timeout: 最长等待秒数。

        Returns:
            bool: 是否已回到野外。
        """
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            if time.monotonic() > self.deadline:
                logger.warning("⏰ 硬超时，停止等待战斗")
                return False
            time.sleep(8)
            frame = self.frame.refresh("fight_wait")
            if self.is_field(frame):
                logger.info("🏕️ 已回到野外")
                return True
            button = self._find_dialog_button(frame)
            if button:
                text, (bx, by) = button
                logger.info(f"👆 战斗结算弹窗，点「{text}」({bx}, {by})")
                tap(bx, by, wait=3)
        logger.warning(f"⚠️ {timeout} 秒内未回到野外")
        return False

    # ---------------------------- 探测 ---------------------------- #
    def probe(self) -> None:
        """dry-run：把关键界面的识别结果打出来，不做任何点击。"""
        frame = self.frame.refresh("probe")
        logger.info("—— dry-run 探测 ——")
        logger.info(f"主世界: {self.is_field(frame)}")
        logger.info(f"追踪栏有「{QUEST_KEYWORD}」: {self.has_quest_in_track(frame)}")
        badges = find_yellow_badges(frame.path) if frame.path else []
        logger.info(f"金黄感叹号: {badges}")
        for item in sorted(frame.items, key=lambda d: (d["box"][1], d["box"][0])):
            logger.info(f"  {item['text']!r:36} score={item['score']:.2f} center={item['center']}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    """解析命令行参数。

    Args:
        argv: 参数列表；``None`` 时取 ``sys.argv[1:]``。

    Returns:
        argparse.Namespace: 解析结果。
    """
    parser = argparse.ArgumentParser(description="每周挑战「秘境」自动闯关")
    parser.add_argument("--device", default=DEVICE_DEFAULT, help="模拟器地址")
    parser.add_argument("--config", default="warrior", help="日志上下文里的配置名")
    parser.add_argument("--char", default="战士", help="角色选择页要选的职业")
    parser.add_argument(
        "--max-seconds",
        type=int,
        default=3600,
        help="硬超时秒数，默认 3600（1 小时）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只探测界面，不进战斗")
    parser.add_argument("--skip-start", action="store_true", help="不重启游戏，直接在当前界面开始")
    parser.add_argument("--keep-game", action="store_true", help="结束后不关闭游戏")
    parser.add_argument(
        "--no-start-emulator",
        dest="start_emulator",
        action="store_false",
        help="模拟器离线时不自动拉起（默认会按 emulators.json 的会话命令启动）",
    )
    parser.add_argument(
        "--keep-emulator",
        action="store_true",
        help="结束后不关闭模拟器（默认会关掉本次由脚本自己拉起的实例）",
    )
    parser.add_argument(
        "--image-dir", default=None, help="截图目录（默认 log/weekly_soul_land/<日期>）"
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """脚本入口。

    Args:
        argv: 参数列表。

    Returns:
        int: 退出码。
    """
    args = parse_args(argv)
    attach_file_handler_to_loggers(
        filename="weekly_soul_land.log",
        logger_names=(None, LOGGER_NAME),
    )
    runner = SoulLandRunner(args)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
