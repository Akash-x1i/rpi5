"""
Floor plan graph, shortest path, and motor steps timed at ROBOT_SPEED_MPS (default 1 m/s).
Canvas uses PIXELS_PER_METER for the simulation payload.
Robot pose is persisted under data/robot_state.json so it survives browser close and Pi restarts
(of the app); state advances after each executed step when steps include state_after.
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ROBOT_SPEED_MPS = float(os.environ.get("ROBOT_SPEED_MPS", "1.0"))
TURN_90_MS = int(os.environ.get("TURN_90_MS", "700"))
PIXELS_PER_METER = 52.0
ORIGIN_PX = (28.0, 36.0)

STATE_PATH = Path(__file__).resolve().parent / "data" / "robot_state.json"

# Compass: N = screen up (negative y)
DIRS = (
    (0, -1),  # N
    (1, 0),  # E
    (0, 1),  # S
    (-1, 0),  # W
)
DIR_NAMES = "NESW"


def _idx(d: tuple[int, int]) -> int:
    return DIRS.index(d)


def _turn_sequence(face: tuple[int, int], want: tuple[int, int]) -> list[str]:
    """Return TURNL/TURNR strings (each ~90°) to align face with want."""
    if face == want:
        return []
    fi, wi = _idx(face), _idx(want)
    right_steps = (wi - fi) % 4
    left_steps = (fi - wi) % 4
    if right_steps <= left_steps:
        return ["TURNR"] * right_steps
    return ["TURNL"] * left_steps


def _rotate(face: tuple[int, int], cmd: str) -> tuple[int, int]:
    i = _idx(face)
    if cmd == "TURNR":
        return DIRS[(i + 1) % 4]
    if cmd == "TURNL":
        return DIRS[(i - 1) % 4]
    return face


# Undirected graph: room id "1".."5" -> (neighbor, length_m). Same layout as before (was A–E).
GRAPH: dict[str, list[tuple[str, float]]] = {
    "1": [("2", 2.6)],
    "2": [("1", 2.6), ("3", 2.85), ("4", 6.2)],
    "3": [("2", 2.85)],
    "4": [("2", 6.2), ("5", 3.0)],
    "5": [("4", 3.0)],
}

# Room footprints in meters: axis-aligned (x0, y0, x1, y1), y grows downward on screen.
ROOM_RECTS_M: dict[str, tuple[float, float, float, float]] = {
    "1": (0.15, 0.45, 2.15, 2.28),
    "2": (2.38, 0.45, 5.12, 2.28),
    "3": (5.35, 0.45, 7.95, 2.28),
    "4": (1.95, 6.78, 4.92, 8.45),
    "5": (5.08, 6.78, 7.95, 8.45),
}

# Corridor slabs (floor), same tuple format — hallways robots use between rooms.
CORRIDOR_RECTS_M: list[tuple[float, float, float, float]] = [
    (0.15, 2.28, 7.95, 3.42),  # main east–west spine under rooms 1–2–3
    (3.28, 3.42, 4.52, 5.95),  # north–south leg under room 2
    (1.85, 5.95, 7.95, 6.78),  # lower east–west serving 4 and 5
]

# Door openings: threshold segments in meters + style for drawing (double = pair of leaves).
DOOR_SEGMENTS_M: list[dict[str, Any]] = [
    # Room → main spine
    {"x0": 0.85, "y0": 2.28, "x1": 1.45, "y1": 2.28, "kind": "single"},
    {"x0": 3.55, "y0": 2.28, "x1": 4.35, "y1": 2.28, "kind": "double"},
    {"x0": 6.15, "y0": 2.28, "x1": 7.05, "y1": 2.28, "kind": "double"},
    # Main spine → vertical leg (under room 2)
    {"x0": 3.55, "y0": 3.42, "x1": 4.25, "y1": 3.42, "kind": "double"},
    # Vertical leg → lower hall
    {"x0": 3.75, "y0": 5.95, "x1": 4.05, "y1": 5.95, "kind": "single"},
    # Lower hall → rooms 4 / 5
    {"x0": 2.85, "y0": 6.78, "x1": 4.55, "y1": 6.78, "kind": "double"},
    {"x0": 5.35, "y0": 6.78, "x1": 7.35, "y1": 6.78, "kind": "double"},
    # Interior opening between 4 and 5
    {"x0": 4.92, "y0": 7.55, "x1": 5.08, "y1": 7.55, "kind": "double"},
]


def _room_center_m(rid: str) -> tuple[float, float]:
    x0, y0, x1, y1 = ROOM_RECTS_M[rid]
    return (x0 + x1) / 2, (y0 + y1) / 2


# Room centers for routing and robot pose (graph nodes).
POS_M: dict[str, tuple[float, float]] = {rid: _room_center_m(rid) for rid in ROOM_RECTS_M}

ROOM_IDS = frozenset(GRAPH.keys())

# Old saves / voice still saying "room B" etc.
LEGACY_LETTER_TO_DIGIT = {"A": "1", "B": "2", "C": "3", "D": "4", "E": "5"}

_current_room: str = "1"
_current_facing: tuple[int, int] = (1, 0)  # east


def _coerce_room_id(value: Any) -> str | None:
    if isinstance(value, (int, float)) and int(value) == value:
        n = int(value)
        if 1 <= n <= 5:
            return str(n)
        return None
    if not isinstance(value, str):
        return None
    t = value.strip().upper()
    if t in ROOM_IDS:
        return t
    if len(t) == 1 and t in LEGACY_LETTER_TO_DIGIT:
        return LEGACY_LETTER_TO_DIGIT[t]
    return None


def _load_persisted_state() -> None:
    global _current_room, _current_facing
    if not STATE_PATH.is_file():
        return
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        r = data.get("room")
        f = data.get("facing")
        rid = _coerce_room_id(r) if r is not None else None
        if rid is not None and rid in ROOM_IDS:
            _current_room = rid
        if isinstance(f, list) and len(f) == 2:
            try:
                ft = (int(f[0]), int(f[1]))
            except (TypeError, ValueError):
                return
            if ft in DIRS:
                _current_facing = ft
    except (OSError, json.JSONDecodeError):
        log.warning("Could not load robot state from %s", STATE_PATH, exc_info=True)


def save_persisted_state() -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "room": _current_room,
            "facing": [_current_facing[0], _current_facing[1]],
        }
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError:
        log.warning("Could not save robot state to %s", STATE_PATH, exc_info=True)


def get_state() -> tuple[str, tuple[int, int]]:
    return _current_room, _current_facing


def set_state(room: str | int, facing: tuple[int, int]) -> None:
    global _current_room, _current_facing
    rid = _coerce_room_id(room)
    if rid is not None:
        _current_room = rid
    if facing in DIRS:
        _current_facing = facing
    save_persisted_state()


def apply_state_after_dict(sa: dict[str, Any]) -> None:
    """Apply pose from execute_steps state_after and persist."""
    room = sa.get("room")
    fac = sa.get("facing")
    rid = _coerce_room_id(room) if room is not None else None
    if rid is None:
        return
    if not isinstance(fac, list) or len(fac) != 2:
        return
    try:
        ft = (int(fac[0]), int(fac[1]))
    except (TypeError, ValueError):
        return
    if ft not in DIRS:
        return
    set_state(rid, ft)


def world_to_px(x_m: float, y_m: float) -> tuple[float, float]:
    ox, oy = ORIGIN_PX
    return ox + x_m * PIXELS_PER_METER, oy + y_m * PIXELS_PER_METER


def shortest_path(start: str, goal: str) -> list[str] | None:
    if start not in GRAPH or goal not in GRAPH:
        return None
    if start == goal:
        return [start]
    pq: list[tuple[float, str, list[str]]] = [(0.0, start, [start])]
    seen: set[str] = set()
    while pq:
        dist, u, path = heapq.heappop(pq)
        if u in seen:
            continue
        seen.add(u)
        if u == goal:
            return path
        for v, w in GRAPH.get(u, []):
            if v in seen:
                continue
            heapq.heappush(pq, (dist + w, v, path + [v]))
    return None


def _edge_vector(a: str, b: str) -> tuple[float, float]:
    ax, ay = POS_M[a]
    bx, by = POS_M[b]
    return bx - ax, by - ay


def _unit_dir(v: tuple[float, float]) -> tuple[int, int]:
    x, y = v
    if abs(x) >= abs(y):
        return (1 if x > 0 else -1, 0)
    return (0, 1 if y > 0 else -1)


def _rect_px(
    x0: float, y0: float, x1: float, y1: float
) -> dict[str, float]:
    px0, py0 = world_to_px(x0, y0)
    px1, py1 = world_to_px(x1, y1)
    x_lo, x_hi = min(px0, px1), max(px0, px1)
    y_lo, y_hi = min(py0, py1), max(py0, py1)
    return {"x": x_lo, "y": y_lo, "w": x_hi - x_lo, "h": y_hi - y_lo}


def _corridor_rects_px() -> list[dict[str, float]]:
    return [_rect_px(*r) for r in CORRIDOR_RECTS_M]


def _door_segments_px() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for d in DOOR_SEGMENTS_M:
        x0, y0 = world_to_px(float(d["x0"]), float(d["y0"]))
        x1, y1 = world_to_px(float(d["x1"]), float(d["y1"]))
        kind = d.get("kind", "single")
        if kind not in ("single", "double"):
            kind = "single"
        out.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "kind": kind})
    return out


def _layout_bounds_px() -> tuple[float, float, float, float]:
    """min x, min y, max x, max y in canvas pixels for all geometry."""
    pts: list[tuple[float, float]] = []
    for x0, y0, x1, y1 in ROOM_RECTS_M.values():
        pts.append(world_to_px(x0, y0))
        pts.append(world_to_px(x1, y1))
    for x0, y0, x1, y1 in CORRIDOR_RECTS_M:
        pts.append(world_to_px(x0, y0))
        pts.append(world_to_px(x1, y1))
    for d in DOOR_SEGMENTS_M:
        pts.append(world_to_px(float(d["x0"]), float(d["y0"])))
        pts.append(world_to_px(float(d["x1"]), float(d["y1"])))
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    pad = 28.0
    return min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad


def _canvas_size() -> tuple[int, int]:
    x0, y0, x1, y1 = _layout_bounds_px()
    return max(320, int(round(x1 - x0))), max(280, int(round(y1 - y0)))


def _sim_base(
    path_rooms: list[str],
    robot_start_px: tuple[float, float],
    robot_end_px: tuple[float, float],
    heading_start: float,
    heading_end: float | None,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    cw, ch = _canvas_size()
    mt = _segments_to_motion_timeline(segments)
    d: dict[str, Any] = {
        "scale_px_per_m": PIXELS_PER_METER,
        "timing": timing_constants(),
        "canvas": {"width": cw, "height": ch},
        "rooms": _room_rects_px(),
        "corridor_rects": _corridor_rects_px(),
        "door_segments": _door_segments_px(),
        "segments": segments,
        "motion_timeline": mt,
        "path_rooms": path_rooms,
        "robot_start": {"x": robot_start_px[0], "y": robot_start_px[1]},
        "robot_end": {"x": robot_end_px[0], "y": robot_end_px[1]},
        "heading_start_deg": heading_start,
    }
    if heading_end is not None:
        d["heading_end_deg"] = heading_end
    d["robot_context"] = robot_context()
    return d


def plan_route(
    from_room: str,
    facing: tuple[int, int],
    to_room: str,
    auto_stop: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """
    Returns (steps with command, delay_ms, optional state_after), simulation dict, end_state).
    Each segment's duration_ms matches the UART delay_ms for that step so sim and hardware can
    share a timeline. The Pi applies state_after entries after the full plan executes on the
    bridge (one batched /execute call).
    """
    path = shortest_path(from_room, to_room)
    if path is None:
        raise ValueError(f"No path from {from_room} to {to_room}")

    if len(path) < 2:
        steps: list[dict[str, Any]] = []
        segs: list[dict[str, Any]] = []
        if auto_stop:
            steps.append({"command": "STOPX", "delay_ms": 0})
            segs.append(
                {"type": "stop", "duration_ms": 0, "uart_index": len(steps) - 1}
            )
        rx, ry = world_to_px(POS_M[to_room][0], POS_M[to_room][1])
        sim = _sim_base(
            path,
            (rx, ry),
            (rx, ry),
            facing_to_deg(facing),
            None,
            segs,
        )
        return steps, sim, {"room": to_room, "facing": [facing[0], facing[1]]}

    steps = []
    segments: list[dict[str, Any]] = []
    face = facing
    x_m, y_m = POS_M[from_room]

    for i in range(len(path) - 1):
        a, b = path[i], path[i + 1]
        vec = _edge_vector(a, b)
        length_m = float(((vec[0] ** 2 + vec[1] ** 2) ** 0.5))
        want = _unit_dir(vec)
        vertex_room = a

        for tc in _turn_sequence(face, want):
            next_face = _rotate(face, tc)
            steps.append(
                {
                    "command": tc,
                    "delay_ms": TURN_90_MS,
                    "state_after": {
                        "room": vertex_room,
                        "facing": [next_face[0], next_face[1]],
                    },
                }
            )
            segments.append(
                {
                    "type": "turn",
                    "duration_ms": TURN_90_MS,
                    "command": tc,
                    "uart_index": len(steps) - 1,
                }
            )
            face = next_face

        fwd_ms = int(round(length_m / max(ROBOT_SPEED_MPS, 0.01) * 1000))
        steps.append(
            {
                "command": "GOFWD",
                "delay_ms": fwd_ms,
                "state_after": {
                    "room": b,
                    "facing": [want[0], want[1]],
                },
            }
        )

        x1_m, y1_m = POS_M[b]
        x0_px, y0_px = world_to_px(x_m, y_m)
        x1_px, y1_px = world_to_px(x1_m, y1_m)
        segments.append(
            {
                "type": "move",
                "duration_ms": fwd_ms,
                "x0": x0_px,
                "y0": y0_px,
                "x1": x1_px,
                "y1": y1_px,
                "uart_index": len(steps) - 1,
            }
        )
        x_m, y_m = x1_m, y1_m
        face = want

    if auto_stop:
        steps.append({"command": "STOPX", "delay_ms": 0})
        segments.append(
            {"type": "stop", "duration_ms": 0, "uart_index": len(steps) - 1}
        )

    rs = world_to_px(POS_M[from_room][0], POS_M[from_room][1])
    re_ = world_to_px(POS_M[to_room][0], POS_M[to_room][1])
    sim = _sim_base(
        path,
        (rs[0], rs[1]),
        (re_[0], re_[1]),
        facing_to_deg(facing),
        facing_to_deg(face),
        segments,
    )

    end_state = {"room": to_room, "facing": [face[0], face[1]]}
    return steps, sim, end_state


def _room_rects_px() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rid, (xa, ya, xb, yb) in ROOM_RECTS_M.items():
        r = _rect_px(xa, ya, xb, yb)
        out.append({"id": rid, **r})
    return out


def facing_to_deg(f: tuple[int, int]) -> float:
    return {(0, -1): -90.0, (1, 0): 0.0, (0, 1): 90.0, (-1, 0): 180.0}.get(
        f, 0.0
    )


def facing_label(f: tuple[int, int]) -> str:
    return {(0, -1): "north", (1, 0): "east", (0, 1): "south", (-1, 0): "west"}.get(
        f, "unknown"
    )


def robot_context() -> dict[str, Any]:
    """Snapshot for API / Gemini — always reflects persisted pose."""
    r, f = get_state()
    fl = facing_label(f)
    return {
        "room": r,
        "facing_deg": facing_to_deg(f),
        "facing_vector": [f[0], f[1]],
        "facing_cardinal": fl,
        "summary": f"In room {r} (numbered 1–5), facing {fl}.",
    }


def timing_constants() -> dict[str, Any]:
    return {
        "robot_speed_mps": ROBOT_SPEED_MPS,
        "turn_90_ms": TURN_90_MS,
        "pixels_per_meter": PIXELS_PER_METER,
    }


def _segments_to_motion_timeline(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Client uses this with UART steps: same duration_ms per segment as delay_ms on hardware."""
    tl: list[dict[str, Any]] = []
    for seg in segments:
        t = seg.get("type")
        ui = seg.get("uart_index")
        if t == "turn":
            tl.append(
                {
                    "kind": "turn",
                    "command": seg["command"],
                    "duration_ms": int(seg["duration_ms"]),
                    "uart_index": ui,
                }
            )
        elif t == "move":
            tl.append(
                {
                    "kind": "move",
                    "duration_ms": int(seg["duration_ms"]),
                    "uart_index": ui,
                    "x0": seg["x0"],
                    "y0": seg["y0"],
                    "x1": seg["x1"],
                    "y1": seg["y1"],
                }
            )
        elif t == "stop":
            tl.append(
                {
                    "kind": "stop",
                    "duration_ms": int(seg.get("duration_ms", 0)),
                    "uart_index": ui,
                }
            )
    return tl


def idle_simulation() -> dict[str, Any]:
    r, f = get_state()
    rx, ry = world_to_px(POS_M[r][0], POS_M[r][1])
    return _sim_base(
        [r],
        (rx, ry),
        (rx, ry),
        facing_to_deg(f),
        None,
        [],
    )


def normalize_target_room(raw: Any) -> str | None:
    if raw is None:
        return None
    coerced = _coerce_room_id(raw)
    if coerced is not None:
        return coerced
    s = str(raw).strip().upper()
    m = re.search(r"\b([1-5])\b", s)
    if m:
        return m.group(1)
    m2 = re.search(r"\b([ABCDE])\b", s)
    if m2:
        return LEGACY_LETTER_TO_DIGIT.get(m2.group(1))
    return None


_load_persisted_state()
