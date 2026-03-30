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
PIXELS_PER_METER = 48.0
ORIGIN_PX = (36.0, 52.0)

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


# Undirected graph: room -> (neighbor, length_m). Five rooms, corridors along edges.
# Layout (roughly):  [A]---[B]---[C]
#                        |
#                      [D]---[E]
GRAPH: dict[str, list[tuple[str, float]]] = {
    "A": [("B", 3.0)],
    "B": [("A", 3.0), ("C", 3.0), ("D", 3.0)],
    "C": [("B", 3.0)],
    "D": [("B", 3.0), ("E", 3.0)],
    "E": [("D", 3.0)],
}

# Room center positions in meters (x right, y down)
POS_M: dict[str, tuple[float, float]] = {
    "A": (1.5, 2.0),
    "B": (4.5, 2.0),
    "C": (7.5, 2.0),
    "D": (4.5, 5.0),
    "E": (7.5, 5.0),
}

ROOM_IDS = frozenset(GRAPH.keys())

_current_room: str = "A"
_current_facing: tuple[int, int] = (1, 0)  # E


def _load_persisted_state() -> None:
    global _current_room, _current_facing
    if not STATE_PATH.is_file():
        return
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        r = data.get("room")
        f = data.get("facing")
        if isinstance(r, str) and r in ROOM_IDS:
            _current_room = r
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


def set_state(room: str, facing: tuple[int, int]) -> None:
    global _current_room, _current_facing
    if room in ROOM_IDS:
        _current_room = room
    if facing in DIRS:
        _current_facing = facing
    save_persisted_state()


def apply_state_after_dict(sa: dict[str, Any]) -> None:
    """Apply pose from execute_steps state_after and persist."""
    room = sa.get("room")
    fac = sa.get("facing")
    if not isinstance(room, str) or room not in ROOM_IDS:
        return
    if not isinstance(fac, list) or len(fac) != 2:
        return
    try:
        ft = (int(fac[0]), int(fac[1]))
    except (TypeError, ValueError):
        return
    if ft not in DIRS:
        return
    set_state(room, ft)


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


def _corridor_edges_px() -> list[dict[str, float]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, float]] = []
    for a, nbrs in GRAPH.items():
        for b, _w in nbrs:
            key = tuple(sorted((a, b)))
            if key in seen:
                continue
            seen.add(key)
            x0, y0 = world_to_px(*POS_M[a])
            x1, y1 = world_to_px(*POS_M[b])
            out.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1})
    return out


def _door_points_px() -> list[dict[str, float]]:
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, float]] = []
    for a, nbrs in GRAPH.items():
        for b, _w in nbrs:
            key = tuple(sorted((a, b)))
            if key in seen:
                continue
            seen.add(key)
            ax, ay = POS_M[a]
            bx, by = POS_M[b]
            mx, my = (ax + bx) / 2, (ay + by) / 2
            px, py = world_to_px(mx, my)
            out.append({"x": px, "y": py})
    return out


def _sim_base(
    path_rooms: list[str],
    robot_start_px: tuple[float, float],
    robot_end_px: tuple[float, float],
    heading_start: float,
    heading_end: float | None,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    d: dict[str, Any] = {
        "scale_px_per_m": PIXELS_PER_METER,
        "rooms": _room_rects_px(),
        "corridors": _corridor_edges_px(),
        "doors": _door_points_px(),
        "segments": segments,
        "path_rooms": path_rooms,
        "robot_start": {"x": robot_start_px[0], "y": robot_start_px[1]},
        "robot_end": {"x": robot_end_px[0], "y": robot_end_px[1]},
        "heading_start_deg": heading_start,
    }
    if heading_end is not None:
        d["heading_end_deg"] = heading_end
    return d


def plan_route(
    from_room: str,
    facing: tuple[int, int],
    to_room: str,
    auto_stop: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """
    Returns (steps with command, delay_ms, optional state_after), simulation dict, end_state).
    state_after is applied on the Pi after each step completes when executing sequentially.
    """
    path = shortest_path(from_room, to_room)
    if path is None:
        raise ValueError(f"No path from {from_room} to {to_room}")

    if len(path) < 2:
        steps: list[dict[str, Any]] = []
        if auto_stop:
            steps.append({"command": "STOPX", "delay_ms": 0})
        rx, ry = world_to_px(POS_M[to_room][0], POS_M[to_room][1])
        sim = _sim_base(
            path,
            (rx, ry),
            (rx, ry),
            facing_to_deg(facing),
            None,
            [{"type": "stop", "duration_ms": 0}] if auto_stop else [],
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
            }
        )
        x_m, y_m = x1_m, y1_m
        face = want

    if auto_stop:
        steps.append({"command": "STOPX", "delay_ms": 0})
        segments.append({"type": "stop", "duration_ms": 0})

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
    out = []
    w_m, h_m = 2.2, 2.0
    for rid, (cx, cy) in POS_M.items():
        x0 = cx - w_m / 2
        y0 = cy - h_m / 2
        x, y = world_to_px(x0, y0)
        out.append(
            {
                "id": rid,
                "x": x,
                "y": y,
                "w": w_m * PIXELS_PER_METER,
                "h": h_m * PIXELS_PER_METER,
            }
        )
    return out


def facing_to_deg(f: tuple[int, int]) -> float:
    return {(0, -1): -90.0, (1, 0): 0.0, (0, 1): 90.0, (-1, 0): 180.0}.get(
        f, 0.0
    )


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
    s = str(raw).strip().upper()
    if len(s) == 1 and s in ROOM_IDS:
        return s
    m = re.search(r"\b([ABCDE])\b", s)
    if m and m.group(1) in ROOM_IDS:
        return m.group(1)
    return None


_load_persisted_state()
