#!/usr/bin/env python3
# -*- encoding=utf8 -*-
"""最终入口脚本。

基于 ``emulators.json`` 启动多个副本会话，并在运行期监控每个会话日志：
当某个会话在 3 分钟内无日志更新时，自动重启该会话并重跑命令。
重启时会先终止会话进程树，再重启该会话对应模拟器（仅影响故障会话），
最后重新拉起会话脚本。
当所有会话结束后执行 ``poe stats`` 校验是否全部完成，不通过则重试整轮流程。
"""

import json
import logging
import os
import platform
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from shutil import which
from typing import Any, Optional, Sequence

import dotenv

from emulator_control import (
    EmulatorRestartConfig,
    restart_emulator,
)
from cleanup_cache import cleanup_ocr_sidecars, cleanup_temp_dir
from logger_config import attach_file_handler_to_loggers, setup_logger
from process_utils import run_command
from run_dungeons import filter_pending_configs

SCRIPT_DIR = Path(__file__).parent
IS_WINDOWS = platform.system() == "Windows"
LOG_IDLE_TIMEOUT_SECONDS = 180
MONITOR_POLL_INTERVAL_SECONDS = 5
FLOW_MAX_RETRIES = 5
# 编排器自己的 logger 名。既用于 setup_logger，也用于把文件 handler 挂到它身上 ——
# 具名 logger 的 propagate 被 vibe_logger 关掉了，只挂 root 的话编排日志进不了文件。
ORCHESTRATOR_LOGGER_NAME = "cron_run_all_dungeons"
SESSION_START_GAP_SECONDS = 1
SESSION_MAX_IDLE_RESTARTS = 3
# poe 把「Poe => <任务命令>」这行横幅写到 stderr（成功时也写）。
# 判「stderr 非空就告警」会让每天多出一条内容为空的假 WARNING，故按前缀剔除。
POE_BANNER_PREFIX = "Poe =>"
ADB_COMMAND_TIMEOUT_SECONDS = 15
# OCR 服务就绪等待（容器启动需下载/加载模型，原 30 秒明显不够）
OCR_STARTUP_WAIT_SECONDS = 300
# OCR ``/health`` 单次探测的读超时（秒）。**必须 ≥ AutoStopProxy 自己的冷启动预算**：
# 代理收到首个请求后会把连接挂住直到容器就绪（autostopproxy/main.go：
# waitForPort 最长 30s + waitForHealth 最长 60s = 90s）。客户端先超时就会把
# 「还在冷启动」写成「OCR 健康检查异常: TimeoutError」的 WARNING，并白跑一趟
# docker 诊断分支。实测 2026-10~2027-01 共 92 轮：75 轮探测成功耗时 19.4~30.0s
# （上端被 30s 截断，约四成 ≥28.9s），17 轮（18%）报该 WARNING，且都在随后
# 0.0~2.1s 内「已就绪」、当天副本全通（2027-01-01：25/25、结果码 0）。
# 取 100s 留 10s 余量；真 503 / 真超时仍照原样 WARNING。
OCR_HEALTH_TIMEOUT_SECONDS = 100
# Docker Desktop 冷启动等待（未运行时自动拉起）
DOCKER_DESKTOP_WAIT_SECONDS = 300
DOCKER_POLL_INTERVAL_SECONDS = 5
DOCKER_CONTAINER_NAME = "paddlex"
DOCKER_DESKTOP_EXE = r"C:\Program Files\Docker\Docker\Docker Desktop.exe"
# Docker Desktop 的**主进程**镜像名：用来区分「没启动」与「在跑但引擎无响应」。
# 这两种状态需要完全不同的恢复动作（前者拉起 GUI，后者只能重启引擎）——
# 2026-11-11 06:05 就是把它俩混为一谈：进程 10-30 起一直在跑，代码却反复
# Popen 一个已在运行的 GUI（空操作），白等 300 秒后中止整轮。
DOCKER_DESKTOP_PROCESS_NAME = "Docker Desktop.exe"
# `docker desktop restart` 是官方 CLI（4.95 起随 Desktop 提供），比杀进程更安全。
DOCKER_RESTART_TIMEOUT_SECONDS = 120
# 诊断类命令（`docker desktop status` / `wsl --version`）只需快速返回。
DOCKER_DIAGNOSTIC_TIMEOUT_SECONDS = 20
# 编排器内部的子进程调用一律走 ``process_utils.run_command``（临时文件收输出，
# 免疫「孙进程持管道 → 调用方永久挂死」）。这里给每条命令一个**有界**超时：
# 编排器自己**没有看门狗**（看门狗只监控会话日志），一旦挂死只能等计划任务的
# 72 小时上限。2026-10-25 实测 ``docker info`` 在 Docker Desktop 冷启动时
# 烧满 20 秒才返回，正是这条路径。
POE_STATS_TIMEOUT_SECONDS = 180
DOCKER_INFO_TIMEOUT_SECONDS = 20
DOCKER_INSPECT_TIMEOUT_SECONDS = 30
OCR_START_SCRIPT_TIMEOUT_SECONDS = 300
# tmux 是 Linux/macOS 的会话载体（Windows 走 PowerShell 窗口）。tmux 客户端会连
# 常驻的 tmux server，「派生常驻孙进程」正是管道死锁的成因，故同样走 run_command。
TMUX_COMMAND_TIMEOUT_SECONDS = 15
# 自定义关闭命令通常是 `python scripts/bluestack-tool.py stop --id N`，内部还会调 adb。
EMULATOR_SHUTDOWN_TIMEOUT_SECONDS = 60

if not IS_WINDOWS:
    os.environ["PATH"] = f"/opt/homebrew/bin:{os.environ.get('PATH', '')}"

dotenv.load_dotenv()


@dataclass
class SessionTask:
    """单个副本会话配置。

    Attributes:
        name: 会话名称。
        emulator: 模拟器地址。
        logfile: 会话日志文件路径。
        configs: 会话原始配置列表。
        cmd: 启动会话执行的命令行。
        emulator_shutdown_cmd: 自定义模拟器关闭命令（可选）。
        emulator_start_cmd: 自定义模拟器启动命令（可选）。
        mumu_vm_index: MuMu 单实例索引（可选）。
        mumu_manager_path: MuMuManager 路径（可选）。
    """

    name: str
    emulator: str
    logfile: Path
    configs: list[str]
    cmd: str
    emulator_shutdown_cmd: Optional[str] = None
    emulator_start_cmd: Optional[str] = None
    mumu_vm_index: Optional[str] = None
    mumu_manager_path: Optional[str] = None


@dataclass
class SessionRuntime:
    """单个会话的运行态。

    Attributes:
        task: 会话配置。
        process: Windows 下对应的 PowerShell 进程句柄。
        last_log_signature: 最近一次日志签名，格式为 ``(mtime, size)``。
        last_activity_ts: 最近一次日志活跃时间戳。
        restart_count: 当前会话累计重启次数。
        finished_exit_code: 会话最终退出码，未结束时为 ``None``。
    """

    task: SessionTask
    process: Optional[subprocess.Popen[str]] = None
    last_log_signature: tuple[float, int] = (0.0, 0)
    last_activity_ts: float = field(default_factory=time.time)
    restart_count: int = 0
    finished_exit_code: Optional[int] = None


