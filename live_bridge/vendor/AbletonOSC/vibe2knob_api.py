"""Set-scoped, acknowledged writes for vibe2knob, executed on Live's thread."""

from collections import OrderedDict
import json
import math
import re
from uuid import uuid4


_DISPLAY_NUMBER = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+|inf))\s*(%|khz|hz|db|ms|s|st|ct)?$", re.I,
)


def display_number(text):
    match = _DISPLAY_NUMBER.fullmatch(text.strip().replace("−", "-"))
    if match is None:
        return None
    number, unit = float(match[1]), (match[2] or "").lower()
    if unit == "khz":
        return number * 1000, "hz"
    if unit == "s":
        return number * 1000, "ms"
    return number, unit


def find_parameter_value(param, label):
    """Find a raw value using Live's own display conversion. Never move the knob."""
    wanted = display_number(label)

    def matches(raw):
        shown = param.str_for_value(raw)
        return shown.strip().casefold() == label.strip().casefold() or (
            wanted is not None and display_number(shown) == wanted
        )

    current = param.value
    if matches(current):
        return current
    low, high = param.min, param.max
    if param.is_quantized and high - low <= 128:
        for raw in range(int(low), int(high) + 1):
            if matches(raw):
                return float(raw)
    elif wanted is not None and not param.is_quantized:
        left = display_number(param.str_for_value(low))
        right = display_number(param.str_for_value(high))
        if left and right and left[1] == right[1] == wanted[1]:
            ascending = left[0] < right[0]
            for raw in (low, high):
                if matches(raw):
                    return raw
            for _ in range(24):
                raw = (low + high) / 2
                shown = display_number(param.str_for_value(raw))
                if not shown or shown[1] != wanted[1]:
                    break
                if shown == wanted:
                    return raw
                if (shown[0] < wanted[0]) == ascending:
                    low = raw
                else:
                    high = raw
    raise ValueError("Live couldn't match %r for %s." % (label, param.name))


def register(server, get_song):
    api = WriteAPI(get_song)
    server.add_handler("/vibe2knob/capabilities", lambda args: (args[0], "1"))
    server.add_handler("/vibe2knob/context", api.context)
    server.add_handler("/vibe2knob/display", api.display)
    server.add_handler("/vibe2knob/write", api.write)
    server.add_handler("/vibe2knob/receipt", api.receipt)


class WriteAPI:
    def __init__(self, get_song):
        self.get_song = get_song
        self.document = None
        self.master = None
        self.session_id = None
        self.objects = []
        self.receipts = OrderedDict()

    def song(self):
        song = self.get_song()
        # The master belongs to exactly one open Set, including unsaved Sets.
        master = song.master_track
        if self.document is None or self.document != song or self.master != master:
            self.document = song
            self.master = master
            self.session_id = uuid4().hex
            self.objects.clear()
            self.receipts.clear()
        return song

    def token(self, obj):
        # Live proxies compare by their underlying LOM object, even across reads.
        for index, known in enumerate(self.objects):
            if known == obj:
                return index
        self.objects.append(obj)
        return len(self.objects) - 1

    def context(self, args):
        song = self.song()
        return args[0], json.dumps({
            "session_id": self.session_id,
            "tracks": [[self.token(t), t.name, [self.token(d) for d in t.devices]] for t in song.tracks],
            "returns": [[self.token(t), t.name] for t in song.return_tracks],
        })

    def target(self, target):
        song = self.song()
        if target["session_id"] != self.session_id:
            raise ValueError("The Live Set changed. Ask for a new action in this Set.")
        track = song.tracks[target["track_index"]]
        if self.token(track) != target["track_id"] or track.name != target["track_name"]:
            raise ValueError("The target track changed or moved in Live.")
        kind = target["kind"]
        if kind in ("mute", "solo"):
            return track, kind, False
        if kind in ("volume", "pan"):
            name = "volume" if kind == "volume" else "panning"
            return getattr(track.mixer_device, name), "value", False
        if kind == "send":
            index = target["send_index"]
            return_track = song.return_tracks[index]
            if self.token(return_track) != target["return_id"] or return_track.name != target["return_name"]:
                raise ValueError("The target return track changed or moved in Live.")
            return track.mixer_device.sends[index], "value", False
        if kind in ("device_on", "parameter"):
            device = track.devices[target["device_index"]]
            if self.token(device) != target["device_id"] or device.name != target["device_name"]:
                raise ValueError("The target device changed or moved in Live.")
            param = device.parameters[target["parameter_index"]]
            if param.name != target["parameter_name"]:
                raise ValueError("The target parameter changed in Live.")
            return param, "value", True
        raise ValueError("Unsupported write target.")

    def display(self, args):
        request_id, payload = args
        try:
            request = json.loads(payload)
            obj, _, parameter = self.target(request["target"])
            if not parameter:
                raise ValueError("Expected a device parameter.")
            value = request.get("value")
            if value is None:
                value = find_parameter_value(obj, request["label"])
            if not math.isfinite(value) or not obj.min <= value <= obj.max:
                raise ValueError("The value is outside the parameter range.")
            if obj.is_quantized and value != round(value):
                raise ValueError("Live requires a whole-number index for this parameter.")
            result = {"value": value, "display": obj.str_for_value(value)}
        except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
            result = {"error": str(exc)}
        return request_id, json.dumps(result)

    def write(self, args):
        request_id, payload = args
        self.song()
        if request_id not in self.receipts:
            try:
                result = self.apply(json.loads(payload))
            except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                result = {"error": str(exc)}
            self.receipts[request_id] = json.dumps(result)
            if len(self.receipts) > 256:
                self.receipts.popitem(last=False)
        return request_id, self.receipts[request_id]

    def receipt(self, args):
        self.song()
        return args[0], self.receipts.get(args[0], "null")

    def apply(self, request):
        obj, attr, parameter = self.target(request["target"])
        before = getattr(obj, attr)
        expected = request["expected"]
        if expected is not None and not self.same(before, expected):
            raise ValueError("The value changed in Live. The action was left alone.")
        value = request["value"]
        if not math.isfinite(value):
            raise ValueError("Live requires a finite value.")
        if attr == "value" and not obj.min <= value <= obj.max:
            raise ValueError("The value is outside the parameter range.")
        if not self.same(before, value):
            setattr(obj, attr, bool(value) if isinstance(before, bool) else value)
        actual = getattr(obj, attr)
        if self.same(before, actual) and not self.same(actual, value):
            raise ValueError("Live declined the write.")
        result = {"before_raw": before, "value": actual}
        if parameter:
            # A display read failure should still leave a receipt for a successful write.
            try:
                result.update(before=obj.str_for_value(before), display=obj.str_for_value(actual))
            except (RuntimeError, ValueError):
                pass
        return result

    @staticmethod
    def same(a, b):
        return math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-7)
