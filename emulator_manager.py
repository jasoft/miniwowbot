"""
模拟器连接管理器

职责：
- 检测用户要求的连接是否是一个有效的 ADB 连接
- 如果连接失败则尝试重启模拟器并等待重试
- 确保交给调用者的端口是可用的（需要用 ADB 命令测试通过）
"""

from __future__ import annotations

import errno
import logging
import os
import subprocess
import time
from shutil import which
from typing import Optional

import adb_runner

# 单条 adb 命令的超时（秒）。冷启动期间 adb 客户端可能要先拉起 server，
# 但超时保护必须真实生效 —— 见 process_utils 模块 docstring 的管道死锁说明。
ADB_COMMAND_TIMEOUT = adb_runner.DEFAULT_ADB_TIMEOUT

# 单次探测「Android 是否启动完成」的超时（秒）。
# 必须明显短于 ADB_COMMAND_TIMEOUT：system_server 还没起来时 adb shell 有概率挂住，
# 探活不该为此等满 20 秒，否则 6 次重试光探测就能吃掉两分钟。
ANDROID_BOOT_PROBE_TIMEOUT = 8.0

# 用来判定 Android 用户态是否就绪的系统属性。
ANDROID_BOOT_COMPLETED_PROP = "sys.boot_completed"

# Windows 上「可执行文件不存在」的 winerror 值（ERROR_FILE_NOT_FOUND）。
_WINERROR_FILE_NOT_FOUND = 2


def is_missing_executable(exc: BaseException) -> bool:
    """判断异常是否表示「adb 可执行文件根本不存在」。

    这类失败**重试毫无意义**：PATH 里没有 adb，等 15 秒再试一次也还是没有。
    必须与「模拟器没启动好」区分开，否则会白等 6 轮 15 秒、还报出
    「无法连接模拟器」这种把排查方向带偏的结论。

    Args:
        exc: 调用 adb 时捕获到的异常。

    Returns:
        bool: 是「找不到可执行文件」返回 ``True``。
    """
    if isinstance(exc, FileNotFoundError):
        return True
    if getattr(exc, "winerror", None) == _WINERROR_FILE_NOT_FOUND:
        return True
    return getattr(exc, "errno", None) == errno.ENOENT


# ==================== 模块级 Logger ====================
# 外部可通过 `from emulator_manager import logger` 导入并修改此 logger
logger = logging.getLogger(__name__)
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(module)s %(filename)s:%(lineno)d - %(message)s"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


class EmulatorConnectionError(Exception):
    """模拟器连接相关错误"""

    pass


