"""Local speech-to-text backend and `doctor.check_voice()`."""

from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from vibe2knob import doctor, voice
from vibe2knob.protocol import VoiceStatus
from vibe2knob.store import MemoryKeys, Store
from vibe2knob.voice import (
    DEFAULT_MODEL,
    FakeTranscriber,
    MAX_AUDIO_BYTES,
    Transcriber,
    VoiceError,
    WhisperTranscriber,
    decode_audio,
    default_transcriber,
)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# decode_audio


def test_decode_audio_valid_and_data_uri():
    payload = b"RIFF\x00\x00\x00\x00WAVEfmt "
    raw, suffix = decode_audio(_b64(payload), "audio/wav")
    assert raw == payload
    assert suffix == ".wav"

    raw2, suffix2 = decode_audio(f"data:audio/webm;codecs=opus;base64,{_b64(payload)}", "audio/webm;codecs=opus")
    assert raw2 == payload
    assert suffix2 == ".webm"


@pytest.mark.parametrize(
    ("mime", "expected"),
    [
        ("audio/webm", ".webm"),
        ("audio/webm;codecs=opus", ".webm"),
        ("audio/wav", ".wav"),
        ("AUDIO/WAV; rate=16000", ".wav"),
        ("audio/x-wav", ".wav"),
        ("audio/mp4", ".mp4"),
        ("audio/m4a", ".m4a"),
        ("audio/x-m4a", ".m4a"),
        ("audio/ogg; codecs=opus", ".ogg"),
        ("audio/mpeg", ".mp3"),
        ("audio/mp3", ".mp3"),
        ("audio/flac", ".flac"),
        ("audio/x-flac", ".flac"),
        ("audio/x-custom-future", ".webm"),
    ],
)
def test_decode_audio_mime_mapping(mime: str, expected: str):
    raw, suffix = decode_audio(_b64(b"abc"), mime)
    assert raw == b"abc"
    assert suffix == expected


@pytest.mark.parametrize("bad_mime", ["", "text/plain", "video/mp4", "application/octet-stream", "audio/"])
def test_decode_audio_rejects_non_audio_mime(bad_mime: str):
    with pytest.raises(VoiceError, match="Unsupported audio format"):
        decode_audio(_b64(b"abc"), bad_mime)


@pytest.mark.parametrize("empty_payload", ["", "   ", "data:audio/webm;base64,", "data:audio/wav;base64,   "])
def test_decode_audio_rejects_empty(empty_payload: str):
    with pytest.raises(VoiceError, match="No audio"):
        decode_audio(empty_payload, "audio/webm")


@pytest.mark.parametrize(
    "bad_b64",
    [
        "not!valid@base64",
        "abc",  # invalid padding/length
        "SGVs bG8=",  # internal whitespace fails strict validation
        "data:audio/wav,not-marked-base64",
    ],
)
def test_decode_audio_rejects_bad_base64(bad_b64: str):
    with pytest.raises(VoiceError):
        decode_audio(bad_b64, "audio/wav")


def test_decode_audio_size_limit(monkeypatch):
    monkeypatch.setattr(voice, "MAX_AUDIO_BYTES", 10)
    raw, _ = decode_audio(_b64(b"x" * 10), "audio/wav")
    assert len(raw) == 10

    with pytest.raises(VoiceError, match="too large"):
        decode_audio(_b64(b"x" * 11), "audio/wav")


def test_max_audio_bytes_is_10_mib():
    assert MAX_AUDIO_BYTES == 10 * 1024 * 1024


# WhisperTranscriber.status & model config


def test_whisper_model_env_and_override(monkeypatch):
    monkeypatch.delenv("VIBE2KNOB_WHISPER_MODEL", raising=False)
    assert WhisperTranscriber().model == DEFAULT_MODEL == "base.en"

    monkeypatch.setenv("VIBE2KNOB_WHISPER_MODEL", "small.en")
    assert WhisperTranscriber().model == "small.en"
    assert WhisperTranscriber(model="tiny.en").model == "tiny.en"


def test_whisper_status_when_missing(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    status = WhisperTranscriber().status()
    assert status == VoiceStatus(
        available=False,
        reason="Install vibe2knob[voice] for speech input.",
        model=None,
    )


@pytest.mark.parametrize("installed", ["faster_whisper", "whisper"])
def test_whisper_status_when_installed(monkeypatch, installed: str):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == installed else None)
    status = WhisperTranscriber(model="small.en").status()
    assert status == VoiceStatus(available=True, reason=None, model="small.en")


# WhisperTranscriber.transcribe


def _install_fake_faster_whisper(monkeypatch, transcribe_fn):
    init_calls: list[tuple[str, str, str]] = []

    class FakeWhisperModel:
        def __init__(self, model_name: str, device: str = "auto", compute_type: str = "int8"):
            init_calls.append((model_name, device, compute_type))

        def transcribe(self, path: str, **kwargs):
            return transcribe_fn(path, kwargs)

    mod = ModuleType("faster_whisper")
    mod.WhisperModel = FakeWhisperModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", mod)
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "faster_whisper" else None
    )
    return init_calls


