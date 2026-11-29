"""Tests for Do mode actions: value parsing, proposal, apply, skip, undo, and step.apply."""

import pytest

from live_bridge import FakeLive
from live_bridge.curves import db_to_volume, volume_display, volume_to_db
from vibe2knob.actions import (
    action_from_step,
    apply_action,
    parse_bool,
    parse_pan,
    parse_parameter_target,
    parse_volume_target,
    propose_action,
    resolve_send,
    skip_action,
    undo_action,
)
from vibe2knob.advice import Step
from vibe2knob.chat import Chat, ChatEngine, TurnActions
from vibe2knob.providers.fake import FakeProvider, Reply
from vibe2knob.session import as_summary


def test_volume_curves_round_trip():
    assert volume_display(0.85) == "0.0 dB"
    assert volume_display(1.0) == "+6.0 dB"
    assert volume_display(0.0) == "-inf dB"
    assert volume_display(0.70) == "-6.0 dB"
    assert db_to_volume(0.0) == pytest.approx(0.85)
    assert db_to_volume(-6.0) == pytest.approx(0.70)
    assert db_to_volume(float("-inf")) == 0.0
    assert volume_to_db(db_to_volume(-3.0)) == pytest.approx(-3.0, abs=0.1)
    assert volume_display(1.0, send=True) == "0.0 dB"
    assert db_to_volume(0.0, send=True) == pytest.approx(1.0)


def test_value_parsers():
    assert parse_bool("on") is True
    assert parse_bool("off") is False
    assert parse_bool(True) is True
    with pytest.raises(ValueError):
        parse_bool("maybe")

    assert parse_pan("C") == (0.0, "C")
    assert parse_pan("25L") == (pytest.approx(-0.5), "25L")
    assert parse_pan("50R") == (pytest.approx(1.0), "50R")
    assert parse_pan(-0.2) == (pytest.approx(-0.2), "10L")

    returns = [(1, "A-Reverb"), (2, "Delay")]
    assert resolve_send("A", returns) == (0, "A-Reverb", 1)
    assert resolve_send("B-Delay", returns) == (1, "Delay", 2)
    assert resolve_send("Send A-Reverb", returns) == (0, "A-Reverb", 1)
    with pytest.raises(ValueError, match="identify a unique return"):
        resolve_send("A-Delay", returns)

    raw, disp, note = parse_volume_target("-6 dB")
    assert raw == pytest.approx(0.70) and disp == "-6.0 dB" and note is None
    raw, disp, note = parse_volume_target(None, before_raw=0.85, delta_db=-3.0)
    assert raw == pytest.approx(0.775) and disp == "-3.0 dB" and note is None
    raw, disp, note = parse_volume_target("+12 dB")
    assert raw == pytest.approx(1.0) and note is not None


def test_parameter_target_parsing():
    # Normalized percentage parameter (Dry/Wet 0..1)
    wet = {"name": "Dry/Wet", "value": 0.3, "min": 0.0, "max": 1.0, "is_quantized": False, "display": "30 %"}
    raw, disp, note = parse_parameter_target(wet, "40-50 % (currently 30 %)")
    assert raw == pytest.approx(0.45) and disp == "45 %" and note is None

    # Utility Width (0..2 = 0..200 %)
    width = {"name": "Stereo Width", "value": 1.0, "min": 0.0, "max": 2.0, "is_quantized": False, "display": "100 %"}
    raw, disp, note = parse_parameter_target(width, "120-140 %")
    assert raw == pytest.approx(1.3) and disp == "130 %" and note is None

    # Quantized toggle (0..1)
    bass_mono = {"name": "Bass Mono", "value": 0.0, "min": 0.0, "max": 1.0, "is_quantized": True, "display": "Off"}
    raw, disp, note = parse_parameter_target(bass_mono, "on")
    assert raw == 1.0 and disp == "On" and note is None

    # Fixtures don't establish a normalized parameter's frequency curve.
    freq = {"name": "Frequency", "value": 0.5, "min": 0.0, "max": 1.0, "is_quantized": False, "display": "632 Hz"}
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(freq, "200 Hz")

    # Clamped out-of-range
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(wet, "150 %")

    # Compound toggle strings ("Off, 120 Hz" / "On, 120 Hz") must never clamp 120 to 1.0!
    raw, disp, note = parse_parameter_target(bass_mono, "Off, 120 Hz")
    assert raw == 0.0 and disp == "Off" and note is None
    raw, disp, note = parse_parameter_target(bass_mono, "On, 120 Hz")
    assert raw == 1.0 and disp == "On" and note is None

    # A fixture can verify its current display, but not an unrelated mixer curve.
    thresh = {"name": "Threshold", "value": 0.5, "min": 0.0, "max": 1.0, "is_quantized": False, "display": "-18.0 dB"}
    assert parse_parameter_target(thresh, "-18 dB")[0] == pytest.approx(0.5)
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(thresh, "-18 to -24 dB")

    # Sub-15 Hz LFO rate or normalized ms/s refuse to guess without raw_value
    rate = {"name": "Rate", "value": 0.3, "min": 0.0, "max": 1.0, "is_quantized": False, "display": "0.50 Hz"}
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(rate, "0.5-1 Hz")
    attack = {"name": "Attack", "value": 0.2, "min": 0.0, "max": 1.0, "is_quantized": False, "display": "5.00 ms"}
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(attack, "10 ms")

    # Semitone unit ("+12 st") isn't misread as seconds ("s")
    pitch = {"name": "Transpose", "value": 0.0, "min": -48.0, "max": 48.0, "is_quantized": False, "display": "0 st"}
    raw, disp, note = parse_parameter_target(pitch, "+12 st")
    assert raw == pytest.approx(12.0) and disp == "+12 st" and note is None
    quantized = {"name": "Attack", "value": 3.0, "min": 0.0, "max": 6.0,
                 "is_quantized": True, "display": "10 ms"}
    assert parse_parameter_target(quantized, "10ms") == (3.0, "10 ms", None)
    with pytest.raises(ValueError, match="display conversion"):
        parse_parameter_target(quantized, "30 ms")


