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

import math
import re
import uuid
from typing import Any

from pydantic import BaseModel, Field

from live_bridge.curves import db_to_volume, volume_display, volume_to_db
from live_bridge.link import LiveError, WriteUnconfirmed, mute_display, pan_display
from live_bridge.vendor.AbletonOSC.vibe2knob_api import display_number

from .advice import Step
from .protocol import Action, ActionKind, ActionStatus, TrackRef
from .session import SessionSummary
from .state import Device, Parameter, TrackState
from .stock_devices import canonical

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
    step_index: int | None = None

    # Execution & undo metadata (kept on the hub, never sent on the wire).
    track_index: int
    device_index: int | None = None
    send_index: int | None = None
    parameter_index: int | None = None
    before_raw: float | bool | None = None
    after_raw: float | bool | None = None
    applied_raw: float | bool | None = None
    session_id: str | None = None
    track_id: int | None = None
    device_id: int | None = None
    return_id: int | str | None = None
    pending_receipt: str | None = None
    pending_undo: str | None = None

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
            step_index=self.step_index,
        )

    def target(self) -> dict:
        return {
            "kind": self.kind,
            "session_id": self.session_id,
            "track_index": self.track_index,
            "track_id": self.track_id,
            "track_name": self.track.name,
            "device_index": self.device_index,
            "device_id": self.device_id,
            "device_name": self.device,
            "parameter_index": self.parameter_index,
            "parameter_name": "Device On" if self.kind == "device_on" else self.parameter,
            "send_index": self.send_index,
            "return_id": self.return_id,
            "return_name": self.send,
        }


# Value parsing helpers

_NUM_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)")
_UNITS = r"kHz|Hz|dB|ms|st|ct|s|%"
_RANGE_RE = re.compile(
    rf"([+-]?\d+(?:\.\d+)?)\s*(?:to|[-–—])\s*([+-]?\d+(?:\.\d+)?)\s*({_UNITS})?(?![A-Za-z])",
    re.IGNORECASE,
)
_PAN_LR_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([LR])$", re.IGNORECASE)
_READ_CONTEXT = object()


def write_context(live) -> dict | None:
    read = getattr(live, "write_context", None)
    if read is not None:
        try:
            return read()
        except LiveError:
            pass
    return None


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


def resolve_send(ref: str, returns: list) -> tuple[int, str, int | str]:
    """Resolve an actual return name, or an explicit send letter, in this Set."""
    def normalize(name: str) -> str:
        return " ".join(re.split(r"[-_\s]+", name.strip().casefold()))

    wanted = normalize(re.sub(r"^send\s+", "", (ref or "").strip(), flags=re.I))
    names = [(i, name, token) for i, (token, name) in enumerate(returns)]
    exact = [item for item in names if normalize(item[1]) == wanted]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        for i, name, token in names:
            letter = chr(ord("a") + i)
            actual = normalize(name)
            if wanted == letter or wanted == f"{letter} {actual}":
                return i, name, token
    raise ValueError(f"Send {ref!r} doesn't identify a unique return in this Live Set.")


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


def _parameter_label(value: Any) -> str:
    label = _clean_target_text(str(value)).replace("−", "-")
    range_match = _RANGE_RE.fullmatch(label)
    if range_match:
        start, end = float(range_match[1]), float(range_match[2])
        return f"{(start + end) / 2:g} {range_match[3] or ''}".strip()
    return label


