"""Do mode actions: propose, validate, apply, skip and undo changes to Live.

Every action goes through the same pipeline whether it came from the model's
`propose_actions` tool (in Do mode) or from the user clicking Apply on a Teach step card
(`step.apply`):

1. Propose: resolve track, device (top-level only) and parameter against Live, read the
   current value (`before_raw`, `before`) and compute the target (`after_raw`, `after`).
   If anything can't be resolved, return a failed action with an explanation in `note`
   rather than guessing.
2. Apply: re-read Live's current value right before writing (so undo restores the true
   prior state), run the LiveBridge setter, and record the read-back value (`applied_raw`,
   `after`).
3. Undo: check that Live still holds `applied_raw` before writing `before_raw` back. If
   the user already moved the knob in Live, refuse to overwrite their edit.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from typing import Any

from pydantic import BaseModel, Field

from live_bridge.curves import db_to_volume, volume_display, volume_to_db
from live_bridge.link import LiveError, mute_display, pan_display, took

from .advice import Step
from .protocol import Action, ActionKind, ActionStatus, TrackRef
from .session import SessionSummary
from .state import Device, Parameter, TrackState
from .stock_devices import canonical

log = logging.getLogger("vibe2knob.actions")

MAX_ACTIONS = 8


def _new_action_id() -> str:
    return "act_" + uuid.uuid4().hex[:10]


class StoredAction(BaseModel):
    """One Do-mode action, saved on an AssistantTurn with the internal ids and raw values
    needed to apply and safely undo it."""

    id: str = Field(default_factory=_new_action_id)
    kind: ActionKind
    track: TrackRef
    device: str | None = None
    send: str | None = None
    parameter: str | None = None
    before: str | None = None
    after: str
    status: ActionStatus = "proposed"
    note: str | None = None

    # Execution & undo metadata (kept on the hub, never sent on the wire).
    track_index: int
    device_index: int | None = None
    send_index: int | None = None
    parameter_index: int | None = None
    before_raw: float | bool | None = None
    after_raw: float | bool | None = None
    applied_raw: float | bool | None = None

    def as_protocol(self) -> Action:
        return Action(
            id=self.id,
            kind=self.kind,
            track=self.track,
            device=self.device,
            send=self.send,
            parameter=self.parameter,
            before=self.before,
            after=self.after,
            status=self.status,
            note=self.note,
        )


# Value parsing helpers

_NUM_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)")
_UNITS = r"kHz|Hz|dB|ms|st|ct|s|%"
_RANGE_RE = re.compile(
    rf"([+-]?\d+(?:\.\d+)?)\s*(?:to|[-–—])\s*([+-]?\d+(?:\.\d+)?)\s*({_UNITS})?(?![A-Za-z])",
    re.IGNORECASE,
)
_SINGLE_RE = re.compile(rf"([+-]?\d+(?:\.\d+)?)\s*({_UNITS})?(?![A-Za-z])", re.IGNORECASE)
_UNIT_HEAD_RE = re.compile(rf"^({_UNITS})(?![A-Za-z])", re.IGNORECASE)
_PAN_LR_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([LR])$", re.IGNORECASE)
_SEND_LETTER_RE = re.compile(r"^([A-Za-z])(?:\b|[-_\s].*)?$")


def _finite(val: float, label: str = "Value") -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{label} must be a finite number, not {val!r}.")
    return f


def parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("on", "true", "1", "yes", "enable", "enabled", "mute", "muted", "solo", "soloed"):
        return True
    if text in ("off", "false", "0", "no", "disable", "disabled", "unmute", "unmuted", "unsolo"):
        return False
    # Handle compound toggle strings like "On, 120 Hz" or "Off, 120 Hz".
    head = re.split(r"[\s,;]+", text, maxsplit=1)[0]
    if head in ("on", "true", "enable", "enabled"):
        return True
    if head in ("off", "false", "disable", "disabled"):
        return False
    raise ValueError(f"Expected on or off, not {value!r}.")


def parse_pan(value: Any) -> tuple[float, str]:
    """Parse pan text ("C", "25L", "50R") or float (-1..1) -> (raw, display)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raw = max(-1.0, min(1.0, _finite(value, "Pan")))
        return raw, pan_display(raw)
    text = str(value).strip()
    low = text.lower()
    if low in ("c", "center", "centre", "0", "0c", "middle"):
        return 0.0, "C"
    m = _PAN_LR_RE.match(text)
    if m:
        amt = min(50.0, float(m.group(1)))
        sign = -1.0 if m.group(2).upper() == "L" else 1.0
        raw = sign * (amt / 50.0)
        return raw, pan_display(raw)
    try:
        raw = max(-1.0, min(1.0, _finite(float(text), "Pan")))
        return raw, pan_display(raw)
    except ValueError as e:
        raise ValueError(f"Couldn't read pan value {value!r} (use e.g. '25L', 'C', '30R').") from e