def test_delta_db_from_silence_and_nan_guards():
    raw, disp, note = parse_volume_target(None, before_raw=0.0, delta_db=-3.0)
    assert raw == 0.0 and disp == "-inf dB" and note is None
    with pytest.raises(ValueError):
        db_to_volume(float("nan"))
    with pytest.raises(ValueError):
        parse_pan(float("nan"))


def test_fake_live_sparse_parameter_index_and_undo_identity_check():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    # Lead Vox has sparse EQ Eight parameter indices (e.g. 40)
    vox_idx = next(t.index for t in summary.tracks if t.name == "Lead Vox")
    vox_state = live.track_state(vox_idx)
    eq = vox_state["track"]["devices"][0]
    sparse = next(p for p in eq["parameters"] if p["index"] >= 10)
    act = propose_action(
        {"kind": "parameter", "track": "Lead Vox", "device": eq["name"],
         "parameter": sparse["name"], "value": None, "raw_value": sparse["max"]},
        live, summary, [],
    )
    assert act.status == "proposed" and act.parameter_index == sparse["index"]
    applied = apply_action(act, live)
    assert applied.status == "applied"
    assert undo_action(applied, live).status == "undone"

    # Undo refuses if the track at track_index was renamed/reordered
    solo_act = propose_action({"kind": "solo", "track": "Lead Vox", "value": "on"}, live, summary, [])
    solo_applied = apply_action(solo_act, live)
    live._states[vox_idx]["track"]["name"] = "Different Track"
    refused = undo_action(solo_applied, live)
    assert refused.status == "applied" and refused.note and "Different Track" in refused.note


def test_propose_apply_undo_mixer_and_parameter():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    track_name = summary.tracks[0].name

    # Mute via raw_value=1 when value=None (as models may pass)
    raw_solo = propose_action({"kind": "solo", "track": track_name, "value": None, "raw_value": 1}, live, summary, [])
    assert raw_solo.status == "proposed" and raw_solo.after == "on" and raw_solo.after_raw is True

    # Mute -> apply -> undo
    act = propose_action({"kind": "mute", "track": track_name, "value": "on"}, live, summary, [])
    assert act.status == "proposed" and act.before == "off" and act.after == "on"
    applied = apply_action(act, live)
    assert applied.status == "applied"
    assert live.track_state(0)["track"]["mixer"]["mute"] is True

    undone = undo_action(applied, live)
    assert undone.status == "undone"
    assert live.track_state(0)["track"]["mixer"]["mute"] is False

    # Send -> apply -> undo
    send_act = propose_action({"kind": "send", "track": track_name, "send": "A-Reverb", "value": "50%"}, live, summary, [])
    assert send_act.status == "proposed" and send_act.send == "A-Reverb" and send_act.send_index == 0
    send_applied = apply_action(send_act, live)
    assert send_applied.status == "applied"
    assert live.send_level(0, 0) == pytest.approx(0.5)
    send_undone = undo_action(send_applied, live)
    assert send_undone.status == "undone"
    assert live.send_level(0, 0) == pytest.approx(0.0)


def test_undo_refuses_when_live_changed_since_apply():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    track_name = summary.tracks[0].name

    act = propose_action({"kind": "pan", "track": track_name, "value": "25R"}, live, summary, [])
    applied = apply_action(act, live)
    assert applied.status == "applied"

    # User moves pan manually in Live
    live.set_panning(0, -0.4)
    checked = undo_action(applied, live)
    assert checked.status == "applied"
    assert checked.note is not None and "changed in Live" in checked.note
    # Live wasn't overwritten
    assert live.track_state(0)["track"]["mixer"]["panning"] == pytest.approx(-0.4)