class EmulatorConnectionManager:
    """
    模拟器连接管理器

    职责：
    1. 检测用户要求的连接是否是一个有效的 ADB 连接
    2. 如果连接失败则尝试重启模拟器并等待重试
    3. 确保交给调用者的端口是可用的（用 ADB 命令测试通过）
    """

    def __init__(
        self,
        start_cmd: Optional[str] = None,
    ):
        """
        初始化模拟器连接管理器

        Args:
            start_cmd: 启动模拟器的命令行字符串
            logger: 可选的自定义 logger，默认为模块级 logger
        """
        self.logger = logger
        self.adb_path = self._resolve_adb_path()
        # adb 可执行文件是否确认不存在。一旦置 True，后续重试/重启模拟器都没有意义，
        # 必须立刻中止，把结论落在「环境 PATH」而不是「模拟器坏了」。
        self.adb_missing = False
        self.start_cmd = start_cmd

        # 初始化状态
        self.target_emulator: Optional[str] = None
        self.connection_string: Optional[str] = None

    def _resolve_adb_path(self) -> str:
        """解析 ADB 路径"""
        adb_name = "adb.exe" if os.name == "nt" else "adb"
        adb_path = which(adb_name)
        if adb_path:
            self.logger.info(f"[ADB] 使用系统 ADB: {adb_path}")
            return adb_path
        self.logger.warning("[ADB] 未找到 ADB，使用默认命令")
        return "adb"

    def _mark_adb_missing(self, exc: BaseException) -> None:
        """记录「adb 可执行文件不存在」，且只告警一次。

        Args:
            exc: 触发该判定的异常。
        """
        if self.adb_missing:
            return
        self.adb_missing = True
        self.logger.error(
            f"[ADB] 找不到可执行文件 {self.adb_path!r}（{exc}）："
            "这是 PATH 环境问题，重试与重启模拟器都不可能修好它"
        )

    def _run_start_cmd(self) -> bool:
        """执行启动命令"""
        if not self.start_cmd:
            self.logger.error("[Start] 未配置启动命令")
            return False
        try:
            self.logger.info(f"[Start] 执行: {self.start_cmd}")
            subprocess.Popen(
                self.start_cmd,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            self.logger.error(f"[Start] 执行失败: {exc}")
            return False

    # ==================== ADB 设备列表操作 ====================

    def get_devices(self) -> dict[str, str]:
        """获取已连接的 ADB 设备列表"""
        try:
            result = adb_runner.run_adb_command(
                [self.adb_path, "devices"], timeout=ADB_COMMAND_TIMEOUT
            )
            if result.timed_out:
                self.logger.error(f"[ADB] devices 超时（>{ADB_COMMAND_TIMEOUT}s），已放弃等待")
                return {}
            if result.returncode != 0:
                error_detail = result.stderr_text().strip() or result.stdout_text().strip()
                self.logger.error(f"[ADB] devices 失败: {error_detail}")
                return {}
            devices = {}
            for line in result.stdout_text().strip().split("\n")[1:]:
                if line.strip():
                    parts = line.split()
                    if len(parts) >= 2:
                        devices[parts[0]] = parts[1]
            return devices
        except Exception as exc:
            if is_missing_executable(exc):
                self._mark_adb_missing(exc)
            else:
                self.logger.error(f"[ADB] 获取设备列表失败: {exc}")
            return {}

    def get_adb_devices(self) -> dict[str, str]:
        """兼容旧接口的 ADB 设备列表获取方法。

        Returns:
            dict[str, str]: 设备序列号到状态的映射。
        """
        return self.get_devices()

    def is_connected(self, emulator: str) -> bool:
        """检查模拟器是否已连接

        Args:
            emulator: 模拟器地址，如 ``'192.168.1.150:5555'``。

        Returns:
            bool: ``adb devices`` 中该地址的状态为 ``device`` 时返回 True。
        """
        devices = self.get_devices()
        return emulator in devices and devices[emulator] == "device"

    def is_android_booted(self, emulator: str) -> bool:
        """检查模拟器的 Android 用户态是否已经启动完成。

        ``adb devices`` 显示 ``device`` **只说明 adbd 已经在 guest 里跑起来**，
        并不代表 Android 的 ``system_server`` 就绪。冷启动时两者之间有几十秒空窗，
        这期间任何 ``am`` / ``pm`` / ``input`` 调用都会返回
        ``cmd: Can't find service: activity``。

        2026-12-10 06:08 实测：06:08:07 adb 报 ``device``，06:08:13 关闭游戏就撞上
        该错误，mage/warrior 各 3 次重试全废、整轮作废（多花 3 分钟，靠下一轮补跑）。

        Args:
            emulator: 模拟器地址，如 ``'192.168.1.150:5555'``。

        Returns:
            bool: ``sys.boot_completed`` 读到 ``1`` 时返回 True；空值、超时、
                命令失败或 adb 不可用一律返回 False（宁可多等，不要带着未就绪的
                系统去下命令）。
        """
        command = [
            self.adb_path,
            "-s",
            emulator,
            "shell",
            "getprop",
            ANDROID_BOOT_COMPLETED_PROP,
        ]
        try:
            result = adb_runner.run_adb_command(command, timeout=ANDROID_BOOT_PROBE_TIMEOUT)
        except Exception as exc:
            if is_missing_executable(exc):
                self._mark_adb_missing(exc)
            else:
                self.logger.warning(f"[Emulator] 探测 Android 启动状态异常: {exc}")
            return False
        if result.timed_out:
            self.logger.warning(
                f"[Emulator] 探测 {ANDROID_BOOT_COMPLETED_PROP} 超时"
                f"（>{ANDROID_BOOT_PROBE_TIMEOUT}s），按「未启动完成」处理"
            )
            return False
        if result.returncode != 0:
            error_detail = result.stderr_text().strip() or result.stdout_text().strip()
            self.logger.info(
                f"[Emulator] 探测 {ANDROID_BOOT_COMPLETED_PROP} 失败: {error_detail or '(无输出)'}"
            )
            return False
        return result.stdout_text().strip() == "1"

    def connect(self, emulator: str) -> bool:
        """尝试通过 adb connect 连接模拟器"""
        try:
            result = adb_runner.run_adb_command(
                [self.adb_path, "connect", emulator], timeout=ADB_COMMAND_TIMEOUT
            )
            if result.timed_out:
                self.logger.warning(
                    f"[ADB] 连接超时（>{ADB_COMMAND_TIMEOUT}s），已放弃等待: {emulator}"
                )
                return False
            if result.returncode != 0:
                error_detail = result.stderr_text().strip() or result.stdout_text().strip()
                self.logger.warning(f"[ADB] 连接失败: {error_detail}")
                return False
            output = result.stdout_text().strip().lower()
            if "connected" in output or "already connected" in output:
                self.logger.info(f"[ADB] 已连接: {emulator}")
                return True
            error_detail = result.stderr_text().strip() or result.stdout_text().strip()
            self.logger.warning(f"[ADB] 连接失败: {error_detail}")
            return False
        except Exception as exc:
            if is_missing_executable(exc):
                self._mark_adb_missing(exc)
            else:
                self.logger.warning(f"[ADB] 连接异常: {exc}")
            return False

    # ==================== 模拟器连接保障 ====================

    def _log_adb_unavailable(self) -> None:
        """输出「adb 不可用」的收尾结论（调用方据此中止流程）。"""
        self.logger.error(
            f"[Emulator] ADB 不可用，中止连接与模拟器重启：{self.adb_path!r} 不存在，"
            "根因在运行环境（PATH / 工作目录），不是模拟器状态"
        )

    def ensure_connected(
        self,
        emulator: str,
        max_retries: int = 6,
        wait_base: int = 15,
        max_wait: int = 60,
    ) -> bool:
        """
        确保模拟器已连接

        Args:
            emulator: 模拟器地址，如 '192.168.1.150:5555'
            max_retries: 最大重试次数，默认6次。BlueStacks 冷启动通常需要 60~120 秒，
                过去默认 3 次（约 45 秒）会在冷启动还没完成时就判定失败，
                进而触发上层"整轮重启"，表现为反复杀模拟器/重启游戏。
            wait_base: 基础等待时间（秒），默认15秒
            max_wait: 最大等待时间（秒），默认60秒

        Returns:
            bool: 连接成功且 Android 用户态已启动完成返回 True

        Raises:
            EmulatorConnectionError: 启动命令为空或执行失败（不可恢复的错误）

        Note:
            「连接成功」的判据是 **adb 状态为 device 且 ``sys.boot_completed == 1``**。
            只判前者会让脚本在 system_server 尚未就绪时开工，所有 adb shell 命令
            都报 ``cmd: Can't find service: activity``（2026-12-10 06:08 实测，
            整轮 3 分钟作废）。
        """
        # 快速检查：已连接且 Android 已就绪才能直接放行
        adb_link_up = False
        if self.is_connected(emulator):
            if self.is_android_booted(emulator):
                self.logger.info(f"[Emulator] {emulator} 已连接")
                return True
            adb_link_up = True
            self.logger.info(
                f"[Emulator] {emulator} 的 adb 链路已就绪但 Android 尚未启动完成"
                f"（{ANDROID_BOOT_COMPLETED_PROP} != 1），先等系统起来再开工"
            )

        # adb 根本不存在时立刻收手：继续 6 轮 × 15 秒只会白等，
        # 最后再报一句「无法连接模拟器」把排查方向彻底带偏
        # （2026-11-16 实测：冒烟 shell 的 PATH 里没有 adb，白转 75 秒）。
        if self.adb_missing:
            self._log_adb_unavailable()
            return False

        # 尝试直接连接
        for attempt in range(max_retries):
            self.logger.info(f"[Emulator] 第 {attempt + 1}/{max_retries} 次尝试连接 {emulator}")

            connect_ok = False
            if not adb_link_up:
                connect_ok = self.connect(emulator)
                if connect_ok and self.is_connected(emulator):
                    adb_link_up = True
                elif connect_ok:
                    # adb connect 本身是成功的，只是设备状态还没到 device（冷启动中）。
                    # 过去这里统一记「连接失败」，与上一行的「[ADB] 已连接」自相矛盾，
                    # 排查时极易误判成「模拟器起了两次」。
                    self.logger.info(
                        f"[Emulator] adb connect 成功但设备状态未就绪（非 device，{emulator} 可能仍在启动），"
                        "执行幂等启动命令后继续等待..."
                    )

            if adb_link_up:
                if self.is_android_booted(emulator):
                    self.logger.info(f"[Emulator] {emulator} 连接验证成功")
                    return True
                self.logger.info(
                    "[Emulator] 设备已是 device 但 Android 系统尚未启动完成"
                    f"（{ANDROID_BOOT_COMPLETED_PROP} != 1），继续等待..."
                )

            if self.adb_missing:
                self._log_adb_unavailable()
                return False

            # 如果还有重试次数，尝试启动模拟器
            if attempt < max_retries - 1:
                if not adb_link_up:
                    if not self.start_cmd:
                        self.logger.error("[Emulator] 未配置启动模拟器命令，无法自动恢复")
                        raise EmulatorConnectionError("启动模拟器命令未配置，无法自动连接模拟器")
                    if not connect_ok:
                        self.logger.info("[Emulator] 连接失败，尝试启动模拟器...")
                    if not self._run_start_cmd():
                        self.logger.error(f"[Emulator] 启动模拟器命令执行失败: {self.start_cmd}")
                        raise EmulatorConnectionError(f"无法启动模拟器: {self.start_cmd}")

                # 使用固定等待时间，避免累加导致过长等待
                wait_time = min(wait_base, max_wait)
                self.logger.info(f"[Emulator] 等待 {wait_time} 秒...")
                time.sleep(wait_time)

        # 最后检查一次：连接与启动完成都要满足，否则上层会在 system_server
        # 未就绪时开工，报出一串与被监控对象无关的 AdbShellError
        if self.is_connected(emulator):
            if self.is_android_booted(emulator):
                return True
            self.logger.error(
                f"[Emulator] {emulator} 的 adb 已连接，但 Android 在 {max_retries} 次尝试后仍未启动完成"
                f"（{ANDROID_BOOT_COMPLETED_PROP} != 1）：这不是脚本问题，"
                "而是该模拟器实例的用户态没有起来，需要重启实例"
            )
            return False

        self.logger.error(f"[Emulator] 无法连接 {emulator}")
        return False

    def test_connection(self, emulator: str) -> bool:
        """
        测试模拟器连接是否可用（使用 ADB 命令）

        Args:
            emulator: 模拟器地址

        Returns:
            bool: 连接可用返回 True
        """
        try:
            result = adb_runner.run_adb_command(
                [self.adb_path, "-s", emulator, "shell", "echo", "test"],
                timeout=ADB_COMMAND_TIMEOUT,
            )
            if result.timed_out:
                self.logger.warning(f"[ADB] 连接测试超时（>{ADB_COMMAND_TIMEOUT}s）: {emulator}")
                return False
            if result.returncode == 0:
                self.logger.info(f"[ADB] 连接测试成功: {emulator}")
                return True
            self.logger.warning(f"[ADB] 连接测试失败: {emulator}, 输出: {result.stderr_text()}")
            return False
        except Exception as exc:
            self.logger.warning(f"[ADB] 连接测试异常: {exc}")
            return False

    def _normalize_emulator(self, name: str) -> str:
        """规范化模拟器地址。

        注：原先这里包了一层 ``try/except: pass``，但 ``str.split("/")[-1]``
        不可能抛异常 —— 那是「为想象中的场景写防御」的典型写法，还会顺手
        吞掉真实错误。按项目约定（见技能 ``pitfalls.md`` E2）直接去掉。

        Args:
            name: 原始模拟器地址，如 ``android:///192.168.1.150:5555``。

        Returns:
            str: 去掉 ``android://`` 前缀后的地址。
        """
        name = str(name).strip()
        if name.lower().startswith("android://"):
            return name.split("/")[-1].strip()
        return name

    def get_emulator_connection_string(
        self,
        emulator_name: str,
        adb_host: str = "127.0.0.1",
        adb_port: int = 5037,
    ) -> str:
        """获取 Airtest 连接字符串。

        Args:
            emulator_name: 模拟器地址，如 '127.0.0.1:5555'。
            adb_host: ADB 服务器地址。
            adb_port: ADB 服务器端口。

        Returns:
            str: Airtest 连接字符串。
        """
        emulator = self._normalize_emulator(emulator_name)
        return f"Android://{adb_host}:{adb_port}/{emulator}"

    def get_target_emulator(self) -> Optional[str]:
        """获取目标模拟器地址"""
        return self.target_emulator

    def get_connection_string(self) -> Optional[str]:
        """获取连接字符串"""
        return self.connection_string


# 向后兼容的别名
EmulatorManager = EmulatorConnectionManager


__all__ = [
    "logger",
    "EmulatorConnectionManager",
    "EmulatorManager",
    "EmulatorConnectionError",
]