def parse_send_ref(ref: Any) -> tuple[int, str]:
    """Parse a send name or index ("A", "A-Reverb", 0) -> (send_index, label)."""
    if isinstance(ref, int) and not isinstance(ref, bool):
        if ref < 0:
            raise ValueError(f"Send index must be >= 0, not {ref}.")
        letter = chr(ord("A") + ref) if ref < 26 else str(ref)
        return ref, letter
    text = str(ref).strip()
    if not text:
        raise ValueError("Missing send name (e.g. 'A' or 'A-Reverb').")
    if text.isdigit():
        idx = int(text)
        letter = chr(ord("A") + idx) if idx < 26 else text
        return idx, letter
    # Strip optional leading "Send "
    cleaned = re.sub(r"^send\s+", "", text, flags=re.IGNORECASE).strip()
    m = _SEND_LETTER_RE.match(cleaned)
    if m:
        letter = m.group(1).upper()
        return ord(letter) - ord("A"), cleaned
    raise ValueError(f"Couldn't tell which send {ref!r} is (use e.g. 'A' or 'A-Reverb').")


def parse_volume_target(
    value: Any,
    *,
    before_raw: float | None = None,
    delta_db: float | None = None,
    send: bool = False,
) -> tuple[float, str, str | None]:
    """Parse a target volume/send level -> (raw 0..1, display, note)."""
    note: str | None = None
    if delta_db is not None:
        delta = _finite(delta_db, "delta_db")
        if before_raw is None:
            raise ValueError("Can't apply a relative dB change without knowing the current level.")
        cur_db = volume_to_db(before_raw, send=send)
        if cur_db == float("-inf") and delta <= 0:
            return 0.0, "-inf dB", None
        if cur_db is None or cur_db == float("-inf"):
            cur_db = -60.0
        target_db = cur_db + delta
        max_db = 0.0 if send else 6.0
        if target_db > max_db:
            target_db = max_db
            note = f"Clamped to {max_db:+.1f} dB (Live's maximum)."
        raw = db_to_volume(target_db, send=send)
        return raw, volume_display(raw, send=send) or f"{raw:.2f}", note

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = _finite(value, "Level")
        if 0.0 <= num <= 1.0:
            return num, volume_display(num, send=send) or f"{num:.2f}", None
        # Treat negative floats (or >1 up to 6) as dB.
        max_db = 0.0 if send else 6.0
        if num > max_db:
            num = max_db
            note = f"Clamped to {max_db:+.1f} dB (Live's maximum)."
        raw = db_to_volume(num, send=send)
        return raw, volume_display(raw, send=send) or f"{raw:.2f}", note

    text = str(value).strip()
    low = text.lower()
    if low in ("-inf", "-inf db", "inf", "off", "silent", "silence", "0%"):
        return 0.0, "-inf dB", None
    if low.endswith("%"):
        m = _NUM_RE.search(text)
        if not m:
            raise ValueError(f"Couldn't read level {value!r}.")
        pct = max(0.0, min(100.0, float(m.group(1))))
        raw = pct / 100.0
        return raw, volume_display(raw, send=send) or f"{pct:.0f} %", None
    if "db" in low:
        m = _NUM_RE.search(text)
        if not m:
            raise ValueError(f"Couldn't read dB level {value!r}.")
        db = float(m.group(1))
        max_db = 0.0 if send else 6.0
        if db > max_db:
            db = max_db
            note = f"Clamped to {max_db:+.1f} dB (Live's maximum)."
        raw = db_to_volume(db, send=send)
        return raw, volume_display(raw, send=send) or f"{raw:.2f}", note
    try:
        num = _finite(float(text), "Level")
    except ValueError as e:
        raise ValueError(f"Couldn't read level {value!r} (use e.g. '-6 dB' or 0.7).") from e
    if 0.0 <= num <= 1.0:
        return num, volume_display(num, send=send) or f"{num:.2f}", None
    max_db = 0.0 if send else 6.0
    if num > max_db:
        num = max_db
        note = f"Clamped to {max_db:+.1f} dB (Live's maximum)."
    raw = db_to_volume(num, send=send)
    return raw, volume_display(raw, send=send) or f"{raw:.2f}", note


