"""Display strings for values Live doesn't give one for, measured on Live 11.

AbletonOSC returns a device parameter's display string ("2.50 kHz") but not the mixer's:
volume, pan and sends come back as raw floats. The tables here follow Ableton Live's mixer
fader and send curves (0.85 = 0.0 dB, 1.0 = +6.0 dB on volume; 1.0 = 0.0 dB on sends),
and can be refined from scripts/probe_writes.py.
"""

import math

# Raw fader value -> dB, as Live's mixer volume fader shows it (piecewise linear knots).
VOLUME_DB = [
    (0.00, float("-inf")),
    (0.02, -66.0),
    (0.05, -55.0),
    (0.10, -46.0),
    (0.20, -36.0),
    (0.30, -28.0),
    (0.40, -20.0),
    (0.50, -14.0),
    (0.60, -10.0),
    (0.70, -6.0),
    (0.775, -3.0),
    (0.85, 0.0),
    (0.925, 3.0),
    (1.00, 6.0),
]

# Raw send knob value -> dB (0.0 = -inf dB, 1.0 = 0.0 dB).
SEND_DB = [
    (0.00, float("-inf")),
    (0.05, -55.0),
    (0.15, -38.0),
    (0.25, -24.0),
    (0.40, -16.0),
    (0.50, -12.0),
    (0.65, -8.0),
    (0.75, -6.0),
    (0.875, -3.0),
    (1.00, 0.0),
]


def volume_to_db(value, send=False):
    """Raw fader/send level (0..1) -> dB float (or -inf at 0)."""
    table = SEND_DB if send else VOLUME_DB
    if not table:
        return None
    raw = float(value)
    if math.isnan(raw):
        raise ValueError("Volume value cannot be NaN.")
    v = max(0.0, min(1.0, raw))
    if v <= 0.0:
        return float("-inf")
    for (r0, d0), (r1, d1) in zip(table, table[1:]):
        if v <= r1:
            if d0 == float("-inf"):
                return d1
            t = (v - r0) / (r1 - r0)
            return d0 + t * (d1 - d0)
    return table[-1][1]


def db_to_volume(db, send=False):
    """Target dB -> raw fader/send value in 0..1."""
    table = SEND_DB if send else VOLUME_DB
    val = float(db)
    if math.isnan(val):
        raise ValueError("dB value cannot be NaN.")
    if val == float("-inf") or val <= -70.0:
        return 0.0
    finite = [(r, d) for r, d in table if d != float("-inf")]
    if val <= finite[0][1]:
        return finite[0][0]
    if val >= finite[-1][1]:
        return finite[-1][0]
    for (r0, d0), (r1, d1) in zip(finite, finite[1:]):
        if val <= d1:
            t = (val - d0) / (d1 - d0)
            return r0 + t * (r1 - r0)
    return finite[-1][0]


def volume_display(value, send=False):
    """Live's text for a raw volume or send level, like "-6.0 dB", or "-inf dB"."""
    db = volume_to_db(value, send=send)
    if db is None:
        return None
    if db == float("-inf"):
        return "-inf dB"
    if abs(db) < 0.05:
        return "0.0 dB"
    sign = "+" if db > 0 else ""
    return f"{sign}{db:.1f} dB"


def parameter_display(class_name, param, value):
    """A device parameter's display string for `value`, for FakeLive.

    Uses the probe's measured curve for stock devices when there is one (the nearest
    measured point), else a plain number. `param` is a track-state parameter dict.
    """
    curve = _CURVES.get((class_name, param.get("name")))
    if curve:
        return min(curve, key=lambda point: abs(point[0] - value))[1]
    if param.get("is_quantized"):
        return str(int(round(value)))
    return f"{value:.2f}"


# (class_name, parameter name) -> [(raw, display)]. Filled from the probe.
_CURVES = {}
