"""
Chat-style voice server for Raspberry Pi: Gemini native audio and/or faster-whisper + Gemini planner.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

import asyncio

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import bridge_client
import gemini_layer
import navigation
import uart_executor
from robot_commands import is_valid_command, normalize_command

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

STATIC_DIR = BASE_DIR / "static"

WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base")
WHISPER_DEVICE = os.environ.get("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE = os.environ.get("WHISPER_COMPUTE", "int8")

# Decode all audio as this language (default English). Skips multilingual auto-detection.
WHISPER_LANGUAGE = (os.environ.get("WHISPER_LANGUAGE", "en").strip().lower() or "en")
WHISPER_INITIAL_PROMPT = os.environ.get(
    "WHISPER_INITIAL_PROMPT",
    "Clear conversational English.",
)

_model = None


def get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel

        log.info(
            "Loading Whisper model=%s device=%s compute=%s",
            WHISPER_MODEL,
            WHISPER_DEVICE,
            WHISPER_COMPUTE,
        )
        _model = WhisperModel(
            WHISPER_MODEL,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE,
        )
    return _model


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Optional warm-up: set WHISPER_PRELOAD=1 to load model at startup (slow first boot on Pi).
    if os.environ.get("WHISPER_PRELOAD", "").lower() in ("1", "true", "yes"):
        try:
            get_model()
            log.info("Whisper model ready.")
        except Exception:
            log.exception("Failed to preload Whisper model")
    yield


app = FastAPI(title="Voice Chat Transcription", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health():
    engine = gemini_layer.voice_engine_resolved()
    whisper_ready = _model is not None
    if engine == "gemini":
        voice_ok = gemini_layer.is_configured()
    elif engine == "whisper":
        voice_ok = whisper_ready
    else:
        voice_ok = False
    return {
        "ok": voice_ok,
        "voice_engine": engine,
        "model": WHISPER_MODEL,
        "language": WHISPER_LANGUAGE,
        "gemini_configured": gemini_layer.is_configured(),
        "gemini_model": gemini_layer.GEMINI_MODEL if gemini_layer.is_configured() else None,
        "uart_port": uart_executor.UART_PORT,
        "uart_execute_enabled": uart_executor.is_execution_enabled(),
        "wifi_bridge_configured": bridge_client.is_bridge_enabled(),
        "robot_room": navigation.get_state()[0],
        "robot_can_execute": bridge_client.is_bridge_enabled()
        or uart_executor.is_execution_enabled(),
    }


def _clean_steps(steps: list) -> list[dict]:
    out: list[dict] = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        cmd = normalize_command(str(s.get("command", "")))
        if not is_valid_command(cmd):
            continue
        try:
            d = int(s.get("delay_ms", 0))
        except (TypeError, ValueError):
            d = 0
        d = max(0, min(d, 300_000))
        out.append({"command": cmd, "delay_ms": d})
    return out


def _parse_execution_steps(raw_steps: list) -> list[dict]:
    """Validated steps for hardware; preserves optional state_after for pose checkpoints."""
    out: list[dict] = []
    for s in raw_steps:
        if not isinstance(s, dict):
            continue
        cmd = normalize_command(str(s.get("command", "")))
        if not is_valid_command(cmd):
            continue
        try:
            d = int(s.get("delay_ms", 0))
        except (TypeError, ValueError):
            d = 0
        d = max(0, min(d, 300_000))
        item: dict = {"command": cmd, "delay_ms": d}
        sa = s.get("state_after")
        if isinstance(sa, dict):
            item["state_after"] = sa
        out.append(item)
    return out


@app.get("/api/floorplan")
async def floorplan():
    return JSONResponse(navigation.idle_simulation())


@app.get("/api/robot_context")
async def robot_context_endpoint():
    return JSONResponse(navigation.robot_context())


def _form_bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


@app.post("/api/transcribe")
async def transcribe(
    audio: UploadFile = File(...),
    auto_stop: str = Form("1"),
):
    if not audio.filename:
        raise HTTPException(status_code=400, detail="No audio file")

    auto_stop_after = _form_bool(auto_stop)

    suffix = Path(audio.filename).suffix or ".webm"
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio")

    engine = gemini_layer.voice_engine_resolved()
    text = ""
    gemini_payload = None
    gemini_error = None

    if engine == "gemini":
        mime = (audio.content_type or "").split(";")[0].strip()
        if not mime or not mime.startswith("audio/"):
            mime = (
                mimetypes.guess_type(audio.filename or "")[0] or "audio/webm"
            )
        gemini_payload, gemini_error, text = await asyncio.to_thread(
            gemini_layer.process_audio_safe,
            data,
            mime,
            auto_stop_after_steps=auto_stop_after,
        )
        if gemini_error:
            gemini_payload = None
        elif not text and gemini_payload and (gemini_payload.get("summary") or "").strip():
            text = str(gemini_payload.get("summary") or "").strip()
    elif engine == "none":
        raise HTTPException(
            status_code=503,
            detail="Voice backend unavailable. Set GEMINI_API_KEY (recommended) or VOICE_ENGINE=whisper.",
        )
    else:
        model = get_model()
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
                tmp.write(data)
                tmp.flush()
                segments, _info = model.transcribe(
                    tmp.name,
                    beam_size=5,
                    vad_filter=True,
                    language=WHISPER_LANGUAGE,
                    initial_prompt=WHISPER_INITIAL_PROMPT,
                )
                parts = [s.text.strip() for s in segments if s.text.strip()]
                text = " ".join(parts).strip()
        except Exception as e:
            log.exception("Transcription failed")
            raise HTTPException(status_code=500, detail=str(e)) from e

        if gemini_layer.is_configured() and text.strip():
            gemini_payload, gemini_error = await asyncio.to_thread(
                gemini_layer.process_transcript_safe,
                text,
                auto_stop_after_steps=auto_stop_after,
            )

    simulation = navigation.idle_simulation()
    navigation_end_state: dict | None = None
    robot_can_execute = (
        bridge_client.is_bridge_enabled() or uart_executor.is_execution_enabled()
    )

    if gemini_payload and not gemini_error:
        tr = navigation.normalize_target_room(gemini_payload.get("target_room"))
        if tr:
            try:
                r, face = navigation.get_state()
                f_tuple = (int(face[0]), int(face[1]))
                steps, sim, end = navigation.plan_route(
                    r, f_tuple, tr, auto_stop_after
                )
                gemini_payload["steps"] = steps
                gemini_payload["navigation_target"] = tr
                if not (gemini_payload.get("summary") or "").strip():
                    gemini_payload["summary"] = f"Going to room {tr}."
                simulation = sim
                navigation_end_state = end
            except ValueError as e:
                gemini_payload["navigation_error"] = str(e)
                gemini_payload["steps"] = []

    body: dict = {
        "text": text,
        "language": WHISPER_LANGUAGE,
        "gemini": gemini_payload,
        "auto_stop_after_steps": auto_stop_after,
        "simulation": simulation,
        "navigation_end_state": navigation_end_state,
        "robot_can_execute": robot_can_execute,
        "robot_context": navigation.robot_context(),
    }
    if gemini_error:
        body["gemini_error"] = gemini_error

    return JSONResponse(body)


@app.post("/api/execute_steps")
async def execute_steps_endpoint(body: dict = Body(...)):
    if not bridge_client.is_bridge_enabled() and not uart_executor.is_execution_enabled():
        raise HTTPException(
            status_code=503,
            detail="Robot control is not enabled. Set WIFI_BRIDGE_URL or UART_EXECUTE=1.",
        )
    raw_steps = body.get("steps")
    if not isinstance(raw_steps, list):
        raise HTTPException(status_code=400, detail="steps must be a list")
    exec_steps = _parse_execution_steps(raw_steps)
    if not exec_steps:
        return JSONResponse({"ok": True, "log": [], "executed": 0})

    had_per_step_state = any(
        isinstance(s.get("state_after"), dict) for s in exec_steps
    )
    bridge_steps = [
        {"command": s["command"], "delay_ms": s["delay_ms"]} for s in exec_steps
    ]
    all_logs, err = await asyncio.to_thread(
        bridge_client.try_execute_steps_any, bridge_steps
    )
    if err:
        raise HTTPException(status_code=502, detail=err)

    for step in exec_steps:
        sa = step.get("state_after")
        if isinstance(sa, dict):
            navigation.apply_state_after_dict(sa)

    if not had_per_step_state:
        nes = body.get("navigation_end_state")
        if isinstance(nes, dict):
            room = nes.get("room")
            fac = nes.get("facing")
            if (
                isinstance(room, str)
                and isinstance(fac, list)
                and len(fac) == 2
            ):
                try:
                    navigation.set_state(
                        room, (int(fac[0]), int(fac[1]))
                    )
                except (TypeError, ValueError):
                    pass

    return JSONResponse(
        {
            "ok": True,
            "log": all_logs or [],
            "executed": len(exec_steps),
        }
    )


@app.post("/api/stop_robot")
async def stop_robot():
    if not bridge_client.is_bridge_enabled() and not uart_executor.is_execution_enabled():
        raise HTTPException(
            status_code=503,
            detail="Robot control is not enabled. Set WIFI_BRIDGE_URL or UART_EXECUTE=1.",
        )
    log_lines, err = await asyncio.to_thread(
        bridge_client.try_execute_steps_any,
        [{"command": "STOPX", "delay_ms": 0}],
    )
    if err:
        raise HTTPException(status_code=502, detail=err)
    return JSONResponse({"ok": True, "log": log_lines or []})


@app.get("/")
async def index_page():
    return FileResponse(STATIC_DIR / "index.html")


app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static",
)