def _clean_target_text(text: str) -> str:
    """Strip trailing notes like '(currently 30 %)' or 'On, 120 Hz' prefixes for parsing."""
    return re.sub(r"\([^)]*\)", "", text).strip()


def _extract_number_and_unit(text: str) -> tuple[float | None, str]:
    """Extract a target number (midpoint if given a range like '120-140 %') and unit."""
    cleaned = _clean_target_text(text)
    rm = _RANGE_RE.search(cleaned)
    if rm:
        a, b = float(rm.group(1)), float(rm.group(2))
        unit = (rm.group(3) or "").strip()
        if not unit:
            tail = cleaned[rm.end():].strip()
            um = _UNIT_HEAD_RE.match(tail)
            if um:
                unit = um.group(1)
        return (a + b) / 2.0, unit
    m = _SINGLE_RE.search(cleaned)
    if m:
        return float(m.group(1)), (m.group(2) or "").strip()
    return None, ""


def _clamp(val: float, low: float, high: float) -> tuple[float, str | None]:
    val = _finite(val)
    if val < low:
        return low, f"Clamped to parameter minimum ({low:g})."
    if val > high:
        return high, f"Clamped to parameter maximum ({high:g})."
    return val, None


def parse_parameter_target(
    param: dict | Parameter,
    value: Any,
    raw_value: float | None = None,
) -> tuple[float, str, str | None]:
    """Convert a requested target value for a device parameter into (raw, display_preview, note)."""
    p = param.model_dump() if isinstance(param, Parameter) else dict(param)
    low = float(p["min"]) if p.get("min") is not None else 0.0
    high = float(p["max"]) if p.get("max") is not None else 1.0
    is_q = bool(p.get("is_quantized"))
    cur_val = p.get("value")
    cur_disp = str(p.get("display") or "")
    cur_num, cur_unit = _extract_number_and_unit(cur_disp)
    cur_unit_low = cur_unit.lower()
    normalized = low == 0.0 and high == 1.0

    if raw_value is not None:
        raw = _finite(raw_value, "raw_value")
        if is_q:
            raw = float(round(raw))
        raw, note = _clamp(raw, low, high)
        shown = str(value).strip() if value is not None and str(value).strip() else f"{raw:g}"
        return raw, shown, note

    # Boolean / toggle quantized parameter (0..1): never fall through to clamp arbitrary numbers.
    if is_q and normalized:
        b = parse_bool(value)
        return (1.0 if b else 0.0), ("On" if b else "Off"), None

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = _finite(value)
        if is_q:
            num = float(round(num))
        raw, note = _clamp(num, low, high)
        return raw, f"{raw:g}", note

    text = str(value).strip()
    num, unit = _extract_number_and_unit(text)
    if num is None:
        raise ValueError(f"Couldn't read a value for {p.get('name', 'parameter')} from {value!r}.")

    unit_low = unit.lower()
    note: str | None = None

    if is_q:
        raw, note = _clamp(float(round(num)), low, high)
        return raw, _clean_target_text(text) or f"{raw:g}", note

    if unit_low == "%":
        if cur_unit == "%" and isinstance(cur_val, (int, float)) and abs(float(cur_val)) > 1e-4 and cur_num:
            scale = cur_num / float(cur_val)
            raw = num / scale
        elif low == 0.0 and high <= 4.0:
            raw = num / 100.0
        else:
            raw = num
        raw, note = _clamp(raw, low, high)
        return raw, f"{num:g} %", note

    # Normalized 0..1 dB parameter (e.g. Compressor Threshold): handle BEFORE `low <= num <= high`
    # so "0 dB" maps to 1.0 (0 dB), not 0.0 (-inf dB).
    if normalized and unit_low == "db" and cur_unit_low == "db":
        raw = db_to_volume(num, send=True)
        raw, note = _clamp(raw, low, high)
        return raw, f"{num:g} dB", note

    if unit_low in ("hz", "khz"):
        hz = num * 1000.0 if unit_low == "khz" else num
        if high >= 100.0:
            raw, note = _clamp(hz, low, high)
            return raw, f"{num:g} {unit}", note
        cur_hz = (cur_num * 1000.0 if cur_unit_low == "khz" else cur_num) if cur_num is not None else None
        # Only use Live's 20 Hz..20 kHz audio-frequency log curve for audio-band frequency params,
        # not sub-15 Hz LFO/chorus rates.
        if normalized and (cur_hz is None or cur_hz >= 15.0) and hz >= 15.0:
            hz_clamped = max(20.0, min(20000.0, hz))
            norm = math.log(hz_clamped / 20.0) / math.log(20000.0 / 20.0)
            raw, note = _clamp(norm, low, high)
            return raw, f"{num:g} {unit}", note
        raise ValueError(
            f'Can\'t map "{text}" to a normalized 0..1 value for {p.get("name", "parameter")} '
            "without raw_value."
        )

    # Normalized 0..1 time/pitch parameters (ms, s, st, ct) use non-linear device curves:
    # refuse to guess rather than slamming the knob to 1.0 or writing seconds as raw 0..1.
    if normalized and unit_low in ("ms", "s", "st", "ct"):
        raise ValueError(
            f'Can\'t map "{text}" to a normalized 0..1 value for {p.get("name", "parameter")} '
            "without raw_value."
        )

    # Direct numeric unit (dB, ms, s, st, etc. where min..max is in native units) or unitless
    if low <= num <= high:
        shown = f"{num:g} {unit}".strip() if unit else f"{num:g}"
        return num, shown, None

    raw, note = _clamp(num, low, high)
    shown = f"{num:g} {unit}".strip() if unit else f"{raw:g}"
    return raw, shown, note


