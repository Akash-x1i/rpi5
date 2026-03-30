"""
Send step plans to Arduino over UART (optional; gated by env).

Raspberry Pi 5 ↔ Arduino (hardware UART, 9600 baud — must match arduCar.ino):

  Pi pin 8  (GPIO14 / TXD0) → Arduino D0 (RX)   (Pi 3.3 V high is usually OK for AVR RX)
  Pi pin 10 (GPIO15 / RXD0) ← Arduino D1 (TX)   (use a 5 V→3.3 V level shifter or divider;
                                                 never connect 5 V Arduino TX directly to Pi RX)
  Pi pin 6  (GND)           ↔ Arduino GND

If you use a USB-serial adapter on the Pi instead, set UART_PORT=/dev/ttyUSB0 (or ACM0).

Enable sending from this app: UART_EXECUTE=1
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import serial

from robot_commands import is_valid_command, normalize_command

log = logging.getLogger(__name__)

UART_PORT = os.environ.get("UART_PORT", "/dev/serial0").strip()
UART_BAUD = int(os.environ.get("UART_BAUD", "9600"))
UART_EXECUTE = os.environ.get("UART_EXECUTE", "0").lower() in ("1", "true", "yes")


def is_execution_enabled() -> bool:
    return UART_EXECUTE


def execute_steps(steps: list[dict[str, Any]]) -> list[str]:
    """
    Open serial, send each step as 'XXXXX\\n', then sleep delay_ms before next.
    Returns log lines for API/debug.
    """
    lines: list[str] = []
    if not steps:
        return lines

    with serial.Serial(UART_PORT, UART_BAUD, timeout=1) as ser:
        time.sleep(0.05)
        for i, step in enumerate(steps):
            raw = step.get("command", "")
            cmd = normalize_command(str(raw))
            if not is_valid_command(cmd):
                msg = f"step {i}: invalid command {raw!r} (skipped)"
                log.warning(msg)
                lines.append(msg)
                continue
            delay_ms = int(step.get("delay_ms", 0) or 0)
            ser.write((cmd + "\n").encode("ascii"))
            ser.flush()
            lines.append(f"step {i}: sent {cmd}, wait {delay_ms} ms")
            log.info("UART %s", lines[-1])
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
    return lines


def try_execute_steps(steps: list[dict[str, Any]] | None) -> tuple[list[str] | None, str | None]:
    """
    If UART_EXECUTE and steps present, run. Returns (uart_log_lines, error).
    """
    if not is_execution_enabled() or not steps:
        return None, None
    try:
        return execute_steps(steps), None
    except Exception as e:
        log.exception("UART execution failed")
        return None, str(e)
