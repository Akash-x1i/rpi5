"""
Chat-style voice transcription server for Raspberry Pi (faster-whisper).
"""

from __future__ import annotations

import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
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
    ok = _model is not None
    return {
        "ok": ok,
        "model": WHISPER_MODEL,
        "language": WHISPER_LANGUAGE,
    }


@app.post("/api/transcribe")
async def transcribe(audio: UploadFile = File(...)):
    if not audio.filename:
        raise HTTPException(status_code=400, detail="No audio file")

    suffix = Path(audio.filename).suffix or ".webm"
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio")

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

    return JSONResponse(
        {
            "text": text,
            "language": WHISPER_LANGUAGE,
        }
    )


@app.get("/")
async def index_page():
    return FileResponse(STATIC_DIR / "index.html")


app.mount(
    "/static",
    StaticFiles(directory=str(STATIC_DIR)),
    name="static",
)