# Resolution helpers

def _find_track(
    name: str | None,
    summary: SessionSummary | None,
    tracks: list[TrackState],
    default_track: TrackState | None = None,
) -> tuple[TrackRef | None, str | None]:
    """Resolve a track name to a TrackRef, or (None, error_message)."""
    if not name:
        if default_track is not None and default_track.track.index is not None:
            t = default_track.track
            return TrackRef(index=t.index, name=t.name, type=t.type, color=t.color,
                            devices=[d.name for d in t.devices]), None
        if len(tracks) == 1 and tracks[0].track.index is not None:
            t = tracks[0].track
            return TrackRef(index=t.index, name=t.name, type=t.type, color=t.color,
                            devices=[d.name for d in t.devices]), None
        return None, "No track was named for this action."

    want = name.strip().strip('"')
    candidates: list[TrackRef] = []
    if summary is not None:
        candidates = [
            TrackRef(index=t.index, name=t.name, type=t.type, color=t.color, devices=list(t.devices))
            for t in summary.tracks
        ]
    else:
        for s in tracks:
            if s.track.index is not None:
                candidates.append(
                    TrackRef(index=s.track.index, name=s.track.name, type=s.track.type,
                             color=s.track.color, devices=[d.name for d in s.track.devices])
                )
    for pred in (
        lambda t: t.name == want,
        lambda t: t.name.casefold() == want.casefold(),
        lambda t: t.name.casefold().startswith(want.casefold()),
    ):
        hits = [t for t in candidates if pred(t)]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            names = ", ".join(f'"{t.name}"' for t in hits)
            return None, f'Track name "{want}" is ambiguous: {names}.'
    return None, f'No track named "{want}" in this session.'


