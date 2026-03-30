"""
Gemini layer: interpret transcribed speech and build UART step plans for arduCar.ino.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import navigation as nav_map

from robot_commands import is_valid_command, normalize_command

load_dotenv(Path(__file__).resolve().parent / ".env")

log = logging.getLogger(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash").strip()
GEMINI_ENABLED = os.environ.get("GEMINI_ENABLED", "1").lower() in ("1", "true", "yes")

# whisper = local faster-whisper only | gemini = Gemini listens to audio + plans | auto = gemini if configured else whisper
VOICE_ENGINE = os.environ.get("VOICE_ENGINE", "auto").strip().lower()

GEMINI_SYSTEM_INSTRUCTION = os.environ.get("GEMINI_SYSTEM_INSTRUCTION", "").strip()

MAX_STEP_DELAY_MS = 300_000

DEFAULT_SYSTEM_INSTRUCTION = """You are the planner for a Raspberry Pi voice-controlled robot. The Pi sends UART commands to an Arduino running arduCar.ino at 9600 baud. Each command is exactly 5 characters (the firmware truncates to 5 and uppercases).

MOTOR / MODE (use these exact strings):
- GOFWD — drive forward (fixed speed in firmware)
- GOBCK — drive backward
- TURNL — turn left (tank-style)
- TURNR — turn right
- STOPX — motors stop
- AUTO0 — joystick/manual style (per firmware)
- AUTO1 — UART/auto path active (firmware sets auto when a serial line is processed)

SERVO (5 chars: S + servo number 1-6 + three-digit angle 000-180):
- S1090 = servo 1 at 90°, S2060 = servo 2 at 60°, S1005 = servo 1 at 5°

Known floor plan: five rooms numbered 1–5. Rooms 1—2—3 sit along one side and each opens with a door onto a main east–west corridor; from that hall a branch runs south from the area of room 2 to a lower corridor that serves rooms 4 and 5; 4 and 5 also connect to that lower hall and share an interior door pair between them.

Input JSON fields:
- "transcript": string (user speech as text)
- "auto_stop_after_all_steps": boolean — if true, the robot must always finish with motors stopped after the planned steps (see below).
- "current_robot_room": string — digit "1" through "5" where the robot is now (not letters).
- "robot_context": object — full pose snapshot: room, facing_cardinal (north/east/south/west), facing_deg, summary (human sentence). Use this whenever the user asks where they are, where the robot is, or what room it is in. Answer from robot_context first; do not guess a different room.
- "known_rooms": array of room id strings the map supports.

Planning rules:
1. Infer what the user wants from the transcript (English; may have ASR errors).
2. Output a sequence of steps. Each step has one 5-letter command and delay_ms: milliseconds to WAIT AFTER sending that command before sending the next (e.g. "go forward for 2 seconds" → GOFWD delay_ms 2000, then STOPX delay_ms 0).
3. If auto_stop_after_all_steps is true: whenever the plan includes GOFWD, GOBCK, TURNL, or TURNR, the final step MUST be STOPX with delay_ms 0 (after all other steps). Do not leave the vehicle moving after the sequence ends.
4. If auto_stop_after_all_steps is false: only add a final STOPX if the user clearly wants to stop; if they asked for continuous or open-ended motion, you may omit trailing STOPX.
5. If the user never said how long to move, use a conservative duration (e.g. 1500–2500 ms) for moves, then STOPX when auto_stop_after_all_steps is true.
6. Prefer short, cautious plans for ambiguous requests.
7. delay_ms must be a non-negative integer; typical motion holds are 500–5000 ms.
8. If the user wants to go to a specific room (e.g. "go to room 2", "move to room five"), set "target_room" to the string "1", "2", "3", "4", or "5" only (or integer 1–5 in JSON) and you may set "steps" to [] — the server will compute the shortest path and exact timings. If they use old letter names A→1, B→2, C→3, D→4, E→5, map them. For other requests (forward N seconds, turn, stop), set "target_room" to null and fill "steps" yourself.
9. Location questions: if the user only asks for position ("where am I", "what room"), set "target_room" to null, "steps" to [], and put the answer in "summary" using robot_context.summary or richer wording with room and facing_cardinal.