def ensure_log_dir() -> None:
    """确保日志目录存在。

    Returns:
        None
    """
    log_dir = SCRIPT_DIR / "log"
    log_dir.mkdir(parents=True, exist_ok=True)


#: 计划任务把控制台输出重定向到这个固定文件（见 archive_console_log）
CONSOLE_LOG_NAME = "cron_console.log"


def archive_console_log() -> Optional[Path]:
    """把上一次运行留下的控制台日志按日期归档。

    计划任务的动作是 ``cmd /c uv run cron_run_all_dungeons.py >> log\\cron_console.log 2>&1``。
    重定向是为了兜住**日志系统初始化之前**的崩溃（``uv`` 缺失、import 期报错），
    这类故障本来会彻底静默。cmd 无法按天生成文件名，所以在脚本启动时归档：

    - ``log/cron_console.log`` 的修改日期不是今天 → 重命名为
      ``log/cron_console_<那天>.log``，保留历史；
    - 当天已经跑过一次（mtime 是今天）→ 不动，继续追加。

    Returns:
        Optional[Path]: 归档后的文件路径；无需归档或失败时返回 ``None``。
    """
    console_log = SCRIPT_DIR / "log" / CONSOLE_LOG_NAME
    if not console_log.exists():
        return None

    try:
        mtime_day = datetime.fromtimestamp(console_log.stat().st_mtime).date()
        today = datetime.now().date()
        if mtime_day >= today:
            return None

        archived = SCRIPT_DIR / "log" / f"cron_console_{mtime_day:%Y-%m-%d}.log"
        if archived.exists():
            # 同一天归档过（例如当天手动跑过一次又崩了）→ 追加而不是覆盖
            with open(archived, "ab") as dst, open(console_log, "rb") as src:
                dst.write(src.read())
            console_log.unlink()
        else:
            console_log.rename(archived)
        return archived
    except Exception as exc:  # 归档失败不能影响本次运行
        logging.getLogger(__name__).warning(f"⚠️ 归档控制台日志失败（已忽略）: {exc}")
        return None


def attach_cron_file_logger(level: str = "INFO") -> Optional[Path]:
    """给编排器挂一个**日期化**的文件日志，保证编排过程可回溯。

    背景（2026-09-21）：计划任务 ``RunDungeons`` 实际执行的是
    ``cmd /c uv run E:\\Projects\\miniwowbot\\cron_run_all_dungeons.py``，
    **没有任何输出重定向**。于是编排器自己的日志（整轮重试、每轮耗时、
    汇总通知的发送）只进控制台，进程一结束就没了 ——
    大王收到重复推送时，磁盘上找不到任何能解释「为什么重试了 5 轮」的记录。

    这里让脚本**自己**落盘，不依赖谁来启动它：

    - 文件：``log/cron_YYYY-MM-DD.log``（按天切分，便于归档）；
    - 挂到 **root logger**，这样编排器 import 到的其它模块日志也会一并落盘；
    - 同时挂到编排器自己那个**具名 logger**（``ORCHESTRATOR_LOGGER_NAME``）——
      ``setup_logger`` 会把具名 logger 的 ``propagate`` 关掉，只挂 root 的话
      编排器自身的日志（整轮重试、每轮耗时、汇总推送）依旧进不了文件；
    - 已有的同名 handler 不会重复添加。

    Args:
        level: 文件日志级别。

    Returns:
        Optional[Path]: 日志文件路径；挂载失败返回 ``None``。
    """
    ensure_log_dir()
    try:
        filename = f"cron_{datetime.now():%Y-%m-%d}.log"
        # root 收子模块日志（config_loader / dungeon_db …）；
        # 具名 logger 收编排器自己的日志（整轮重试、每轮耗时、汇总推送）。
        # 两者 propagate 链互不相通（setup_logger 会关掉具名 logger 的 propagate），
        # 必须分别挂载，否则编排日志又一次只进控制台。
        path = attach_file_handler_to_loggers(
            filename=filename,
            log_dir=str(SCRIPT_DIR / "log"),
            level=level,
            logger_names=(None, ORCHESTRATOR_LOGGER_NAME),
        )
        # 控制台之外也保证能看到这条「日志已落盘」的线索
        logging.getLogger(__name__).info(f"🗂️ 编排器日志落盘: {path}")
        return Path(path)
    except Exception as exc:  # 日志挂载失败不能阻断主流程
        logging.getLogger(__name__).warning(f"⚠️ 挂载编排器文件日志失败（已忽略）: {exc}")
        return None


def build_cmd_for_configs(
    session: str, emulator: str, logfile: Path, configs: Sequence[str]
) -> str:
    """构建运行配置列表的命令（通过 uv 调用 Python 入口）。

    Args:
        session: 会话名称。
        emulator: 模拟器地址。
        logfile: 输出日志文件路径。
        configs: 需要运行的配置列表。

    Returns:
        拼接好的命令字符串。
    """
    from shlex import quote

    script_path = str(SCRIPT_DIR / "run_dungeons.py")
    parts = [
        "uv",
        "run",
        quote(script_path),
        "--emulator",
        quote(emulator),
        "--logfile",
        quote(str(logfile)),
    ]
    parts += ["--session", quote(session)]
    for cfg in configs:
        parts += ["--config", quote(cfg)]
    return " ".join(parts)


def load_sessions_from_json(config_path: Path) -> Optional[list[dict[str, Any]]]:
    """加载 JSON 会话配置。

    Args:
        config_path: 会话配置文件路径。

    Returns:
        会话配置字典列表；当文件不存在或格式无效时返回 ``None``。
    """
    try:
        if not config_path.exists():
            return None
        data = json.loads(config_path.read_text(encoding="utf-8"))
        sessions = data.get("sessions") if isinstance(data, dict) else data
        if not isinstance(sessions, list):
            return None
        return sessions
    except Exception:
        return None