def _find_top_device(devices: list[Device], want: str) -> tuple[int | None, Device | None, str | None]:
    """Match a top-level device by name or stock canonical name. Rejects rack-nested devices."""
    target = want.strip()
    for pred in (
        lambda d: d.name == target,
        lambda d: d.name.casefold() == target.casefold(),
        lambda d: (canonical(d.class_name) or canonical(d.name) or "").casefold() == target.casefold(),
    ):
        hits = [(d.index if d.index is not None else i, d) for i, d in enumerate(devices) if pred(d)]
        if len(hits) == 1:
            return hits[0][0], hits[0][1], None
        if len(hits) > 1:
            return None, None, f'More than one device matches "{target}" on this track.'
    # Recursively check nested rack chains so we can give a helpful message.
    def find_nested(devs: list[Device], trail: str) -> str | None:
        for d in devs:
            for chain in d.chains:
                here = f"{trail}{d.name} ({chain.name})"
                for inner in chain.devices:
                    inner_canon = canonical(inner.class_name) or canonical(inner.name) or ""
                    if inner.name.casefold() == target.casefold() or inner_canon.casefold() == target.casefold():
                        return (
                            f'"{inner.name}" is inside {here}; AbletonOSC can only '
                            "adjust top-level devices and rack macros."
                        )
                nested = find_nested(chain.devices, f"{here} > ")
                if nested:
                    return nested
        return None

    nested_err = find_nested(devices, "")
    if nested_err:
        return None, None, nested_err
    return None, None, f'No device named "{target}" on this track.'


def _find_parameter(params: list[dict], want: str) -> tuple[dict | None, str | None]:
    target = want.strip()
    for pred in (
        lambda p: p["name"] == target,
        lambda p: p["name"].casefold() == target.casefold(),
        lambda p: target.casefold() in p["name"].casefold(),
    ):
        hits = [p for p in params if pred(p)]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            names = ", ".join(p["name"] for p in hits[:4])
            return None, f'Parameter "{target}" is ambiguous ({names}).'
    return None, f'No parameter named "{target}" on this device.'


def _load_track_state(track_index: int, live, tracks: list[TrackState]) -> TrackState | None:
    if live is not None:
        try:
            raw = live.track_state(track_index)
            return raw if isinstance(raw, TrackState) else TrackState.model_validate(raw)
        except Exception:  # noqa: BLE001 - fall back to snapshot if Live read fails
            pass
    for s in tracks:
        if s.track.index == track_index:
            return s
    return None


def _fail_action(
    kind: ActionKind,
    track: TrackRef,
    after: str,
    note: str,
    *,
    device: str | None = None,
    send: str | None = None,
    parameter: str | None = None,
) -> StoredAction:
    return StoredAction(
        kind=kind,
        track=track,
        device=device,
        send=send,
        parameter=parameter,
        before=None,
        after=after,
        status="failed",
        note=note,
        track_index=track.index,
    )