Respond with a single JSON object only (no markdown), keys:
- "summary": string
- "intent": string, snake_case
- "context_notes": string
- "target_room": null or string/integer 1–5 only when the user asked to navigate to that room
- "steps": array of objects, each {"command": string (exactly 5 chars), "delay_ms": integer}
- "transcript": string — when using text-in-JSON workflow, this echoes the input transcript field (optional). When using native audio, you MUST fill this with what the user said in clear English.

"""

DEFAULT_AUDIO_ADDENDUM = """
Native audio mode: The user message includes an audio clip of their voice. Listen to it directly.
Your JSON MUST include "transcript": a concise English rendering of what they said (best-effort verbatim).
Infer intent, target_room, and steps from the audio. If the clip is silent or unintelligible, set transcript to "" and explain in context_notes.
"""


def is_configured() -> bool:
    return bool(GEMINI_API_KEY) and GEMINI_ENABLED


def _strip_json_fence(text: str) -> str:
    text = text.strip()
    m = re.match(r"^```(?:json)?\s*([\s\S]*?)\s*```$", text)
    if m:
        return m.group(1).strip()
    return text


def _parse_json_response(raw: str) -> dict[str, Any]:
    cleaned = _strip_json_fence(raw)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Gemini JSON was not an object")
    return data


def _sanitize_steps(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cmd = normalize_command(str(item.get("command", "")))
        if not is_valid_command(cmd):
            log.debug("drop invalid step command: %r", item.get("command"))
            continue
        try:
            d = int(item.get("delay_ms", 0))
        except (TypeError, ValueError):
            d = 0
        d = max(0, min(d, MAX_STEP_DELAY_MS))
        out.append({"command": cmd, "delay_ms": d})
    return out


MOTION_COMMANDS = frozenset({"GOFWD", "GOBCK", "TURNL", "TURNR"})


def _ensure_final_stop(
    steps: list[dict[str, Any]], auto_stop_after_steps: bool
) -> list[dict[str, Any]]:
    """If enabled and plan used wheel motion, append STOPX when missing."""
    if not auto_stop_after_steps or not steps:
        return steps
    used_motion = any(
        normalize_command(s.get("command", "")) in MOTION_COMMANDS for s in steps
    )
    if not used_motion:
        return steps
    last = normalize_command(steps[-1].get("command", ""))
    if last == "STOPX":
        return steps
    out = list(steps)
    out.append({"command": "STOPX", "delay_ms": 0})
    log.info("Appended final STOPX (auto-stop enforced)")
    return out


def process_transcript(
    transcript: str, *, auto_stop_after_steps: bool = True
) -> dict[str, Any]:
    """
    Call Gemini to interpret transcript and return a step plan. Raises on API errors.
    """
    if not transcript.strip():
        return {
            "summary": "(empty transcript)",
            "intent": "unknown",
            "context_notes": "",
            "steps": [],
        }

    import google.generativeai as genai

    genai.configure(api_key=GEMINI_API_KEY)
    system_instruction = GEMINI_SYSTEM_INSTRUCTION or DEFAULT_SYSTEM_INSTRUCTION

    model = genai.GenerativeModel(
        GEMINI_MODEL,
        system_instruction=system_instruction,
    )

    cr, _ = nav_map.get_state()
    rcx = nav_map.robot_context()
    payload = json.dumps(
        {
            "transcript": transcript,
            "auto_stop_after_all_steps": auto_stop_after_steps,
            "current_robot_room": cr,
            "robot_context": rcx,
            "known_rooms": sorted(nav_map.ROOM_IDS),
        },
        ensure_ascii=False,
    )
    user_message = (
        "Analyze this JSON input and respond with your JSON object only.\n" + payload
    )

    response = model.generate_content(
        user_message,
        generation_config=genai.GenerationConfig(
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )

    raw_text = (response.text or "").strip()
    if not raw_text:
        block = getattr(response, "prompt_feedback", None)
        log.warning("Gemini returned empty text: %s", block)
        raise RuntimeError("Gemini returned empty response")

    data = _parse_json_response(raw_text)
    data["steps"] = _sanitize_steps(data.get("steps"))
    data["steps"] = _ensure_final_stop(data["steps"], auto_stop_after_steps)
    return data


def process_transcript_safe(
    transcript: str, *, auto_stop_after_steps: bool = True
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Returns (payload, error_message). On success error_message is None.
    """
    if not is_configured():
        return None, None
    try:
        return process_transcript(
            transcript, auto_stop_after_steps=auto_stop_after_steps
        ), None
    except Exception as e:
        log.exception("Gemini processing failed")
        return None, str(e)