def parse_session_tasks(
    sessions: Sequence[dict[str, Any]], logger: logging.Logger
) -> list[SessionTask]:
    """把原始配置解析为可执行会话任务。

    Args:
        sessions: JSON 中读取到的会话配置。
        logger: 日志对象。

    Returns:
        解析后可执行的会话任务列表。
    """
    tasks: list[SessionTask] = []
    for idx, sess in enumerate(sessions, start=1):
        name = str(sess.get("name", f"dungeon_{idx}")).strip()
        emulator = str(sess.get("emulator", "")).strip()
        configs = sess.get("configs")
        logfile = Path(sess.get("log") or (SCRIPT_DIR / "log" / f"autodungeon_{name}.log"))
        emulator_shutdown_cmd = str(sess.get("emulator_shutdown_cmd", "")).strip() or None
        emulator_start_cmd = str(sess.get("emulator_start_cmd", "")).strip() or None
        mumu_vm_index = str(sess.get("mumu_vm_index", "")).strip() or None
        mumu_manager_path = str(sess.get("mumu_manager_path", "")).strip() or None

        if not emulator:
            logger.error(f"❌ 会话 {name} 未提供 emulator，已跳过")
            continue

        if not isinstance(configs, list) or len(configs) == 0:
            logger.error(f"❌ 会话 {name} 未提供有效的 configs 列表，已跳过")
            continue

        normalized_configs = [str(item).strip() for item in configs if str(item).strip()]
        details = ", ".join(normalized_configs)
        logger.info(f"🔧 {name}: 配置[{details}] @ {emulator}")
        cmd = build_cmd_for_configs(name, emulator, logfile, normalized_configs)
        logger.info(f"🖥️  启动命令行: {cmd}")
        tasks.append(
            SessionTask(
                name=name,
                emulator=emulator,
                logfile=logfile,
                configs=normalized_configs,
                cmd=cmd,
                emulator_shutdown_cmd=emulator_shutdown_cmd,
                emulator_start_cmd=emulator_start_cmd,
                mumu_vm_index=mumu_vm_index,
                mumu_manager_path=mumu_manager_path,
            )
        )

    return tasks


def filter_pending_session_tasks(
    tasks: Sequence[SessionTask], logger: logging.Logger
) -> list[SessionTask]:
    """过滤出仍需启动的会话任务。

    Args:
        tasks: 原始会话任务列表。
        logger: 日志对象。

    Returns:
        只包含仍有待执行配置的会话任务列表。
    """
    pending_tasks: list[SessionTask] = []
    for task in tasks:
        pending_configs = filter_pending_configs(task.configs, logger)
        if not pending_configs:
            logger.info(f"✅ 会话 {task.name} 当日任务已完成，跳过启动")
            continue

        if pending_configs != task.configs:
            logger.info(f"📋 会话 {task.name} 过滤后剩余配置: {', '.join(pending_configs)}")

        pending_tasks.append(
            SessionTask(
                name=task.name,
                emulator=task.emulator,
                logfile=task.logfile,
                configs=pending_configs,
                cmd=build_cmd_for_configs(
                    task.name,
                    task.emulator,
                    task.logfile,
                    pending_configs,
                ),
                emulator_shutdown_cmd=task.emulator_shutdown_cmd,
                emulator_start_cmd=task.emulator_start_cmd,
                mumu_vm_index=task.mumu_vm_index,
                mumu_manager_path=task.mumu_manager_path,
            )
        )

    return pending_tasks


def launch_tmux(session: str, cmd: str, logger: logging.Logger) -> bool:
    """启动 tmux 会话执行指定命令。

    Args:
        session: tmux 会话名称。
        cmd: 需要执行的命令。
        logger: 日志对象。

    Returns:
        是否启动成功。
    """
    try:
        has = run_command(
            ["tmux", "has-session", "-t", session], timeout=TMUX_COMMAND_TIMEOUT_SECONDS
        )
        if has.returncode == 0:
            run_command(
                ["tmux", "kill-session", "-t", session], timeout=TMUX_COMMAND_TIMEOUT_SECONDS
            )
        result = run_command(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                session,
                "-c",
                str(SCRIPT_DIR),
                cmd,
            ],
            timeout=TMUX_COMMAND_TIMEOUT_SECONDS,
        )
        if result.returncode == 0:
            logger.info(f"🧰 tmux 会话已启动: {session}")
            return True
        logger.error(f"❌ 启动 tmux 失败: {result.stderr_text()}")
    except Exception as exc:
        logger.error(f"❌ tmux 异常: {exc}")
    return False


