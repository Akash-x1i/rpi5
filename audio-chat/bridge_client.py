"""
POST step plans to ESP32 WiFi bridge (see esp32-uart-bridge/).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

log = logging.getLogger(__name__)


def _wifi_bridge_url() -> str:
    return os.environ.get("WIFI_BRIDGE_URL", "").strip().rstrip("/")


def _bridge_timeout_s() -> float:
    return float(os.environ.get("BRIDGE_TIMEOUT_S", "120"))


def is_bridge_enabled() -> bool:
    return bool(_wifi_bridge_url())


def post_steps(steps: list[dict[str, Any]]) -> tuple[list[str] | None, str | None]:
    """
    POST {"steps": [...]} to {WIFI_BRIDGE_URL}/execute.
    Returns (log_lines_from_bridge, error_message).
    """
    base = _wifi_bridge_url()
    if not base:
        return None, None

    url = f"{base}/execute"
    payload = json.dumps({"steps": steps}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=_bridge_timeout_s()) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")
        except OSError:
            detail = str(e)
        log.warning("Bridge HTTP %s: %s", e.code, detail)
        return None, f"bridge HTTP {e.code}: {detail[:500]}"
    except urllib.error.URLError as e:
        log.warning("Bridge URL error: %s", e)
        return None, str(e.reason if hasattr(e, "reason") else e)

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None, f"bridge returned non-JSON: {raw[:300]}"

    if not data.get("ok"):
        return None, str(data.get("error", raw[:300]))

    log_lines = data.get("log")
    if isinstance(log_lines, list):
        return [str(x) for x in log_lines], None
    return [], None


def try_execute_steps_any(steps: list[dict[str, Any]] | None) -> tuple[list[str] | None, str | None]:
    """
    If WIFI_BRIDGE_URL is set, POST to ESP32. Else if UART_EXECUTE=1, use local serial.
    """
    if not steps:
        return None, None

    if is_bridge_enabled():
        return post_steps(steps)

    from uart_executor import is_execution_enabled, try_execute_steps

    if is_execution_enabled():
        return try_execute_steps(steps)
    return None, None
