"""Local speech-to-text for voice input.

Audio arrives from the client as base64 over WebSocket (`voice.transcribe`), gets decoded
and written to a short-lived temp file, and is transcribed locally with Whisper — nothing
leaves the machine. Heavy speech libraries are never imported at module load time so the
hub stays fast and works cleanly when the optional `vibe2knob[voice]` extra isn't installed.
"""

from __future__ import annotations

import base64
import binascii
import importlib.util
import os
import tempfile
import threading
from typing import Any, Protocol, runtime_checkable

from .protocol import VoiceStatus

MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MiB (~13.3 MiB base64 JSON, under uvicorn's WS frame cap)  # 15 MiB decoded
DEFAULT_MODEL = "base.en"
MODEL_ENV = "VIBE2KNOB_WHISPER_MODEL"
UNAVAILABLE_REASON = "Install vibe2knob[voice] for speech input."

_MIME_SUFFIX: dict[str, str] = {
    "audio/webm": ".webm",
    "audio/wav": ".wav",
    "audio/wave": ".wav",
    "audio/x-wav": ".wav",
    "audio/mp4": ".mp4",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".m4a",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
}


class VoiceError(RuntimeError):
    """A clean, user-facing speech-to-text error."""


@runtime_checkable
class Transcriber(Protocol):
    def status(self) -> VoiceStatus: ...

    def transcribe(self, audio_b64: str, mime: str) -> str: ...


def decode_audio(audio_b64: str, mime: str) -> tuple[bytes, str]:
    """Validate and decode base64 audio, returning `(raw_bytes, safe_suffix)`."""
    base_mime = (mime or "").split(";", 1)[0].strip().lower()
    if not base_mime.startswith("audio/") or len(base_mime) <= len("audio/"):
        raise VoiceError(f"Unsupported audio format: {mime!r}.")
    suffix = _MIME_SUFFIX.get(base_mime, ".webm")

    payload = (audio_b64 or "").strip()
    if payload.startswith("data:"):
        header, sep, rest = payload.partition(",")
        if not sep or ";base64" not in header.lower():
            raise VoiceError("Audio must be base64-encoded.")
        payload = rest.strip()

    if not payload:
        raise VoiceError("No audio received.")

    max_b64_len = ((MAX_AUDIO_BYTES + 2) // 3) * 4
    if len(payload) > max_b64_len:
        raise VoiceError(_too_large_message())

    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise VoiceError("Invalid base64 audio data.") from None

    if not raw:
        raise VoiceError("No audio received.")
    if len(raw) > MAX_AUDIO_BYTES:
        raise VoiceError(_too_large_message())

    return raw, suffix


def _too_large_message() -> str:
    if MAX_AUDIO_BYTES >= 1024 * 1024:
        return f"Recording is too large (limit {MAX_AUDIO_BYTES // (1024 * 1024)} MB)."
    return f"Recording is too large (limit {MAX_AUDIO_BYTES} bytes)."


def _detect_backend() -> str | None:
    """Return the installed local Whisper backend without importing it."""
    for module in ("faster_whisper", "whisper"):
        if importlib.util.find_spec(module) is not None:
            return module
    return None


class WhisperTranscriber:
    """Local Whisper transcriber supporting `faster-whisper` (preferred) and `openai-whisper`."""

    def __init__(self, model: str | None = None) -> None:
        chosen = (model or os.environ.get(MODEL_ENV) or DEFAULT_MODEL).strip()
        self.model = chosen or DEFAULT_MODEL
        self._lock = threading.Lock()
        self._backend: str | None = None
        self._loaded: Any = None

    def status(self) -> VoiceStatus:
        if _detect_backend() is None:
            return VoiceStatus(available=False, reason=UNAVAILABLE_REASON, model=None)
        return VoiceStatus(available=True, reason=None, model=self.model)

    def _ensure_model(self) -> tuple[str, Any]:
        if self._loaded is not None and self._backend is not None:
            return self._backend, self._loaded

        backend = _detect_backend()
        if backend is None:
            raise VoiceError(UNAVAILABLE_REASON)

        try:
            if backend == "faster_whisper":
                from faster_whisper import WhisperModel

                loaded = WhisperModel(self.model, device="auto", compute_type="int8")
            else:
                import whisper

                loaded = whisper.load_model(self.model)
        except Exception as e:  # noqa: BLE001
            raise VoiceError(f"Couldn't load speech model {self.model!r}: {e}") from e

        self._backend = backend
        self._loaded = loaded
        return backend, loaded

    def transcribe(self, audio_b64: str, mime: str) -> str:
        raw, suffix = decode_audio(audio_b64, mime)
        with self._lock:
            backend, model = self._ensure_model()
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix="vibe2knob-voice-", suffix=suffix, delete=False
                ) as f:
                    tmp_path = f.name
                    f.write(raw)
                text = self._run_backend(backend, model, tmp_path)
            finally:
                if tmp_path:
                    try:
                        os.unlink(tmp_path)
                    except FileNotFoundError:
                        pass

        if not text:
            raise VoiceError("Didn't catch any speech.")
        return text

    @staticmethod
    def _run_backend(backend: str, model: Any, path: str) -> str:
        try:
            if backend == "faster_whisper":
                segments, _info = model.transcribe(path, vad_filter=True)
                parts = [s.text.strip() for s in segments if getattr(s, "text", None) and s.text.strip()]
                return " ".join(parts).strip()
            result = model.transcribe(path)
            if isinstance(result, dict):
                return str(result.get("text") or "").strip()
            return str(result or "").strip()
        except VoiceError:
            raise
        except Exception as e:  # noqa: BLE001
            raise VoiceError(f"Transcription failed: {e}") from e


class FakeTranscriber:
    """A canned transcriber for tests and `vibe2knob panel --fake`."""

    def __init__(
        self,
        transcript: str = "make the pad wider",
        error: str | None = None,
        available: bool = True,
        model: str = "fake",
        reason: str | None = None,
    ) -> None:
        self.transcript = transcript
        self.error = error
        self.available = available
        self.model = model
        self.reason = reason
        self.calls: list[dict[str, Any]] = []

    def status(self) -> VoiceStatus:
        if not self.available:
            return VoiceStatus(available=False, reason=self.reason or UNAVAILABLE_REASON, model=None)
        return VoiceStatus(available=True, reason=None, model=self.model)

    def transcribe(self, audio_b64: str, mime: str) -> str:
        raw, suffix = decode_audio(audio_b64, mime)
        self.calls.append({"audio": raw, "mime": mime, "suffix": suffix})
        if not self.available:
            raise VoiceError(self.error or self.reason or UNAVAILABLE_REASON)
        if self.error is not None:
            raise VoiceError(self.error)
        text = self.transcript.strip()
        if not text:
            raise VoiceError("Didn't catch any speech.")
        return text


def default_transcriber() -> Transcriber:
    return WhisperTranscriber()