def test_whisper_transcribe_faster_whisper_success_and_cleanup(monkeypatch):
    seen_paths: list[Path] = []
    seen_bytes: list[bytes] = []
    seen_kwargs: list[dict] = []

    def fake_transcribe(path: str, kwargs: dict):
        p = Path(path)
        assert p.is_file()
        seen_paths.append(p)
        seen_bytes.append(p.read_bytes())
        seen_kwargs.append(kwargs)
        segments = iter([SimpleNamespace(text="  make the pad "), SimpleNamespace(text="wider  ")])
        return segments, SimpleNamespace(language="en")

    init_calls = _install_fake_faster_whisper(monkeypatch, fake_transcribe)
    t = WhisperTranscriber(model="base.en")

    text1 = t.transcribe(_b64(b"audio-one"), "audio/webm;codecs=opus")
    text2 = t.transcribe(_b64(b"audio-two"), "audio/wav")

    assert text1 == "make the pad wider"
    assert text2 == "make the pad wider"
    # Model is lazy-loaded once and cached across calls.
    assert init_calls == [("base.en", "auto", "int8")]
    assert seen_kwargs == [{"vad_filter": True}, {"vad_filter": True}]
    assert seen_bytes == [b"audio-one", b"audio-two"]
    assert seen_paths[0].suffix == ".webm"
    assert seen_paths[1].suffix == ".wav"
    # Temp files are always deleted after transcription.
    assert not seen_paths[0].exists()
    assert not seen_paths[1].exists()


def test_whisper_transcribe_empty_speech_raises_and_cleans_up(monkeypatch):
    seen_paths: list[Path] = []

    def fake_transcribe(path: str, kwargs: dict):
        seen_paths.append(Path(path))
        return iter([SimpleNamespace(text="   ")]), None

    _install_fake_faster_whisper(monkeypatch, fake_transcribe)
    t = WhisperTranscriber()

    with pytest.raises(VoiceError, match="Didn't catch any speech."):
        t.transcribe(_b64(b"silence"), "audio/webm")

    assert len(seen_paths) == 1
    assert not seen_paths[0].exists()


def test_whisper_transcribe_backend_error_raises_and_cleans_up(monkeypatch):
    seen_paths: list[Path] = []

    def fake_transcribe(path: str, kwargs: dict):
        seen_paths.append(Path(path))
        raise RuntimeError("corrupt stream")

    _install_fake_faster_whisper(monkeypatch, fake_transcribe)
    t = WhisperTranscriber()

    with pytest.raises(VoiceError, match="corrupt stream"):
        t.transcribe(_b64(b"broken"), "audio/webm")

    assert len(seen_paths) == 1
    assert not seen_paths[0].exists()


def test_whisper_transcribe_missing_backend_raises(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    t = WhisperTranscriber()
    with pytest.raises(VoiceError, match=r"vibe2knob\[voice\]"):
        t.transcribe(_b64(b"hello"), "audio/webm")


def test_whisper_transcribe_fallback_openai_whisper(monkeypatch):
    seen_paths: list[Path] = []
    loaded: list[str] = []

    class FakeOpenAIModel:
        def transcribe(self, path: str):
            p = Path(path)
            assert p.is_file()
            seen_paths.append(p)
            return {"text": "  add some chorus  "}

    mod = ModuleType("whisper")
    mod.load_model = lambda name: (loaded.append(name), FakeOpenAIModel())[1]  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "whisper", mod)
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "whisper" else None
    )

    t = WhisperTranscriber(model="tiny.en")
    assert t.transcribe(_b64(b"hello"), "audio/ogg") == "add some chorus"
    assert loaded == ["tiny.en"]
    assert seen_paths[0].suffix == ".ogg"
    assert not seen_paths[0].exists()


# FakeTranscriber & default_transcriber


def test_fake_transcriber_behavior():
    fake = FakeTranscriber()
    assert isinstance(fake, Transcriber)
    assert fake.status() == VoiceStatus(available=True, reason=None, model="fake")

    text = fake.transcribe(_b64(b"abc"), "audio/webm;codecs=opus")
    assert text == "make the pad wider"
    assert fake.calls == [{"audio": b"abc", "mime": "audio/webm;codecs=opus", "suffix": ".webm"}]

    # Still validates malformed audio even in fake mode.
    with pytest.raises(VoiceError):
        fake.transcribe("!!!", "audio/webm")
    with pytest.raises(VoiceError):
        fake.transcribe(_b64(b"abc"), "text/plain")
    assert len(fake.calls) == 1

    failing = FakeTranscriber(error="mic disconnected")
    with pytest.raises(VoiceError, match="mic disconnected"):
        failing.transcribe(_b64(b"abc"), "audio/wav")

    unavailable = FakeTranscriber(available=False)
    assert unavailable.status().available is False
    with pytest.raises(VoiceError):
        unavailable.transcribe(_b64(b"abc"), "audio/wav")


def test_default_transcriber():
    t = default_transcriber()
    assert isinstance(t, WhisperTranscriber)
    assert isinstance(t, Transcriber)


# doctor.check_voice


def test_doctor_check_voice_installed_and_missing(monkeypatch):
    monkeypatch.delenv("VIBE2KNOB_WHISPER_MODEL", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    missing = doctor.check_voice()
    assert missing == doctor.Check(
        doctor.INFO,
        "Voice",
        "not installed (optional; install 'vibe2knob[voice]' for speech input)",
    )

    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name: object() if name == "faster_whisper" else None
    )
    installed = doctor.check_voice()
    assert installed == doctor.Check(doctor.OK, "Voice", "local Whisper (base.en)")


def test_doctor_run_checks_includes_voice(tmp_path, monkeypatch):
    lib = tmp_path / "User Library"
    lib.mkdir()
    store = Store(tmp_path / "data", keys=MemoryKeys())
    monkeypatch.setattr(doctor, "check_live", lambda port: doctor.Check(doctor.OK, "Live"))
    checks = doctor.run_checks(store, library=lib)
    assert any(c.name == "Voice" for c in checks)