def voice_engine_resolved() -> str:
    """Effective backend: gemini | whisper | none"""
    if VOICE_ENGINE == "whisper":
        return "whisper"
    if VOICE_ENGINE == "gemini":
        return "gemini" if is_configured() else "none"
    # auto
    return "gemini" if is_configured() else "whisper"


def _audio_context_json(auto_stop_after_steps: bool) -> str:
    cr, _ = nav_map.get_state()
    rcx = nav_map.robot_context()
    return json.dumps(
        {
            "auto_stop_after_all_steps": auto_stop_after_steps,
            "current_robot_room": cr,
            "robot_context": rcx,
            "known_rooms": sorted(nav_map.ROOM_IDS),
        },
        ensure_ascii=False,
    )


def process_audio(
    audio_bytes: bytes,
    mime_type: str,
    *,
    auto_stop_after_steps: bool = True,
) -> tuple[dict[str, Any], str]:
    """
    Single Gemini call: listen to audio + return same planner JSON as process_transcript.
    Returns (payload_dict, transcript_text). transcript_text may be empty if model omits it.
    """
    if not is_configured():
        raise RuntimeError("Gemini is not configured")

    import google.generativeai as genai

    genai.configure(api_key=GEMINI_API_KEY)
    base = GEMINI_SYSTEM_INSTRUCTION or DEFAULT_SYSTEM_INSTRUCTION
    system_instruction = base.rstrip() + "\n\n" + DEFAULT_AUDIO_ADDENDUM.strip()

    model = genai.GenerativeModel(
        GEMINI_MODEL,
        system_instruction=system_instruction,
    )

    ctx = _audio_context_json(auto_stop_after_steps)
    prompt = (
        "The user's speech is in the attached audio. "
        "Use the context JSON below and respond with your JSON object only (no markdown).\n"
        f"Context:\n{ctx}"
    )

    mt = (mime_type or "audio/webm").split(";")[0].strip()
    if not mt.startswith("audio/"):
        mt = "audio/webm"

    response = model.generate_content(
        [
            prompt,
            {"mime_type": mt, "data": audio_bytes},
        ],
        generation_config=genai.GenerationConfig(
            temperature=0.2,
            response_mime_type="application/json",
        ),
    )

    raw_text = (response.text or "").strip()
    if not raw_text:
        block = getattr(response, "prompt_feedback", None)
        log.warning("Gemini audio: empty text: %s", block)
        raise RuntimeError("Gemini returned empty response")

    data = _parse_json_response(raw_text)
    trans = str(data.get("transcript") or data.get("heard") or "").strip()
    if not trans:
        trans = str(data.get("summary") or "").strip()

    data["steps"] = _sanitize_steps(data.get("steps"))
    data["steps"] = _ensure_final_stop(data["steps"], auto_stop_after_steps)
    return data, trans


def process_audio_safe(
    audio_bytes: bytes,
    mime_type: str,
    *,
    auto_stop_after_steps: bool = True,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """
    Returns (gemini_payload, error_message, transcript_text).
    On failure: (None, error, "").
    """
    if not is_configured():
        return None, None, ""
    try:
        payload, tr = process_audio(
            audio_bytes, mime_type, auto_stop_after_steps=auto_stop_after_steps
        )
        return payload, None, tr
    except Exception as e:
        log.exception("Gemini audio processing failed")
        return None, str(e), ""