def propose_action(
    spec: dict,
    live,
    summary: SessionSummary | None,
    tracks: list[TrackState],
    default_track: TrackState | None = None,
) -> StoredAction:
    """Resolve one proposed action against Live/snapshots into a StoredAction."""
    kind: ActionKind = spec["kind"]
    track_name = spec.get("track")
    track_ref, err = _find_track(track_name, summary, tracks, default_track)
    raw_value = spec.get("raw_value")
    value = spec.get("value")
    delta_db = spec.get("delta_db")
    fallback_after = str(value) if value is not None else (
        f"{delta_db:+g} dB" if delta_db is not None else "?"
    )

    if track_ref is None:
        placeholder = TrackRef(index=-1, name=str(track_name or "Unknown"), type="audio")
        return _fail_action(
            kind, placeholder, fallback_after, err or "Track not found.",
            device=spec.get("device"), send=spec.get("send"), parameter=spec.get("parameter"),
        )

    state = _load_track_state(track_ref.index, live, tracks)
    mixer = state.track.mixer if state and state.track.mixer else None

    try:
        if kind in ("mute", "solo"):
            target_val = value if value is not None else raw_value
            target = parse_bool(target_val)
            before_raw = getattr(mixer, kind, None) if mixer else None
            before = mute_display(before_raw) if before_raw is not None else None
            return StoredAction(
                kind=kind,
                track=track_ref,
                before=before,
                after=mute_display(target),
                track_index=track_ref.index,
                before_raw=bool(before_raw) if before_raw is not None else None,
                after_raw=target,
            )

        if kind == "volume":
            before_raw = mixer.volume if mixer else None
            before = volume_display(before_raw) if before_raw is not None else None
            target_val = value if value is not None else raw_value
            after_raw, after, note = parse_volume_target(
                target_val, before_raw=before_raw, delta_db=delta_db, send=False,
            )
            return StoredAction(
                kind=kind,
                track=track_ref,
                before=before,
                after=after,
                note=note,
                track_index=track_ref.index,
                before_raw=before_raw,
                after_raw=after_raw,
            )

        if kind == "pan":
            before_raw = mixer.panning if mixer else None
            before = pan_display(before_raw) if before_raw is not None else None
            target_val = value if value is not None else raw_value
            after_raw, after = parse_pan(target_val)
            return StoredAction(
                kind=kind,
                track=track_ref,
                before=before,
                after=after,
                track_index=track_ref.index,
                before_raw=before_raw,
                after_raw=after_raw,
            )

        if kind == "send":
            send_ref = spec.get("send")
            send_index, send_label = parse_send_ref(send_ref)
            before_raw: float | None = None
            before: str | None = None
            if live is not None and hasattr(live, "get_send"):
                try:
                    cur = live.get_send(track_ref.index, send_index)
                    before_raw = float(cur["value"])
                    before = cur.get("display") or volume_display(before_raw, send=True)
                except LiveError as e:
                    return _fail_action(kind, track_ref, fallback_after, str(e), send=send_label)
            target_val = value if value is not None else raw_value
            after_raw, after, note = parse_volume_target(
                target_val, before_raw=before_raw, delta_db=delta_db, send=True,
            )
            return StoredAction(
                kind=kind,
                track=track_ref,
                send=send_label,
                before=before,
                after=after,
                note=note,
                track_index=track_ref.index,
                send_index=send_index,
                before_raw=before_raw,
                after_raw=after_raw,
            )

        if kind in ("device_on", "parameter"):
            device_name = spec.get("device")
            if not device_name:
                return _fail_action(kind, track_ref, fallback_after, "No device was named.")
            if state is None:
                return _fail_action(
                    kind, track_ref, fallback_after,
                    f'Couldn\'t read "{track_ref.name}" from Live.',
                    device=device_name, parameter=spec.get("parameter"),
                )
            dev_idx, dev, dev_err = _find_top_device(state.track.devices, device_name)
            if dev_idx is None or dev is None:
                return _fail_action(
                    kind, track_ref, fallback_after, dev_err or "Device not found.",
                    device=device_name, parameter=spec.get("parameter"),
                )

            if kind == "device_on":
                target = parse_bool(value if value is not None else raw_value)
                before_raw = 1.0 if dev.enabled else 0.0
                return StoredAction(
                    kind=kind,
                    track=track_ref,
                    device=dev.name,
                    before="On" if dev.enabled else "Off",
                    after="On" if target else "Off",
                    track_index=track_ref.index,
                    device_index=dev_idx,
                    parameter_index=0,
                    before_raw=before_raw,
                    after_raw=1.0 if target else 0.0,
                )

            param_name = spec.get("parameter")
            if not param_name:
                return _fail_action(
                    kind, track_ref, fallback_after, "No parameter was named.", device=dev.name,
                )
            params: list[dict]
            if live is not None and hasattr(live, "parameter_info"):
                try:
                    info = live.parameter_info(track_ref.index, dev_idx)
                    params = list(info["parameters"])
                except Exception:  # noqa: BLE001 - fall back to track_state parameters
                    params = [p.model_dump() for p in dev.parameters]
            else:
                params = [p.model_dump() for p in dev.parameters]
            param, p_err = _find_parameter(params, param_name)
            if param is None or param.get("index") is None:
                return _fail_action(
                    kind, track_ref, fallback_after,
                    p_err or f'Parameter "{param_name}" not found.',
                    device=dev.name, parameter=param_name,
                )
            after_raw, after, note = parse_parameter_target(param, value, raw_value=raw_value)
            before_raw = float(param["value"]) if param.get("value") is not None else None
            before = param.get("display") or (f"{before_raw:g}" if before_raw is not None else None)
            return StoredAction(
                kind=kind,
                track=track_ref,
                device=dev.name,
                parameter=param["name"],
                before=before,
                after=after,
                note=note,
                track_index=track_ref.index,
                device_index=dev_idx,
                parameter_index=int(param["index"]),
                before_raw=before_raw,
                after_raw=after_raw,
            )

        return _fail_action(kind, track_ref, fallback_after, f"Unknown action kind {kind!r}.")
    except (ValueError, LiveError) as e:
        return _fail_action(
            kind, track_ref, fallback_after, str(e),
            device=spec.get("device"), send=spec.get("send"), parameter=spec.get("parameter"),
        )