def test_skip_and_failed_proposals():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    track_name = summary.tracks[0].name

    act = propose_action({"kind": "solo", "track": track_name, "value": "on"}, live, summary, [])
    skipped = skip_action(act)
    assert skipped.status == "skipped"
    # Applying a skipped action is a no-op
    assert apply_action(skipped, live).status == "skipped"

    missing = propose_action({"kind": "mute", "track": "Does Not Exist", "value": "on"}, live, summary, [])
    assert missing.status == "failed" and missing.note is not None


def test_action_writes_are_bound_to_the_set_and_return():
    live = FakeLive(returns=("A-Delay", "B-Reverb"))
    summary = as_summary(live.session_summary())
    spec = {"kind": "send", "track": summary.tracks[0].name, "send": "A-Reverb", "value": "50 %"}
    assert propose_action(spec, live, summary, []).status == "failed"
    action = propose_action({**spec, "send": "B-Reverb"}, live, summary, [])
    assert action.status == "proposed"
    applied = apply_action(action, live)
    assert applied.status == "applied"

    different_set = FakeLive(returns=("A-Delay", "B-Reverb"))
    different_set.set_send(0, 1, 0.5)
    assert undo_action(applied, different_set).status == "applied"
    assert different_set.send_level(0, 1) == 0.5
    live.returns.reverse()
    refused = undo_action(applied, live)
    assert refused.status == "applied" and "return track" in refused.note
    assert live.send_level(0, 1) == 0.5


def test_action_from_step():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    # Pick a track that has a top-level audio effect with parameters
    target_idx = next(i for i, t in enumerate(summary.tracks) if len(t.devices) >= 2)
    tstate = live.track_state(target_idx)
    dev = tstate["track"]["devices"][1]
    param = next(p for p in dev["parameters"] if p["name"] != "Device On")

    step = Step(
        action="adjust",
        track=tstate["track"]["name"],
        device=dev["name"],
        on_track=True,
        parameter=param["name"],
        value_range=str(param["max"]),
        explanation="Test adjustment.",
    )
    act = action_from_step(step, live, summary, [])
    assert act.status == "proposed" and act.kind == "parameter"
    applied = apply_action(act, live)
    assert applied.status == "applied"

    # Rejects add_device and rack chains
    add_step = Step(
        action="add_device", track=tstate["track"]["name"], device="Utility",
        on_track=False, parameter="Width", value_range="130 %", explanation="Add it.",
    )
    with pytest.raises(ValueError, match="already on the track"):
        action_from_step(add_step, live, summary, [])

    rack_step = Step(
        action="adjust", track=tstate["track"]["name"], device="Simpler", chain="Kick",
        on_track=True, parameter="Decay", value_range="50 ms", explanation="Tighten.",
    )
    with pytest.raises(ValueError, match="rack chain"):
        action_from_step(rack_step, live, summary, [])


def test_chat_engine_do_mode_proposes_actions_and_teach_hides_tool():
    live = FakeLive()
    summary = as_summary(live.session_summary())
    track_name = summary.tracks[0].name

    # Teach mode must NOT expose propose_actions
    teach_provider = FakeProvider([Reply("Here is how to solo it.")])
    engine = ChatEngine(teach_provider)
    teach_chat = Chat(mode="teach")
    list(engine.send(teach_chat, "how do I solo?", live))
    teach_tools = [t.name for t in teach_provider.calls[0]["tools"]]
    assert "propose_actions" not in teach_tools

    # Do mode exposes propose_actions and yields TurnActions
    do_reply = Reply(
        "I'll solo it for you.",
        ((
            "propose_actions",
            {"actions": [{
                "kind": "solo", "track": track_name, "device": None, "send": None,
                "parameter": None, "value": "on", "delta_db": None, "raw_value": None,
            }]},
        ),),
    )
    do_provider = FakeProvider([do_reply])
    do_engine = ChatEngine(do_provider)
    do_chat = Chat(mode="do")
    events = list(do_engine.send(do_chat, f"solo {track_name}", live))
    do_tool_names = [t.name for t in do_provider.calls[0]["tools"]]
    assert "propose_actions" in do_tool_names
    action_events = [e for e in events if isinstance(e, TurnActions)]
    assert len(action_events) == 1
    assert len(action_events[0].actions) == 1
    assert action_events[0].actions[0].status == "proposed"
    # Live hasn't changed yet!
    assert live.track_state(0)["track"]["mixer"]["solo"] is False
    # Saved on the chat turn
    assert len(do_chat.last_answer().actions) == 1
