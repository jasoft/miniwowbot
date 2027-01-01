"""OCR ``/health`` 探测超时必须覆盖 AutoStopProxy 的冷启动预算。

背景（2027-01-01 体检）：编排器每天 06:05 第一件事是探测 OCR ``/health``，
而该探测**同时就是**让 AutoStopProxy 按需拉起 ``paddlex`` 容器的触发请求：
代理会把连接挂住直到容器就绪（``autostopproxy/main.go``：``waitForPort`` 最长
30s + ``waitForHealth`` 最长 60s，合计 90s）。

客户端却把读超时硬编码成 30s —— 正好压在冷启动耗时的分布上：

- 2026-10~2027-01 共 92 轮里，75 轮探测成功耗时 **19.4~30.0s**（上端被 30s 截断，
  其中约四成 ≥28.9s）；
- 17 轮（18%）在 30.0s 整报
  ``WARNING ⚠️ OCR 健康检查异常: TimeoutError: timed out``，
  而这些轮次全部在随后 0.0~2.1s 内「OCR 服务已就绪」，当天副本全通
  （2027-01-01：06:05:34 超时 → 06:05:36 就绪 → 25/25 通关、结果码 0）。

所以 30s 不是服务故障，而是「客户端比代理先放弃」。把它提到代理预算之上
（留 10s 余量）后，这条假 WARNING 不再出现；真正的 503 / 超时仍按原样告警。
"""

import logging
import urllib.error

import cron_run_all_dungeons as cron

# AutoStopProxy 自己的冷启动预算：waitForPort 30s + waitForHealth 60s。
AUTOSTOPPROXY_COLD_START_BUDGET_SECONDS = 90


class _FakeResponse:
    """最小可用的 ``urlopen`` 响应替身。"""

    def __init__(self, status: int) -> None:
        """保存假状态码。

        Args:
            status: 模拟的 HTTP 状态码。
        """
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        """进入上下文。"""
        return self

    def __exit__(self, *exc_info) -> bool:
        """退出上下文。"""
        return False


def test_health_probe_timeout_covers_proxy_cold_start_budget(monkeypatch) -> None:
    """单次探测的读超时不得短于代理的冷启动预算，否则会把冷启动误报成异常。"""
    captured = {}

    def fake_urlopen(url, timeout=None, **kwargs):
        captured["timeout"] = timeout
        return _FakeResponse(200)

    monkeypatch.setattr(cron.urllib.request, "urlopen", fake_urlopen)
    logger = logging.getLogger("test_health_probe_timeout")

    assert cron.check_ocr_health(logger) is True
    assert captured["timeout"] >= AUTOSTOPPROXY_COLD_START_BUDGET_SECONDS, (
        f"探测超时 {captured['timeout']}s 短于 AutoStopProxy 冷启动预算 "
        f"{AUTOSTOPPROXY_COLD_START_BUDGET_SECONDS}s，冷启动会被误报成「健康检查异常」"
    )


def test_health_probe_success_returns_true(monkeypatch) -> None:
    """``/health`` 返回 200 时判健康。"""
    monkeypatch.setattr(
        cron.urllib.request, "urlopen", lambda url, timeout=None, **kwargs: _FakeResponse(200)
    )
    assert cron.check_ocr_health(logging.getLogger("test_health_probe_ok")) is True


def test_health_probe_timeout_still_warns_and_returns_false(monkeypatch, caplog) -> None:
    """真正的探测超时仍要记 WARNING 并返回 False（修复不能把真故障吞掉）。"""

    def fake_urlopen(url, timeout=None, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(cron.urllib.request, "urlopen", fake_urlopen)
    logger = logging.getLogger("test_health_probe_timeout_warn")

    with caplog.at_level(logging.WARNING):
        assert cron.check_ocr_health(logger) is False

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("OCR 健康检查异常" in message for message in messages)


def test_health_probe_http_error_still_warns_and_returns_false(monkeypatch, caplog) -> None:
    """代理返回 503（Docker 未就绪等真故障）仍按 WARNING 记录。"""

    def fake_urlopen(url, timeout=None, **kwargs):
        raise urllib.error.HTTPError(url, 503, "Service Unavailable", None, None)

    monkeypatch.setattr(cron.urllib.request, "urlopen", fake_urlopen)
    logger = logging.getLogger("test_health_probe_503")

    with caplog.at_level(logging.WARNING):
        assert cron.check_ocr_health(logger) is False

    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("HTTP" in message or "OCR 健康检查异常" in message for message in messages)