def _verify_track_identity(action: StoredAction, live) -> dict:
    """Read track state and verify the track at track_index still has the expected name."""
    state = live.track_state(action.track_index)
    actual_name = state["track"].get("name")
    if actual_name and actual_name != action.track.name:
        raise LiveError(
            f'Track {action.track_index} is now "{actual_name}", not "{action.track.name}".'
        )
    return state


def _read_current(action: StoredAction, live) -> tuple[float | bool | None, str | None]:
    """Read Live's current raw value and display string, verifying track/device/param identity."""
    state = _verify_track_identity(action, live)
    if action.kind in ("mute", "solo", "volume", "pan"):
        mixer = state["track"].get("mixer", {})
        if action.kind in ("mute", "solo"):
            val = bool(mixer.get(action.kind, False))
            return val, mute_display(val)
        if action.kind == "volume":
            val = mixer.get("volume")
            return (float(val), volume_display(val)) if val is not None else (None, None)
        val = mixer.get("panning")
        return (float(val), pan_display(val)) if val is not None else (None, None)
    if action.kind == "send":
        assert action.send_index is not None
        if hasattr(live, "get_send"):
            cur = live.get_send(action.track_index, action.send_index)
            return float(cur["value"]), cur.get("display") or volume_display(cur["value"], send=True)
        return None, None
    if action.kind in ("device_on", "parameter"):
        assert action.device_index is not None and action.parameter_index is not None
        info = live.parameter_info(action.track_index, action.device_index)
        if action.device and info.get("name") and info["name"] != action.device:
            raise LiveError(
                f'Device {action.device_index} on "{action.track.name}" is now '
                f'"{info["name"]}", not "{action.device}".'
            )
        for p in info["parameters"]:
            if p.get("index") == action.parameter_index:
                if action.kind == "parameter" and action.parameter and p.get("name") != action.parameter:
                    raise LiveError(
                        f'Parameter {action.parameter_index} on {action.device} is now '
                        f'"{p.get("name")}", not "{action.parameter}".'
                    )
                val = float(p["value"])
                disp = p.get("display")
                if action.kind == "device_on":
                    disp = "On" if val >= 0.5 else "Off"
                return val, disp
        raise LiveError(f"Parameter {action.parameter_index} disappeared from Live.")
    return None, None


def _write_value(action: StoredAction, live, raw: float | bool) -> dict:
    if action.kind == "mute":
        return live.set_mute(action.track_index, bool(raw))
    if action.kind == "solo":
        return live.set_solo(action.track_index, bool(raw))
    if action.kind == "volume":
        return live.set_volume(action.track_index, float(raw))
    if action.kind == "pan":
        return live.set_panning(action.track_index, float(raw))
    if action.kind == "send":
        assert action.send_index is not None
        return live.set_send(action.track_index, action.send_index, float(raw))
    if action.kind == "device_on":
        assert action.device_index is not None
        res = live.set_device_on(action.track_index, action.device_index, bool(raw))
        res["display"] = "On" if float(res["value"]) >= 0.5 else "Off"
        return res
    if action.kind == "parameter":
        assert action.device_index is not None and action.parameter_index is not None
        return live.set_parameter(
            action.track_index, action.device_index, action.parameter_index, float(raw)
        )
    raise LiveError(f"Unsupported action kind {action.kind!r}.")


def _same_value(a: float | bool | None, b: float | bool | None) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    return took(a, b)