def parse_parameter_target(
    param: dict | Parameter,
    value: Any,
    raw_value: float | None = None,
) -> tuple[float, str, str | None]:
    """Resolve a fixture parameter without a Live display converter."""
    p = param.model_dump() if isinstance(param, Parameter) else param
    low, high = p.get("min"), p.get("max")
    if low is None or high is None:
        raise ValueError(f"Live didn't report a range for {p['name']}.")
    is_quantized = p.get("is_quantized")
    current, display = p.get("value"), p.get("display") or ""
    label = _parameter_label(value)
    wanted, shown = display_number(label), display_number(display)
    if raw_value is not None or isinstance(value, (int, float)) and not isinstance(value, bool):
        raw = _finite(raw_value if raw_value is not None else value)
        if is_quantized and raw != round(raw):
            raise ValueError(f"{p['name']} requires a whole-number index.")
        if not low <= raw <= high:
            raise ValueError(f"The raw value is outside the range for {p['name']}.")
        return raw, display if raw == current and display else f"{raw:g}", None
    if current is not None and (label.casefold() == display.casefold() or wanted is not None and wanted == shown):
        return float(current), display, None
    if is_quantized:
        if low == 0 and high == 1 and display.casefold() in ("on", "off"):
            on = parse_bool(label)
            return float(on), "On" if on else "Off", None
        raise ValueError(f"Can't map {label!r} to an option for {p['name']} without Live's display conversion.")
    if wanted is not None:
        number, unit = wanted
        # Fixtures only supply one sample. Percent controls with a zero origin have
        # a conventional scale, while other units must already be in native values.
        if unit == "%" and low == 0 and shown and shown[1] == "%" and shown[0] and current:
            raw = number * float(current) / shown[0]
            if low <= raw <= high:
                return raw, f"{number:g} %", None
        elif unit == "":
            raw = number
            if low <= raw <= high:
                return raw, f"{raw:g}", None
        elif shown and shown[1] == unit and isinstance(current, (float, int)) and math.isclose(
            shown[0], current, rel_tol=0.01, abs_tol=0.01,
        ) and low <= number <= high:
            return number, label, None
    raise ValueError(f"Can't map {label!r} to a raw value for {p['name']} without Live's display conversion.")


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
    *,
    context=_READ_CONTEXT,
) -> StoredAction:
    if context is _READ_CONTEXT:
        context = write_context(live)
    action = _resolve_action(spec, live, summary, tracks, default_track, context)
    if action.status != "proposed":
        return action
    if context is None:
        if hasattr(live, "write_context"):
            action.status = "failed"
            action.note = "Live's write identities are unavailable. Update AbletonOSC with setup-live and reconnect."
        return action
    try:
        _bind_target(action, context)
        if action.kind == "parameter" and hasattr(live, "resolve_parameter_value"):
            raw = spec.get("raw_value")
            label = spec.get("value")
            if isinstance(label, (int, float)) and not isinstance(label, bool):
                raw = label if raw is None else raw
            if raw is not None:
                raw = _finite(raw)
            action.after_raw, action.after = live.resolve_parameter_value(
                action.target(), raw, _parameter_label(label),
            )
    except (LiveError, ValueError) as exc:
        action.status = "failed"
        action.note = str(exc)
    return action


def _bind_target(action: StoredAction, context: dict) -> None:
    tracks = context["tracks"]
    if not 0 <= action.track_index < len(tracks):
        raise LiveError("The target track is no longer in Live.")
    track_id, name, devices = tracks[action.track_index]
    if name != action.track.name:
        raise LiveError(f'The target track changed or moved in Live. This slot now holds "{name}".')
    action.session_id = context["session_id"]
    action.track_id = track_id
    if action.device_index is not None:
        if not 0 <= action.device_index < len(devices):
            raise LiveError("The target device is no longer in Live.")
        action.device_id = devices[action.device_index]


def _resolve_action(
    spec: dict,
    live,
    summary: SessionSummary | None,
    tracks: list[TrackState],
    default_track: TrackState | None,
    context: dict | None,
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
            send_index, send_label, return_id = resolve_send(spec.get("send"), (context or {}).get("returns", []))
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
                return_id=return_id,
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
            if hasattr(live, "resolve_parameter_value"):
                after_raw, after, note = None, fallback_after, None
            else:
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
    """Check the fixture's current bindings before a FakeLive write."""
    context = write_context(live)
    if not action.session_id or not context or context["session_id"] != action.session_id:
        raise LiveError("The Live Set changed or this action predates Set tracking. Ask for a new action.")
    current = action.model_copy()
    _bind_target(current, context)
    if current.track_id != action.track_id or current.device_id != action.device_id:
        raise LiveError("The target track or device moved in Live.")
    if action.send_index is not None:
        returns = context["returns"]
        if action.send_index >= len(returns) or returns[action.send_index] != [action.return_id, action.send]:
            raise LiveError("The target return track changed or moved in Live.")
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
    return math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-7)


def _perform_write(action: StoredAction, live, value, expected, receipt_id: str) -> dict:
    if not action.session_id or action.track_id is None:
        raise LiveError("This action predates Live Set tracking. Ask for a new action.")
    guarded = getattr(live, "guarded_write", None)
    if guarded is not None:
        return guarded(action.target(), value, expected, receipt_id)
    # FakeLive keeps the transport-free path for examples and tests.
    with live.action_lock:
        before, display = _read_current(action, live)
        if before is None:
            raise LiveError("Couldn't read the original value from Live.")
        if expected is not None and not _same_value(before, expected):
            raise LiveError("This value changed in Live. The action was left alone.")
        if _same_value(before, value):
            return {"before_raw": before, "before": display, "value": before, "display": display}
        result = _write_value(action, live, value)
        return {"before_raw": before, "before": display, **result}


def _shown_value(action: StoredAction, raw, shown: str | None) -> str:
    if shown is not None:
        return shown
    if action.kind in ("volume", "send"):
        return volume_display(raw, send=action.kind == "send") or f"{raw:g}"
    if action.kind == "pan":
        return pan_display(raw)
    if action.kind in ("mute", "solo"):
        return mute_display(raw)
    return f"{raw:g}"


