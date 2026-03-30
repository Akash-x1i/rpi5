"""
Valid 5-character UART commands matching arduCar/arduCar.ino processCommand().
Serial: 9600 baud, line-terminated; firmware uses first 5 chars (uppercase).
"""

from __future__ import annotations

MOTOR_COMMANDS = frozenset({"GOFWD", "GOBCK", "TURNL", "TURNR", "STOPX", "AUTO0", "AUTO1"})


def is_valid_command(cmd: str) -> bool:
    c = (cmd or "").strip().upper()
    if len(c) != 5:
        return False
    if c in MOTOR_COMMANDS:
        return True
    if c[0] == "S" and c[1] in "123456":
        try:
            ang = int(c[2:5])
            return 0 <= ang <= 180
        except ValueError:
            return False
    return False


def normalize_command(cmd: str) -> str:
    return (cmd or "").strip().upper()[:5]