def apply_action(action: StoredAction, live) -> StoredAction:
    """Apply a proposed action to Live, reading back what Live took."""
    if action.status != "proposed":
        return action
    if live is None:
        return action.model_copy(update={"status": "failed", "note": "Live isn't connected."})
    if action.after_raw is None:
        return action.model_copy(update={"status": "failed", "note": "No target value to apply."})
    try:
        before_raw, before_disp = _read_current(action, live)
        res = _write_value(action, live, action.after_raw)
    except (LiveError, ValueError) as e:
        return action.model_copy(update={"status": "failed", "note": str(e)})
    return action.model_copy(update={
        "before_raw": before_raw if before_raw is not None else action.before_raw,
        "before": before_disp if before_disp is not None else action.before,
        "applied_raw": res["value"],
        "after": res.get("display") or action.after,
        "status": "applied",
        "note": action.note,
    })


def skip_action(action: StoredAction) -> StoredAction:
    if action.status != "proposed":
        return action
    return action.model_copy(update={"status": "skipped"})


def undo_action(action: StoredAction, live) -> StoredAction:
    """Restore an applied action's prior value if Live still holds what the hub set."""
    if action.status != "applied":
        return action
    if live is None:
        return action.model_copy(update={"note": "Can't undo: Live isn't connected."})
    if action.before_raw is None:
        return action.model_copy(update={"note": "Can't undo: original value wasn't recorded."})
    try:
        cur_raw, cur_disp = _read_current(action, live)
    except (LiveError, ValueError) as e:
        return action.model_copy(update={"note": f"Can't undo: {e}"})
    if action.applied_raw is not None and cur_raw is not None and not _same_value(action.applied_raw, cur_raw):
        shown = cur_disp or f"{cur_raw}"
        return action.model_copy(update={
            "note": f"Not undone: this changed in Live since vibe2knob set it (now {shown})."
        })
    try:
        _write_value(action, live, action.before_raw)
    except (LiveError, ValueError) as e:
        return action.model_copy(update={"note": f"Undo failed: {e}"})
    return action.model_copy(update={"status": "undone", "note": None})


def action_from_step(
    step: Step,
    live,
    summary: SessionSummary | None,
    tracks: list[TrackState],
    default_track: TrackState | None = None,
) -> StoredAction:
    """Turn an on-track Teach step card into a StoredAction for `step.apply`."""
    if not step.on_track or step.action in ("add_device", "remove", "reorder"):
        raise ValueError("Only changes to devices already on the track can be applied.")
    if step.chain:
        raise ValueError(
            f'"{step.device}" is inside the {step.chain} rack chain; AbletonOSC can only '
            "adjust top-level devices."
        )
    track_name = step.track
    if step.track_index is not None and summary is not None:
        found = summary.track(step.track_index)
        if found:
            # Resolve directly by index so duplicate track names never fail.
            single_summary = SessionSummary(
                live_version=summary.live_version,
                tempo=summary.tempo,
                tracks=[found],
            )
            summary = single_summary
            track_name = found.name
    if step.action in ("enable", "disable"):
        spec = {
            "kind": "device_on",
            "track": track_name,
            "device": step.device,
            "value": "on" if step.action == "enable" else "off",
        }
    elif step.action == "adjust":
        if not step.parameter or not step.value_range:
            raise ValueError("This step doesn't name a parameter and target value to apply.")
        spec = {
            "kind": "parameter",
            "track": track_name,
            "device": step.device,
            "parameter": step.parameter,
            "value": step.value_range,
        }
    else:
        raise ValueError(f"Step action {step.action!r} can't be applied automatically.")
    return propose_action(spec, live, summary, tracks, default_track)


def format_action(action: StoredAction) -> str:
    """One action as a short line for chat history."""
    target = action.track.name
    if action.kind == "send" and action.send:
        what = f'send "{action.send}"'
    elif action.kind == "device_on" and action.device:
        what = f"{action.device}"
    elif action.kind == "parameter" and action.device and action.parameter:
        what = f"{action.device} > {action.parameter}"
    else:
        what = action.kind
    change = f"{action.before} -> {action.after}" if action.before else action.after
    note = f" ({action.note})" if action.note else ""
    return f"- [{action.status}] {target} · {what}: {change}{note}"
