"""Local speech-to-text for every mic button in Waypoint.

Why this exists: the desktop window is pywebview on Microsoft WebView2, and WebView2 does not
implement the Web Speech API's recognizer (``webkitSpeechRecognition`` exists but fails with
"network"/"not-allowed"). So voice input never worked in the app the user actually runs.
``static/js/voice.js`` records audio with MediaRecorder instead and posts it here.

Engine order:
  1. faster-whisper, fully local (default model ``small``; GPU float16 when CUDA is present,
     else CPU int8). Loaded lazily, cached, and loaded with ``local_files_only`` first so a
     cached model never waits on a Hugging Face network check (that check took 77s here).
  2. OpenAI transcription API, only if the local engine is unavailable, OPENAI_API_KEY is set,
     and the Waypoint API kill-switch is on.
"""

from __future__ import annotations

import io
import os
import threading
import time

MODEL_NAME = os.environ.get("WAYPOINT_WHISPER_MODEL", "small")
QUICK_MODEL_NAME = os.environ.get("WAYPOINT_WHISPER_QUICK_MODEL", "tiny")
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_SECONDS = 10 * 60

_models: dict = {}
_load_errors: dict = {}
_lock = threading.Lock()
_infer_lock = threading.Lock()  # one transcription at a time: ctranslate2 models are not re-entrant on GPU


def _device():
    forced = (os.environ.get("WAYPOINT_WHISPER_DEVICE") or "").strip().lower()
    if forced in ("cpu", "cuda"):
        return forced
    try:
        import ctranslate2
        return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except Exception:
        return "cpu"


def _load(name):
    with _lock:
        if name in _models:
            return _models[name]
        if name in _load_errors and time.time() - _load_errors[name][1] < 300:
            raise RuntimeError(_load_errors[name][0])
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from faster_whisper import WhisperModel

        device = _device()
        attempts = [(device, "float16" if device == "cuda" else "int8")]
        if device == "cuda":
            attempts.append(("cpu", "int8"))  # missing cuDNN/cuBLAS DLLs is common on Windows
        last_exc = None
        for dev, compute in attempts:
            for local_only in (True, False):
                try:
                    model = WhisperModel(name, device=dev, compute_type=compute, local_files_only=local_only)
                    _models[name] = model
                    _load_errors.pop(name, None)
                    print(f"[voice] loaded faster-whisper {name} on {dev}/{compute}", flush=True)
                    return model
                except Exception as exc:  # not cached (local_only) / no CUDA runtime
                    last_exc = exc
        _load_errors[name] = (f"{type(last_exc).__name__}: {last_exc}", time.time())
        raise RuntimeError(_load_errors[name][0])


def warm(quick=False):
    """Load the model in the background so the first real transcription is fast."""
    name = QUICK_MODEL_NAME if quick else MODEL_NAME
    threading.Thread(target=lambda: _safe_load(name), daemon=True).start()


def _safe_load(name):
    try:
        _load(name)
    except Exception as exc:
        print(f"[voice] could not load {name}: {exc}", flush=True)


def _local_transcribe(data: bytes, language=None, quick=False):
    from faster_whisper.audio import decode_audio

    audio = decode_audio(io.BytesIO(data), sampling_rate=16000)
    if len(audio) > 16000 * MAX_SECONDS:
        audio = audio[: 16000 * MAX_SECONDS]
    if len(audio) < 16000 * 0.3:
        return {"text": "", "engine": "local", "language": language, "seconds": len(audio) / 16000}
    model = _load(QUICK_MODEL_NAME if quick else MODEL_NAME)
    with _infer_lock:
        segments, info = model.transcribe(
            audio,
            language=language or None,
            vad_filter=True,
            beam_size=1 if quick else 5,
            condition_on_previous_text=False,
        )
        text = " ".join(s.text.strip() for s in segments).strip()
    return {"text": text, "engine": "local", "language": info.language, "seconds": round(len(audio) / 16000, 2)}


def _openai_transcribe(data: bytes, filename: str, language=None):
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("no local speech model and no OPENAI_API_KEY")
    try:
        import db
        if not db.is_api_enabled():
            raise RuntimeError("API calls are switched off in Waypoint")
    except ImportError:
        pass
    import requests

    resp = requests.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": (filename or "speech.webm", data)},
        data={"model": "whisper-1", **({"language": language} if language else {})},
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"OpenAI transcription failed ({resp.status_code}): {resp.text[:200]}")
    return {"text": (resp.json().get("text") or "").strip(), "engine": "openai", "language": language}


def _normalize_language(lang):
    lang = (lang or "").strip().lower()
    if not lang or lang == "auto":
        return None
    return lang.split("-")[0][:3] or None  # "en-US" -> "en"; Whisper wants ISO-639-1


def transcribe(data: bytes, filename="speech.webm", language=None, quick=False) -> dict:
    if not data:
        raise ValueError("no audio received")
    if len(data) > MAX_AUDIO_BYTES:
        raise ValueError("recording too large (max 25 MB)")
    language = _normalize_language(language)
    try:
        return _local_transcribe(data, language=language, quick=quick)
    except Exception as local_exc:
        if quick:
            # Interim previews are best-effort; never spend API money on them.
            return {"text": "", "engine": "none", "error": str(local_exc)}
        try:
            return _openai_transcribe(data, filename, language)
        except Exception as api_exc:
            raise RuntimeError(f"local: {local_exc}; fallback: {api_exc}") from api_exc


def status() -> dict:
    try:
        import faster_whisper  # noqa: F401
        local = True
    except Exception:
        local = False
    return {
        "local_engine": local,
        "model": MODEL_NAME,
        "loaded": sorted(_models),
        "device": _device() if local else None,
        "openai_fallback": bool((os.environ.get("OPENAI_API_KEY") or "").strip()),
        "last_error": {k: v[0] for k, v in _load_errors.items()},
    }