def kill_tmux_session(session: str, logger: logging.Logger) -> None:
    """停止 tmux 会话。

    Args:
        session: tmux 会话名称。
        logger: 日志对象。

    Returns:
        None
    """
    try:
        run_command(["tmux", "kill-session", "-t", session], timeout=TMUX_COMMAND_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning(f"⚠️ 停止 tmux 会话 {session} 失败: {exc}")


def is_tmux_session_alive(session: str) -> bool:
    """检查 tmux 会话是否存活。

    Args:
        session: tmux 会话名称。

    Returns:
        会话是否存在。
    """
    result = run_command(
        ["tmux", "has-session", "-t", session], timeout=TMUX_COMMAND_TIMEOUT_SECONDS
    )
    return result.returncode == 0


def launch_powershell(
    session: str,
    cmd: str,
    logger: logging.Logger,
    extra_env: Optional[dict] = None,
) -> Optional[subprocess.Popen[str]]:
    """在 Windows 上启动一个新的 PowerShell 窗口执行命令。

    Args:
        session: 窗口标题（会话名）。
        cmd: 需要执行的命令。
        logger: 日志对象。
        extra_env: 需要在子会话内生效的环境变量（例如每个会话自己的
            ``EMULATOR_START_CMD``，必须包含实例号，否则两个会话会去启动同一台实例）。

    Returns:
        成功时返回进程句柄，失败时返回 ``None``。
    """
    try:
        env_prefix = ""
        if extra_env:
            for key, value in extra_env.items():
                if value is None or str(value).strip() == "":
                    continue
                safe_value = str(value).replace("'", "''")
                env_prefix += f"$env:{key} = '{safe_value}'; "

        full_cmd = (
            f"$Host.UI.RawUI.WindowTitle = '{session}'; "
            f"Set-Location '{SCRIPT_DIR}'; "
            f"{env_prefix}"
            f"{cmd}"
        )
        if env_prefix:
            logger.info(f"🧩 会话 {session} 注入环境变量: {extra_env}")
        process = subprocess.Popen(
            ["pwsh", "-Command", full_cmd],
            creationflags=subprocess.CREATE_NEW_CONSOLE if IS_WINDOWS else 0,
            text=True,
        )
        logger.info(f"🧰 PowerShell 窗口已启动: {session} (pid={process.pid})")
        return process
    except Exception as exc:
        logger.error(f"❌ 启动 PowerShell 失败: {exc}")
        return None


def stop_powershell(
    process: Optional[subprocess.Popen[str]], session: str, logger: logging.Logger
) -> None:
    """停止 PowerShell 进程。

    Args:
        process: 进程句柄。
        session: 会话名称。
        logger: 日志对象。

    Returns:
        None
    """
    if process is None:
        return
    try:
        if IS_WINDOWS and process.pid:
            # Windows 下优先使用 taskkill，确保子进程树（uv/python）一并终止。
            result = run_command(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                timeout=ADB_COMMAND_TIMEOUT_SECONDS,
            )
            if result.returncode == 0:
                logger.info(f"🧹 会话 {session} 进程树已终止 (pid={process.pid})")
                return

        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
            return
    except Exception as exc:
        logger.warning(f"⚠️ 停止会话 {session} 异常: {exc}")

    try:
        if process.poll() is None:
            logger.warning(f"⚠️ 会话 {session} 终止超时，执行 kill")
            process.kill()
    except Exception as exc:
        logger.warning(f"⚠️ 强制 kill 会话 {session} 异常: {exc}")


def stop_session(runtime: SessionRuntime, logger: logging.Logger) -> None:
    """停止一个会话的宿主 shell/tmux。

    Args:
        runtime: 会话运行态对象。
        logger: 日志对象。

    Returns:
        None
    """
    if IS_WINDOWS:
        stop_powershell(runtime.process, runtime.task.name, logger)
    else:
        kill_tmux_session(runtime.task.name, logger)


def _resolve_adb_path() -> str:
    """解析当前环境可用的 ADB 可执行文件路径。

    Returns:
        ADB 可执行文件绝对路径，未找到时返回 ``adb``。
    """
    adb_name = "adb.exe" if IS_WINDOWS else "adb"
    return which(adb_name) or "adb"


def stop_emulator(task: SessionTask, logger: logging.Logger) -> None:
    """尝试停止指定模拟器实例。

    优先执行任务自定义的 ``emulator_shutdown_cmd``。
    如果不提供自定义命令，则执行 ``adb -s <emulator> emu kill``，
    随后执行 ``adb disconnect <emulator>`` 作为兜底。

    Args:
        task: 会话任务对象。
        logger: 日志对象。

    Returns:
        None
    """
    emulator = task.emulator
    if not emulator:
        return

    # 1. 尝试自定义关闭命令
    if task.emulator_shutdown_cmd:
        logger.info(f"🛑 执行自定义关闭命令: {task.emulator_shutdown_cmd}")
        try:
            result = run_command(
                task.emulator_shutdown_cmd,
                timeout=EMULATOR_SHUTDOWN_TIMEOUT_SECONDS,
                shell=True,
            )
            stdout = result.stdout_text().strip()
            stderr = result.stderr_text().strip()
            if result.timed_out:
                logger.warning(
                    f"⚠️ 自定义关闭命令超时（>{EMULATOR_SHUTDOWN_TIMEOUT_SECONDS}s），"
                    "转用 ADB 兜底"
                )
            elif result.returncode == 0:
                logger.info(f"✅ 自定义关闭命令成功: {stdout or 'OK'}")
                return
            else:
                logger.warning(
                    f"⚠️ 自定义关闭命令失败 (exit={result.returncode}): " f"{stderr or stdout}"
                )
        except Exception as exc:
            logger.warning(f"⚠️ 执行自定义关闭命令异常: {exc}")

    # 2. ADB 兜底
    adb_path = _resolve_adb_path()
    commands = [
        ([adb_path, "-s", emulator, "emu", "kill"], "emu kill"),
        ([adb_path, "disconnect", emulator], "disconnect"),
    ]

    for cmd, action_name in commands:
        try:
            result = run_command(cmd, timeout=ADB_COMMAND_TIMEOUT_SECONDS)
            output = result.stdout_text().strip()
            error = result.stderr_text().strip()
            if result.timed_out:
                logger.warning(
                    f"⚠️ 模拟器 {emulator} {action_name} 超时（>{ADB_COMMAND_TIMEOUT_SECONDS}s）"
                )
            elif result.returncode == 0:
                message = output or "OK"
                logger.info(f"🛑 模拟器 {emulator} {action_name} 成功: {message}")
            else:
                detail = error or output or f"exit={result.returncode}"
                logger.warning(f"⚠️ 模拟器 {emulator} {action_name} 失败: {detail}")
        except FileNotFoundError:
            logger.error("❌ 未找到 adb 命令，无法执行模拟器停止")
            return
        except Exception as exc:
            logger.warning(f"⚠️ 模拟器 {emulator} {action_name} 异常: {exc}")


def recover_failed_runtime(runtime: SessionRuntime, reason: str, logger: logging.Logger) -> None:
    """处理单个会话故障并执行恢复清理。

    Args:
        runtime: 会话运行态对象。
        reason: 故障原因说明。
        logger: 日志对象。

    Returns:
        None
    """
    logger.error(
        f"❌ 会话 {runtime.task.name} 发生故障（{reason}），" "将关闭子 shell 与对应模拟器"
    )
    stop_session(runtime, logger)
    stop_emulator(runtime.task, logger)
    runtime.finished_exit_code = 1


def stop_other_alive_sessions(
    runtimes: Sequence[SessionRuntime],
    failed_runtime: SessionRuntime,
    logger: logging.Logger,
) -> None:
    """在某会话故障后停止其余仍运行的会话，准备整轮重启。

    Args:
        runtimes: 会话运行态列表。
        failed_runtime: 已故障的会话。
        logger: 日志对象。

    Returns:
        None
    """
    for runtime in runtimes:
        if runtime is failed_runtime:
            continue
        if is_session_alive(runtime):
            logger.warning(f"⚠️ 停止会话 {runtime.task.name}，准备重启整轮流程")
            stop_session(runtime, logger)
            # 同时尝试关闭对应模拟器，避免僵尸进程
            stop_emulator(runtime.task, logger)
            if runtime.finished_exit_code is None:
                runtime.finished_exit_code = 1


def read_log_signature(logfile: Path) -> tuple[float, int]:
    """读取日志签名（修改时间+大小）。

    Args:
        logfile: 日志文件路径。

    Returns:
        二元组 ``(mtime, size)``；文件不存在时返回 ``(0.0, 0)``。
    """
    try:
        stat_result = logfile.stat()
    except OSError:
        return (0.0, 0)
    return (stat_result.st_mtime, stat_result.st_size)


def start_session(runtime: SessionRuntime, logger: logging.Logger) -> bool:
    """启动一个会话任务。

    Args:
        runtime: 会话运行态对象。
        logger: 日志对象。

    Returns:
        是否启动成功。
    """
    runtime.task.logfile.parent.mkdir(parents=True, exist_ok=True)
    runtime.task.logfile.touch(exist_ok=True)
    runtime.finished_exit_code = None

    if IS_WINDOWS:
        session_env = {}
        if runtime.task.emulator_start_cmd:
            # 每个会话用自己实例的启动命令，避免两个会话抢同一台实例；
            # .env 里的 EMULATOR_START_CMD 不含实例号，会被这里覆盖。
            session_env["EMULATOR_START_CMD"] = runtime.task.emulator_start_cmd
        process = launch_powershell(
            runtime.task.name, runtime.task.cmd, logger, extra_env=session_env
        )
        if process is None:
            return False
        runtime.process = process
    else:
        if not launch_tmux(runtime.task.name, runtime.task.cmd, logger):
            return False
        runtime.process = None

    runtime.last_log_signature = read_log_signature(runtime.task.logfile)
    runtime.last_activity_ts = time.time()
    return True


def restart_session(runtime: SessionRuntime, logger: logging.Logger) -> bool:
    """重启一个运行中的会话。

    Args:
        runtime: 会话运行态对象。
        logger: 日志对象。

    Returns:
        是否重启成功。
    """
    if runtime.restart_count >= SESSION_MAX_IDLE_RESTARTS:
        logger.error(
            f"❌ 会话 {runtime.task.name} 日志停滞重启次数已达上限 "
            f"({SESSION_MAX_IDLE_RESTARTS})"
        )
        return False

    runtime.restart_count += 1
    logger.warning(
        f"⚠️ 会话 {runtime.task.name} 连续 {LOG_IDLE_TIMEOUT_SECONDS} 秒无日志更新，"
        f"准备重启（第 {runtime.restart_count} 次）"
    )

    stop_session(runtime, logger)
    stop_emulator(runtime.task, logger)

    runtime.process = None
    emulator_restart_ok = restart_emulator(
        EmulatorRestartConfig(
            emulator=runtime.task.emulator,
            shutdown_cmd=runtime.task.emulator_shutdown_cmd,
            start_cmd=runtime.task.emulator_start_cmd,
            mumu_vm_index=runtime.task.mumu_vm_index,
            mumu_manager_path=runtime.task.mumu_manager_path,
        ),
        logger,
    )
    if not emulator_restart_ok:
        logger.warning(f"⚠️ 会话 {runtime.task.name} 模拟器重启未完全成功，" "继续尝试重启脚本进程")

    return start_session(runtime, logger)


def is_session_alive(runtime: SessionRuntime) -> bool:
    """判断会话是否仍在运行。

    Args:
        runtime: 会话运行态对象。

    Returns:
        会话是否运行中。
    """
    if IS_WINDOWS:
        if runtime.process is None:
            return False
        return runtime.process.poll() is None
    return is_tmux_session_alive(runtime.task.name)


def get_session_exit_code(runtime: SessionRuntime) -> int:
    """获取会话退出码。

    Args:
        runtime: 会话运行态对象。

    Returns:
        会话退出码，无法获取时返回 ``1``。
    """
    if IS_WINDOWS:
        if runtime.process is None:
            return 1
        return_code = runtime.process.poll()
        if return_code is None:
            return 1
        return return_code
    return 0


def monitor_sessions(runtimes: Sequence[SessionRuntime], logger: logging.Logger) -> bool:
    """监控所有会话，发现异常时终止本轮并交由上层重启。

    Args:
        runtimes: 会话运行态列表。
        logger: 日志对象。

    Returns:
        全部会话正常结束返回 ``True``；出现会话故障返回 ``False``。
    """
    logger.info("👀 进入会话监控循环，等待所有 shell 窗口结束...")
    while True:
        alive_count = 0
        now_ts = time.time()

        for runtime in runtimes:
            if is_session_alive(runtime):
                alive_count += 1
                current_signature = read_log_signature(runtime.task.logfile)
                if current_signature != runtime.last_log_signature:
                    runtime.last_log_signature = current_signature
                    runtime.last_activity_ts = now_ts
                elif now_ts - runtime.last_activity_ts >= LOG_IDLE_TIMEOUT_SECONDS:
                    if not restart_session(runtime, logger):
                        recover_failed_runtime(runtime, "日志停滞且重启失败", logger)
                        stop_other_alive_sessions(runtimes, runtime, logger)
                        return False
            else:
                if runtime.finished_exit_code is None:
                    runtime.finished_exit_code = get_session_exit_code(runtime)
                    logger.info(
                        f"🏁 会话 {runtime.task.name} 已结束，"
                        f"exit code={runtime.finished_exit_code}"
                    )
                    if runtime.finished_exit_code != 0:
                        recover_failed_runtime(runtime, "子 shell 非 0 退出", logger)
                        stop_other_alive_sessions(runtimes, runtime, logger)
                        return False
                    else:
                        # 成功结束，关闭模拟器
                        logger.info(f"✅ 会话 {runtime.task.name} 成功完成，正在关闭对应模拟器...")
                        stop_emulator(runtime.task, logger)

        if alive_count == 0:
            logger.info("✅ 所有 shell 窗口均已结束")
            return True

        time.sleep(MONITOR_POLL_INTERVAL_SECONDS)


def filter_poe_banner(stderr_text: str) -> str:
    """剔除 poe 写在 stderr 上的任务横幅，只留下真正的错误信息。

    ``poe`` 每次执行都会把 ``Poe => uv run check_progress.py`` 这行横幅写到
    **stderr**（成功时也写），所以只要判「stderr 非空就告警」，就会**每天**多出一条
    内容为空的假 WARNING（2026-10-20 体检发现，10-10~10-19 每天 1 条，10-15 跑 5 轮
    误报 6 条）。假告警会让真故障淹没在噪声里，因此这里按行剔除横幅与被它带出来的空行。

    Args:
        stderr_text: 子进程 stderr 解码后的文本。

    Returns:
        去掉 ``Poe =>`` 横幅行后的文本；没有剩余内容时返回空字符串。
    """
    kept_lines = [
        line for line in stderr_text.splitlines() if not line.strip().startswith(POE_BANNER_PREFIX)
    ]
    return "\n".join(line for line in kept_lines if line.strip()).strip()


def run_poe_stats(logger: logging.Logger) -> bool:
    """执行 ``poe stats`` 并校验退出码。

    Args:
        logger: 日志对象。

    Returns:
        当退出码为 0 时返回 ``True``，否则返回 ``False``。
    """
    logger.info("📊 执行 `poe stats` 校验副本是否全部完成...")
    try:
        result = run_command(
            ["poe", "stats"],
            timeout=POE_STATS_TIMEOUT_SECONDS,
            cwd=str(SCRIPT_DIR),
        )
    except Exception as exc:
        logger.error(f"❌ 执行 `poe stats` 异常: {exc}")
        return False

    if result.timed_out:
        # 超时等于「不知道打完没有」。既不能判成功（会让编排器收尾后重试都没做），
        # 也不能把进程树留在后台 —— run_command 已经 taskkill /T 了。
        logger.error(f"❌ `poe stats` 超时（>{POE_STATS_TIMEOUT_SECONDS}s），无法判定副本完成情况")
        return False

    stdout_text = result.stdout_text()
    stderr_text = result.stderr_text()
    # poe 的 `Poe => ...` 横幅也走 stderr，必须剔除后再判「有没有真错误」
    stderr_detail = filter_poe_banner(stderr_text)

    if stdout_text.strip():
        logger.info(f"`poe stats` 输出:\n{stdout_text.strip()}")
    if stderr_detail:
        logger.warning(f"`poe stats` 错误输出:\n{stderr_detail}")
    elif stderr_text.strip():
        logger.debug("`poe stats` stderr 只有 poe 自身横幅，按正常输出处理")

    if result.returncode == 0:
        logger.info("✅ `poe stats` 返回 0，判定全部完成")
        return True

    logger.warning(f"⚠️ `poe stats` 返回 {result.returncode}，存在未完成副本")
    return False


def check_ocr_health(logger: logging.Logger) -> bool:
    """检查 OCR 服务健康状态。

    该请求本身就会触发 AutoStopProxy 按需拉起容器，代理会把连接挂到容器就绪为止
    （最长 90s），因此读超时取 :data:`OCR_HEALTH_TIMEOUT_SECONDS`（100s），
    不能为了「快点失败」而压到代理预算之下 —— 那只会把冷启动误报成异常。

    Args:
        logger: 日志对象；失败原因会记在这里（早期实现直接 ``pass``，
        导致 OCR 不可用时磁盘上没有任何线索）。

    Returns:
        OCR 服务是否健康。
    """
    url = os.getenv("OCR_HEALTH_URL", "http://localhost:8081/health")
    try:
        with urllib.request.urlopen(url, timeout=OCR_HEALTH_TIMEOUT_SECONDS) as response:
            if response.status == 200:
                return True
            logger.warning(f"⚠️ OCR 健康检查返回 HTTP {response.status}: {url}")
    except Exception as exc:
        logger.warning(f"⚠️ OCR 健康检查异常: {type(exc).__name__}: {exc} (url={url})")
    return False


def is_docker_daemon_ready() -> bool:
    """检查 Docker 守护进程是否可用。

    走 :func:`process_utils.run_command`（不用管道），超时以 ``timed_out`` 表达，
    不向调用方抛异常、也不会被 docker CLI 派生的孙进程拖住。

    Returns:
        守护进程可用返回 ``True``。
    """
    try:
        result = run_command(["docker", "info"], timeout=DOCKER_INFO_TIMEOUT_SECONDS)
    except Exception as exc:
        logging.getLogger(__name__).warning(f"⚠️ docker info 执行异常: {type(exc).__name__}: {exc}")
        return False

    if result.timed_out:
        logging.getLogger(__name__).warning(
            f"⚠️ docker info 超时（>{DOCKER_INFO_TIMEOUT_SECONDS}s），判定守护进程未就绪"
        )
        return False

    if result.returncode != 0:
        logging.getLogger(__name__).warning(
            f"⚠️ docker info 返回码 {result.returncode}，守护进程未就绪"
        )
    return result.returncode == 0


def docker_desktop_process_running() -> bool:
    """检查 Docker Desktop 主进程是否已在运行。

    只回答「进程在不在」，不回答「引擎好不好用」—— 这两件事必须分开判断：
    进程在跑但引擎无响应时，再 ``Popen`` 一次 GUI 是**空操作**。

    Returns:
        检测到 ``Docker Desktop.exe`` 返回 ``True``；否则（含检测失败）``False``。
    """
    try:
        result = run_command(
            ["tasklist", "/FI", f"IMAGENAME eq {DOCKER_DESKTOP_PROCESS_NAME}", "/NH"],
            timeout=DOCKER_DIAGNOSTIC_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning(
            f"⚠️ 查询 Docker Desktop 进程异常: {type(exc).__name__}: {exc}"
        )
        return False

    if result.timed_out or result.returncode != 0:
        return False
    return DOCKER_DESKTOP_PROCESS_NAME.lower() in result.stdout_text().lower()


def restart_docker_engine(logger: logging.Logger) -> bool:
    """用官方 CLI 重启 Docker Desktop（进程在跑但引擎无响应时使用）。

    比 ``taskkill`` 安全：由 Desktop 自己按序停引擎、重启后端与 WSL 发行版。
    命令本身有超时，失败只记日志、不抛异常 —— 调用方仍会继续轮询判定。

    Args:
        logger: 日志对象。

    Returns:
        命令被成功受理（返回码 0）时 ``True``。
    """
    try:
        result = run_command(
            ["docker", "desktop", "restart"], timeout=DOCKER_RESTART_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.error(f"❌ 重启 Docker Desktop 异常: {type(exc).__name__}: {exc}")
        return False

    if result.timed_out:
        logger.error(f"❌ `docker desktop restart` 超时（>{DOCKER_RESTART_TIMEOUT_SECONDS}s）")
        return False
    if result.returncode != 0:
        logger.error(
            f"❌ `docker desktop restart` 失败 (Exit {result.returncode}): "
            f"{result.stderr_text().strip()[:400]}"
        )
        return False

    logger.info("✅ 已下发 `docker desktop restart`")
    return True


def log_docker_diagnostics(logger: logging.Logger) -> None:
    """落一条 Docker/WSL 侧的诊断快照，供下次直接定位（永不抛异常）。

    2026-11-11 那次中止只留下「docker info 超时」13 条，真正的原因
    （``wsl.exe --version`` 失败导致引擎 ``starting -> stopping``）藏在
    Docker Desktop 自己的日志里，事后才翻出来。把这两条命令的结果直接记进
    编排日志，下次一眼可见。

    Args:
        logger: 日志对象。
    """
    probes = (
        ("docker desktop status", ["docker", "desktop", "status"]),
        ("wsl --version", ["wsl", "--version"]),
    )
    for label, cmd in probes:
        try:
            result = run_command(cmd, timeout=DOCKER_DIAGNOSTIC_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.warning(f"⚠️ 诊断 {label} 执行异常: {type(exc).__name__}: {exc}")
            continue
        if result.timed_out:
            logger.warning(f"⚠️ 诊断 {label}: 超时（>{DOCKER_DIAGNOSTIC_TIMEOUT_SECONDS}s）")
            continue
        detail = " ".join(result.stdout_text().split())[:400]
        logger.warning(f"⚠️ 诊断 {label}: rc={result.returncode} {detail}")


def ensure_docker_daemon(logger: logging.Logger) -> bool:
    """确保 Docker 守护进程可用，按状态选择恢复动作。

    两种「不可用」需要完全不同的处理，混为一谈就会像 2026-11-11 那样白等：

    - **进程没起来**：``Popen`` 拉起 GUI，等引擎就绪；
    - **进程在跑但引擎无响应**（系统刚从睡眠恢复、WSL 未就绪时常见）：
      再拉起一次 GUI 是空操作，必须 ``docker desktop restart``。

    Args:
        logger: 日志对象。

    Returns:
        守护进程就绪返回 ``True``，等待超时返回 ``False``。
    """
    if is_docker_daemon_ready():
        logger.info("✅ Docker 守护进程就绪")
        return True

    if not IS_WINDOWS:
        logger.error("❌ Docker 守护进程不可用，当前平台不支持自动拉起")
        return False

    desktop_exe = Path(DOCKER_DESKTOP_EXE)
    if not desktop_exe.exists():
        logger.error(f"❌ 未找到 Docker Desktop: {desktop_exe}")
        return False

    if docker_desktop_process_running():
        logger.warning(
            "⚠️ Docker Desktop 进程在运行但引擎无响应"
            "（常见于系统刚唤醒、WSL 未就绪），改为重启引擎而不是再启动一次 GUI"
        )
        restart_docker_engine(logger)
    else:
        logger.warning("⏳ 未检测到 Docker Desktop 进程，尝试启动 Docker Desktop...")
        try:
            subprocess.Popen(
                [str(desktop_exe)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            logger.error(f"❌ 启动 Docker Desktop 失败: {exc}")
            return False

    start_time = time.time()
    while time.time() - start_time < DOCKER_DESKTOP_WAIT_SECONDS:
        if is_docker_daemon_ready():
            logger.info(f"✅ Docker 守护进程已就绪 (耗时 {time.time() - start_time:.1f}s)")
            return True
        time.sleep(DOCKER_POLL_INTERVAL_SECONDS)

    logger.error(f"❌ Docker 守护进程等待超时（>{DOCKER_DESKTOP_WAIT_SECONDS}s）")
    log_docker_diagnostics(logger)
    return False


def ocr_container_exists(logger: logging.Logger) -> bool:
    """检查 PaddleX OCR 容器是否存在（不关心它是否正在运行）。

    容器处于**停止状态是正常且期望的**：它的生命周期由 AutoStopProxy 管理
    —— 收到请求时自动启动容器，空闲超过 ``-timeout`` 后自动停止容器，以此
    避免 GPU 服务长期占用内存。

    因此这里刻意**不主动启动容器**：绕过代理直接启动会让代理失去空闲计时，
    容器将永远不被回收。只有当容器**不存在**（例如被 ``docker rm``）时，
    代理才无法拉起它，此时需要调用启动脚本重建。

    Args:
        logger: 日志对象。

    Returns:
        容器存在返回 ``True``；不存在或查询失败返回 ``False``。
    """
    try:
        inspect = run_command(
            ["docker", "inspect", "-f", "{{.State.Status}}", DOCKER_CONTAINER_NAME],
            timeout=DOCKER_INSPECT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.error(f"❌ 查询容器状态异常: {exc}")
        return False

    if inspect.timed_out:
        logger.error(
            f"❌ 查询容器状态超时（>{DOCKER_INSPECT_TIMEOUT_SECONDS}s），"
            f"无法确认 {DOCKER_CONTAINER_NAME} 是否存在"
        )
        return False

    if inspect.returncode != 0:
        logger.warning(f"⚠️ OCR 容器 {DOCKER_CONTAINER_NAME} 不存在")
        return False

    status = inspect.stdout_text().strip().lower()
    if status == "running":
        logger.info(f"✅ OCR 容器 {DOCKER_CONTAINER_NAME} 正在运行")
    else:
        logger.info(
            f"ℹ️ OCR 容器 {DOCKER_CONTAINER_NAME} 当前为 {status}（符合预期："
            "由 AutoStopProxy 在收到请求时按需启动）"
        )
    return True


def launch_ocr_service(logger: logging.Logger) -> bool:
    """启动 OCR Docker 服务（如果未就绪）。

    Args:
        logger: 日志对象。

    Returns:
        启动流程是否成功执行。
    """
    if check_ocr_health(logger):
        logger.info("✅ OCR 服务 (/health) 响应正常，跳过启动")
        return True

    logger.info("🔧 OCR 服务未就绪，尝试调用脚本启动...")
    script_dir = SCRIPT_DIR / "scripts"

    try:
        if IS_WINDOWS:
            script_path = script_dir / "start_ocr_docker.ps1"
            cmd = ["pwsh", "-File", str(script_path)]
        else:
            script_path = script_dir / "start_ocr_docker.sh"
            cmd = ["bash", str(script_path)]

        if not script_path.exists():
            logger.error(f"❌ 启动脚本不存在: {script_path}")
            return False

        logger.info(f"🚀 执行脚本: {script_path}")
        result = run_command(
            cmd,
            timeout=OCR_START_SCRIPT_TIMEOUT_SECONDS,
            cwd=str(SCRIPT_DIR),
        )

        if result.timed_out:
            logger.error(f"❌ 启动脚本超时（>{OCR_START_SCRIPT_TIMEOUT_SECONDS}s）: {script_path}")
            return False

        if result.returncode == 0:
            logger.info(f"✅ 启动脚本执行成功\n{result.stdout_text().strip()}")
            return True

        logger.error(
            f"❌ 启动脚本失败 (Exit {result.returncode}):\n"
            f"Stdout: {result.stdout_text()}\nStderr: {result.stderr_text()}"
        )
        return False

    except Exception as exc:
        logger.error(f"❌ 启动 OCR 服务异常: {exc}")
        return False


def prepare_ocr_service(logger: logging.Logger) -> bool:
    """确保 OCR 服务可用。

    请求统一走 AutoStopProxy（见 ``.env`` 的 ``OCR_SERVER_URL``，默认 ``:8311``），
    容器的生命周期由该代理管理：收到请求时自动 ``docker start``、空闲超时后
    自动 ``docker stop``。

    因此这里只做两件事：保证 Docker 守护进程可用（代理需要它才能启动容器）、
    保证容器没有被删除；随后轮询代理的 ``/health`` —— 该请求本身就会触发代理
    按需拉起容器。**不主动启动容器**，以免绕过代理使其空闲回收机制失效。

    Args:
        logger: 日志对象。

    Returns:
        服务就绪返回 ``True``；不可用返回 ``False``（调用方应终止本次运行，
        避免在没有 OCR 的情况下空跑多轮重试）。
    """
    logger.info("🔧 检查 OCR 服务 (经 AutoStopProxy 按需拉起)...")

    if check_ocr_health(logger):
        logger.info("✅ OCR 服务 (/health) 响应正常")
        return True

    if not ensure_docker_daemon(logger):
        return False

    if not ocr_container_exists(logger):
        logger.warning("⚠️ OCR 容器不存在，调用启动脚本重建...")
        if not launch_ocr_service(logger):
            logger.error("❌ OCR 容器重建失败")
            return False

    logger.info(
        f"⏳ 等待 OCR 服务就绪 (最多 {OCR_STARTUP_WAIT_SECONDS} 秒，"
        "由 AutoStopProxy 按需启动容器)..."
    )
    start_time = time.time()
    while time.time() - start_time < OCR_STARTUP_WAIT_SECONDS:
        if check_ocr_health(logger):
            logger.info(f"✅ OCR 服务已就绪 (耗时 {time.time() - start_time:.1f}s)")
            return True
        time.sleep(2)

    logger.error(f"❌ OCR 服务等待超时（>{OCR_STARTUP_WAIT_SECONDS}s），视为不可用")
    return False


def notify_ocr_unavailable(logger: logging.Logger) -> bool:
    """OCR 不可用导致整轮中止时推送告警 —— 必须让人知道。

    2026-11-11 那轮在 06:11 中止，``log/notifications`` 一条记录都没有：
    整天 22 个副本静默归零，收件人只能靠自己发现。编排器级的失败是一次
    「全局结论」，因此用 ``enrich_context=False`` 去掉 ``[config | emulator]``
    前缀 —— 否则会显示成 ``[unknown | unknown]``，让人误以为是某个会话的问题。

    本函数绝不抛异常：告警失败不能反过来把退出码搞乱。

    Args:
        logger: 日志对象。

    Returns:
        告警发送成功返回 ``True``；任何失败（含未配置通道）返回 ``False``。
    """
    message = (
        "编排器在「准备 OCR 服务」阶段判定不可用，本次未执行任何副本。\n"
        "常见原因：Docker Desktop 引擎无响应 / WSL 未就绪（系统刚唤醒）。\n"
        "请检查后按需手动补跑：\n"
        "uv run run_dungeons.py --emulator 192.168.1.150:5555 --session main "
        "--config mage --config warrior"
    )
    try:
        from auto_dungeon_notification import send_notification

        ok = send_notification(
            "🛑 副本自动化中止：OCR 不可用",
            message,
            level="timeSensitive",
            enrich_context=False,
        )
    except Exception as exc:
        logger.warning(f"⚠️ 发送 OCR 不可用告警失败: {type(exc).__name__}: {exc}")
        return False

    if ok:
        logger.info("📱 已推送「OCR 不可用，本次中止」告警")
    else:
        logger.warning("⚠️ 「OCR 不可用，本次中止」告警未送达（通道未配置或发送失败）")
    return ok


def run_single_flow(tasks: Sequence[SessionTask], logger: logging.Logger) -> bool:
    """执行一次完整流程并返回是否成功完成。

    Args:
        tasks: 当前需要执行的会话任务列表。
        logger: 日志对象。

    Returns:
        ``poe stats`` 返回 0 时为 ``True``，否则为 ``False``。
    """
    runtimes = [SessionRuntime(task=task) for task in tasks]
    started_count = 0

    for runtime in runtimes:
        if start_session(runtime, logger):
            started_count += 1
        else:
            runtime.finished_exit_code = 1
            logger.error(f"❌ 会话 {runtime.task.name} 启动失败")
        time.sleep(SESSION_START_GAP_SECONDS)

    if started_count == 0:
        logger.error("❌ 本轮没有任何会话成功启动")
        return False

    if not monitor_sessions(runtimes, logger):
        logger.warning("⚠️ 会话执行异常，本轮流程终止，准备进入下一轮重试")
        return False

    return run_poe_stats(logger)


def main() -> int:
    """主入口。

    Returns:
        进程退出码。``0`` 表示全部完成，非 ``0`` 表示失败。
    """
    logger = setup_logger(name=ORCHESTRATOR_LOGGER_NAME, level="INFO", use_color=True)
    ensure_log_dir()

    # 先归档上一次的控制台日志（含日志系统初始化前崩溃的痕迹）
    archived = archive_console_log()
    if archived:
        logging.getLogger(__name__).info(f"🗂️ 已归档上次控制台日志: {archived}")

    # 先落盘再干活：计划任务没有输出重定向，不主动挂文件日志就什么都不剩
    cron_log_path = attach_cron_file_logger()
    if cron_log_path:
        logger.info(f"🗂️ 本次编排日志: {cron_log_path}")

    # 兜底清理上次被中断（崩溃/强杀）时残留的 OCR 临时截图，
    # 只删滞留超过 24 小时的文件，不会影响本次即将产生的截图。
    try:
        cleanup_temp_dir(str(SCRIPT_DIR / "output" / "temp"), logger=logger)
    except Exception as exc:  # 清理失败绝不能阻断主流程
        logger.warning(f"⚠️ 清理残留临时截图失败（已忽略）: {exc}")

    # 同上，兜底清理 OCR 结果 sidecar（output 根目录下的 *_res.json）。
    # vibe-ocr 每次 find_all_matching_texts 都会写一个并在同一次调用内读回，
    # 用完不删；项目侧从不读取，纯中间产物，不清就每天新增 8~10 个永久堆积。
    try:
        cleanup_ocr_sidecars(str(SCRIPT_DIR / "output"), logger=logger)
    except Exception as exc:  # 清理失败绝不能阻断主流程
        logger.warning(f"⚠️ 清理 OCR 结果残留失败（已忽略）: {exc}")

    sessions = load_sessions_from_json(SCRIPT_DIR / "emulators.json")
    if not sessions:
        logger.error("❌ emulators.json 未找到或格式错误，无法继续")
        return 2

    launcher_name = "PowerShell 窗口" if IS_WINDOWS else "tmux 会话"
    logger.info("=" * 50)
    logger.info(f"🚀 准备启动 {launcher_name}（JSON 驱动）")
    logger.info(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 50)

    tasks = parse_session_tasks(sessions, logger)
    if not tasks:
        logger.error("❌ 未解析到可执行会话，无法继续")
        return 2

    pending_tasks = filter_pending_session_tasks(tasks, logger)
    if not pending_tasks:
        logger.info("✅ 所有会话当日任务已完成，跳过 shell 与 OCR 启动")
        if run_poe_stats(logger):
            logger.info("🎉 所有副本已完成，本次流程成功")
            return 0
        logger.error("❌ 预检查未发现待执行会话，但 `poe stats` 仍显示存在未完成副本")
        return 1

    if not prepare_ocr_service(logger):
        logger.error("❌ OCR 服务不可用，终止本次运行（避免空跑多轮重试）")
        notify_ocr_unavailable(logger)
        return 3

    for attempt in range(1, FLOW_MAX_RETRIES + 1):
        # 每轮重试前重新过滤：上一轮可能已完成部分会话。若已无待执行会话，
        # 再启动一轮只会得到「启模拟器 → 会话立即退出 → 关模拟器」的空转
        # （2026-10-15 实测白跑 4 轮，每轮还多启停一次模拟器），
        # 直接用 `poe stats` 判定整体进度即可，并让失败更快暴露。
        current_tasks = filter_pending_session_tasks(pending_tasks, logger)
        if not current_tasks:
            logger.warning("⚠️ 已无待执行会话，改用 `poe stats` 判定整体进度")
            if run_poe_stats(logger):
                logger.info("🎉 所有副本已完成，本次流程成功")
                return 0
            logger.error(
                "❌ 无待执行会话，但 `poe stats` 仍显示存在未完成副本"
                "（疑似配置漂移：有配置选了副本却不在任何会话里）"
            )
            return 1

        logger.info(
            f"🔁 开始第 {attempt}/{FLOW_MAX_RETRIES} 次全流程执行，"
            f"当前会话数: {len(current_tasks)}"
        )
        if run_single_flow(current_tasks, logger):
            logger.info("🎉 所有副本已完成，本次流程成功")
            return 0

        if attempt < FLOW_MAX_RETRIES:
            logger.warning("⚠️ 仍有未完成副本，将重试整轮流程")
        else:
            logger.error("❌ 达到最大重试次数，仍未全部完成")

    return 1


if __name__ == "__main__":
    sys.exit(main())