def _applied(action: StoredAction, result: dict) -> StoredAction:
    return action.model_copy(update={
        "before_raw": result["before_raw"],
        "before": _shown_value(action, result["before_raw"], result.get("before")),
        "applied_raw": result["value"],
        "after": _shown_value(action, result["value"], result.get("display")),
        "status": "applied",
        "note": action.note if action.status == "proposed" else None,
        "pending_receipt": None,
    })


def apply_action(action: StoredAction, live) -> StoredAction:
    """Apply one action and keep an unacknowledged write recoverable."""
    if action.status != "proposed":
        return action
    if live is None:
        return action.model_copy(update={"status": "failed", "note": "Live isn't connected."})
    if action.after_raw is None:
        return action.model_copy(update={"status": "failed", "note": "No target value to apply."})
    receipt_id = uuid.uuid4().hex
    try:
        result = _perform_write(action, live, action.after_raw, None, receipt_id)
    except WriteUnconfirmed:
        return action.model_copy(update={
            "status": "unconfirmed", "pending_receipt": receipt_id,
            "note": "Live may have applied this change. Check its receipt before undoing.",
        })
    except (LiveError, ValueError) as exc:
        return action.model_copy(update={"status": "failed", "note": str(exc)})
    return _applied(action, result)


def skip_action(action: StoredAction) -> StoredAction:
    if action.status != "proposed":
        return action
    return action.model_copy(update={"status": "skipped"})


def undo_action(action: StoredAction, live) -> StoredAction:
    """Restore the prior value only if it is safe, resolving missing receipts first."""
    if action.status not in ("applied", "unconfirmed"):
        return action
    if live is None:
        return action.model_copy(update={"note": "Can't undo: Live isn't connected."})
    if action.pending_receipt or action.pending_undo:
        current = write_context(live)
        if not current or current["session_id"] != action.session_id:
            return action.model_copy(update={
                "note": "The original Live write session is unavailable. Check the setting in Live.",
            })
        try:
            result = live.write_receipt(action.pending_receipt or action.pending_undo)
        except LiveError as exc:
            if action.pending_receipt:
                return action.model_copy(update={
                    "status": "failed", "pending_receipt": None, "note": str(exc),
                })
            return action.model_copy(update={"pending_undo": None, "note": f"Undo failed: {exc}"})
        if result is None:
            return action.model_copy(update={"note": "Live hasn't confirmed the result. Check the value in Live."})
        if action.pending_undo:
            return _undone(action, result)
        action = _applied(action, result)
    if action.before_raw is None or action.applied_raw is None:
        return action.model_copy(update={"note": "Can't undo: the original or applied value is missing."})
    receipt_id = uuid.uuid4().hex
    try:
        result = _perform_write(action, live, action.before_raw, action.applied_raw, receipt_id)
    except WriteUnconfirmed:
        return action.model_copy(update={
            "pending_undo": receipt_id, "note": "Live hasn't confirmed Undo. Try Undo again to check the receipt.",
        })
    except (LiveError, ValueError) as exc:
        return action.model_copy(update={"note": f"Can't undo: {exc}"})
    return _undone(action, result)


def _undone(action: StoredAction, result: dict) -> StoredAction:
    if not _same_value(action.before_raw, result["value"]):
        return action.model_copy(update={
            "pending_undo": None, "applied_raw": result["value"],
            "note": "Live accepted a different value while undoing. Check the setting in Live.",
        })
    return action.model_copy(update={"status": "undone", "pending_undo": None, "note": None})


def action_from_step(
    step: Step,
    live,
    summary: SessionSummary | None,
    tracks: list[TrackState],
    default_track: TrackState | None = None,
    *,
    context=_READ_CONTEXT,
) -> StoredAction:
    """Turn an on-track Teach step card into a StoredAction for `step.apply`."""
    if not step.on_track or step.action in ("add_device", "remove", "reorder"):
        raise ValueError("Only changes to devices already on the track can be applied.")
    if step.chain:
        raise ValueError(
            f'"{step.device}" is inside the {step.chain} rack chain; AbletonOSC can only '
            "adjust top-level devices."
        )
    if context is not _READ_CONTEXT and step.track_index is None:
        raise ValueError("This step doesn't identify one Live track. Ask for an updated step.")
    track_name = step.track
    if step.track_index is not None and summary is not None:
        found = summary.track(step.track_index)
        if found is None or found.name != track_name:
            raise ValueError("The step's track moved or changed in Live. Ask for an updated step.")
        summary = SessionSummary(tracks=[found])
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
    return propose_action(spec, live, summary, tracks, default_track, context=context)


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
