"""Translator mode (aira_live.translate, AIRA_TRANSLATE): language names, the two translation legs, where the
microphone goes, the stop phrases and the flag.

No network: ``FakeLeg`` stands in for a google-genai translation connection and ``FakeBackend`` for the
conversation's Live connection. Nothing calls a model.
"""
import asyncio
import base64
from types import SimpleNamespace

import pytest
from live_fakes import FakeBackend, wait_until

from aira_live import config, contracts, models, monitor, sessions, translate
from aira_live.live_bridge import LiveBridge, LiveEvent
from aira_live.prompt import TRANSLATE_NOTE, render_prompt
from aira_live.session import current_session
from aira_live.tools import TOOL_FUNCS, TRANSLATE_TOOLS, active_tools
from aira_live.tools import translate as translate_tools

PCM = b"\x01\x00" * 1600  # 100 ms of 16 kHz PCM16
B64 = base64.b64encode(PCM).decode()
LOUD = b"\x00\x10"  # one 24 kHz PCM16 sample at 4096: speech, not silence


class FakeLeg:
    """One fake translation connection; ``FakeLeg.made`` lists every one opened, in order."""

    made: list["FakeLeg"] = []
    fail_start = False

    def __init__(self):
        self.target: str | None = None
        self.audio: list[bytes] = []
        self.closed = False
        self._q: asyncio.Queue = asyncio.Queue()
        FakeLeg.made.append(self)

    async def start(self, target: str) -> None:
        if FakeLeg.fail_start:
            raise ConnectionError("translate model unavailable")
        self.target = target

    async def send_audio(self, pcm16: bytes) -> None:
        self.audio.append(pcm16)

    def push(self, ev) -> None:
        self._q.put_nowait(ev)

    def drop(self) -> None:
        self._q.put_nowait(ConnectionError("1011 internal"))

    async def events(self):
        while True:
            ev = await self._q.get()
            if isinstance(ev, Exception):
                raise ev
            yield ev

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def fake_legs(monkeypatch):
    FakeLeg.made, FakeLeg.fail_start = [], False
    monkeypatch.setattr(translate, "backend_factory", FakeLeg)
    monkeypatch.setattr(translate, "RECONNECT_BACKOFF_S", 0)
    monkeypatch.delenv("AIRA_TRANSLATE_ECHO_GATE", raising=False)
    yield
    translate._ACTIVE.clear()


@pytest.fixture
async def live(mk_session):
    """A registered Tamil session with a started LiveBridge on a FakeBackend: ``s, rec, bridge, backend``."""
    s, rec = mk_session(lang="ta")
    backend = FakeBackend()
    bridge = LiveBridge(s, lambda: backend, "prompt", [])
    await bridge.start()
    sessions.register(s, bridge)
    token = current_session.set(s)
    yield s, rec, bridge, backend
    current_session.reset(token)
    await translate.stop(s, "ended")
    await bridge.close()
    sessions.unregister(s)


def _legs() -> tuple[FakeLeg, FakeLeg]:
    """(to_owner, to_customer) of the translator mode opened last."""
    owner, customer = FakeLeg.made[-2:]
    return owner, customer


def _of(rec, kind: str) -> list:
    return [m for m in rec.msgs if m.t == kind]


# ---------- languages ----------
@pytest.mark.parametrize("asked, code", [
    ("Hindi", "hi"), ("hindi", "hi"), ("हिंदी", "hi"), ("हिन्दी", "hi"), ("ஹிந்தி", "hi"), ("hi", "hi"),
    ("hi-IN", "hi"), ("HI", "hi"), ("Hindi language", "hi"), ("ஹிந்தி மொழி", "hi"), ("in Hindi.", "hi"),
    ("Tamil", "ta"), ("தமிழ்", "ta"), ("English", "en"), ("ஆங்கிலம்", "en"), ("अंग्रेज़ी", "en"),
    ("Telugu", "te"), ("తెలుగు", "te"), ("தெலுங்கு", "te"), ("Kannada", "kn"), ("ಕನ್ನಡ", "kn"),
    ("Malayalam", "ml"), ("മലയാളം", "ml"), ("மலையாளம்", "ml"), ("Bangla", "bn"), ("ml", "ml"),
])
def test_language_names_in_any_script_map_to_a_code(asked, code):
    assert translate.resolve_language(asked) == code


@pytest.mark.parametrize("asked", ["Klingon", "", None, "xx", "the customer", "Hindi or Telugu"])
def test_an_unknown_or_ambiguous_language_is_not_guessed(asked):
    assert translate.resolve_language(asked) is None


def test_the_documented_languages_are_supported_and_the_owner_defaults_to_tamil():
    assert {"ta", "hi", "en", "te", "kn", "ml"} <= set(translate.LANGUAGES)
    assert translate.owner_language(SimpleNamespace(lang="hi")) == "hi"
    assert translate.owner_language(SimpleNamespace(lang="en-IN")) == "en"
    assert translate.owner_language(SimpleNamespace(lang=None)) == "ta"
    assert translate.owner_language(SimpleNamespace(lang="xx")) == "ta"


# ---------- stop phrases ----------
@pytest.mark.parametrize("said", [
    "stop translation", "Stop translation.", "ok stop translating now", "AIRA, stop the translation",
    "நிறுத்து", "நிறுத்து.", "ஐரா நிறுத்து", "மொழிபெயர்ப்பை நிறுத்து", "बंद करो", "बंद करो।", "अनुवाद बंद करो",
    "Stop", "aira stop",
    # as gemini-4-live-translate transcribed them (2026-12-06)
    "மொழி பெயர்ப்பை நிறுத்து", "மொழிப்பெயர்ப்பை நிறுத்து.", "Niruthu.", "நிறுத்துங்க.", "stop translation.",
    "niruththu", "Nirutthu", "nirutha", "AIRA, niruthu",
])
def test_stop_phrases_end_translator_mode(said):
    assert translate.is_stop_phrase(said)


@pytest.mark.parametrize("said", [
    "", None, "ரெண்டு தயிர் கொடுங்க", "पंखा बंद करो", "பால் ஊத்துறத நிறுத்து", "don't stop the milk order",
    "दुकान कब बंद होती है", "translation is good", "பந்து நிறுத்தம் இல்லை", "பஸ் நிறுத்தம் எங்க இருக்கு",
    "fan niruthu", "மொழிபெயர்ப்பு நல்லா இருக்கு",
])
def test_ordinary_shop_talk_is_not_a_stop_phrase(said):
    assert not translate.is_stop_phrase(said)


def test_a_half_heard_utterance_stops_only_on_an_unmistakable_phrase():
    assert translate.is_stop_phrase("please stop translation", whole=False)
    assert not translate.is_stop_phrase("நிறுத்து", whole=False)  # he may be mid-sentence
    assert not translate.is_stop_phrase("stop", whole=False)
    assert not translate.is_stop_phrase("Niruthu.", whole=False)
    assert translate.is_stop_phrase("மொழிப்பெயர்ப்பை நிறுத்து", whole=False)  # respelled, still unmistakable


# ---------- the translation session config ----------
def test_the_model_id_lives_in_models_and_the_config_asks_for_one_target_without_echo():
    from google.genai import types

    assert models.DEFAULTS["translate"] == "gemini-4-live-translate"
    assert models.model_for("translate") == "gemini-4-live-translate"
    cfg = translate.translate_config(types, "hi")
    assert cfg.translation_config.target_language_code == "hi"
    assert cfg.translation_config.echo_target_language is False
    assert cfg.input_audio_transcription is not None and cfg.output_audio_transcription is not None
    assert not cfg.tools and cfg.system_instruction is None  # audio only: no tools, no text


def test_an_sdk_without_translation_config_gives_a_clear_error():
    old = SimpleNamespace(LiveConnectConfig=SimpleNamespace(model_fields={"response_modalities": None}))
    with pytest.raises(translate.TranslateUnavailable, match="translation_config"):
        translate.translate_config(old, "hi")


def test_genai_messages_become_events():
    blob = SimpleNamespace(data=b"\x00\x01", mime_type="audio/pcm;rate=24000")
    msg = SimpleNamespace(go_away=None, server_content=SimpleNamespace(
        interrupted=False, turn_complete=True,
        input_transcription=SimpleNamespace(text="ரெண்டு தயிர்", finished=True),
        output_transcription=SimpleNamespace(text="दो दही", finished=False),
        model_turn=SimpleNamespace(parts=[SimpleNamespace(inline_data=blob)])))
    evs = translate.events_of(msg)
    assert [(e.kind, e.text, e.final) for e in evs if "transcript" in e.kind] == [
        ("input_transcript", "ரெண்டு தயிர்", True), ("output_transcript", "दो दही", False)]
    assert [e.audio for e in evs if e.kind == "audio"] == [b"\x00\x01"]
    assert evs[-1].kind == "turn_complete"
    assert [e.kind for e in translate.events_of(SimpleNamespace(server_content=None, go_away=object()))] == ["go_away"]


# ---------- flag ----------
def test_flag_off_by_default_and_the_tools_are_not_registered(monkeypatch):
    monkeypatch.delenv("AIRA_TRANSLATE", raising=False)
    assert config.load().translate is False
    assert TRANSLATE_TOOLS == {"translate_start", "translate_stop"}
    assert TRANSLATE_TOOLS <= {f.__name__ for f in TOOL_FUNCS}
    assert not TRANSLATE_TOOLS & {f.__name__ for f in active_tools()}
    assert not TRANSLATE_TOOLS & {f.__name__ for f in active_tools(True, walk=True, scene=True, light=True, torch=True)}
    assert TRANSLATE_NOTE not in render_prompt({"name": "Sunrise Dairy"}, [], [], "ta", "short")


def test_flag_on_registers_the_tools_and_the_prompt_note(monkeypatch):
    monkeypatch.setenv("AIRA_TRANSLATE", "1")
    assert config.load().translate is True and config.load().translate_echo_gate is False
    assert TRANSLATE_TOOLS <= {f.__name__ for f in active_tools(translate=True)}
    assert TRANSLATE_NOTE in render_prompt({"name": "Sunrise Dairy"}, [], [], "ta", "short", translate=True)
    monkeypatch.setenv("AIRA_TRANSLATE_ECHO_GATE", "1")
    assert config.load().translate_echo_gate is True


async def test_main_registers_the_tools_only_with_the_flag(monkeypatch, mk_session):
    from aira_live import main

    async def fake_prompt(*a, **kw):
        return "prompt"

    monkeypatch.setattr(main, "build_system_prompt", fake_prompt)
    monkeypatch.setattr(main.app.state, "backend_factory", lambda session: FakeBackend())
    for flag, expected in (("0", False), ("1", True)):
        monkeypatch.setenv("AIRA_TRANSLATE", flag)
        s, _ = mk_session()
        sessions.register(s)
        bridge = await main._start_live(s)
        try:
            names = {getattr(tool, "__name__", getattr(tool, "name", "")) for tool in bridge.tools}
            assert (TRANSLATE_TOOLS <= names) is expected
            assert bool(TRANSLATE_TOOLS & names) is expected
        finally:
            await bridge.close()
            sessions.unregister(s)


# ---------- the tools: facts ----------
async def test_translate_start_opens_two_legs_and_tells_the_phone(live):
    s, rec, bridge, _ = live
    out = await translate_tools.translate_start("ஹிந்தி")
    assert out["ok"] is True and out["translating"] is True
    assert (out["owner_language"], out["customer_language"]) == ("Tamil", "Hindi")
    owner, customer = _legs()
    assert (owner.target, customer.target) == ("ta", "hi")  # to_owner speaks Tamil, to_customer speaks Hindi
    assert translate.active(s.session_id) is not None and s.translating and bridge.audio_routed
    state = _of(rec, "translate")[-1]
    assert (state.on, state.owner, state.customer) == (True, "ta", "hi")
    assert contracts.dump_server_msg(state) == '{"t":"translate","on":true,"owner":"ta","customer":"hi"}'


async def test_an_unsupported_language_returns_a_fact_and_opens_nothing(live):
    s, rec, bridge, _ = live
    out = await translate_tools.translate_start("Klingon")
    assert out["ok"] is False and out["supported"] is False and "Hindi" in out["supported_languages"]
    assert "not supported" in out["say_en"]
    assert not FakeLeg.made and translate.active(s.session_id) is None and not bridge.audio_routed
    assert not _of(rec, "translate")


async def test_the_owners_own_language_is_nothing_to_translate(live):
    s, _, bridge, _ = live
    out = await translate_tools.translate_start("Tamil")
    assert out["ok"] is False and out["same_language"] is True
    assert not FakeLeg.made and not bridge.audio_routed


async def test_a_translation_session_that_cannot_open_leaves_everything_as_it_was(live):
    s, rec, bridge, backend = live
    FakeLeg.fail_start = True
    out = await translate_tools.translate_start("Hindi")
    assert out["ok"] is False and out["error"] == "translate_unavailable"
    assert translate.active(s.session_id) is None and not s.translating and not bridge.audio_routed
    assert all(leg.closed for leg in FakeLeg.made) and not _of(rec, "translate")
    await bridge.send_audio(B64)
    assert backend.sent_audio == [PCM]  # still talking to AIRA


async def test_translate_stop_without_a_mode_says_so(live):
    out = await translate_tools.translate_stop()
    assert out == {"ok": True, "translating": False, "was_on": False, "say_en": "Translator mode was not on."}


# ---------- routing ----------
async def test_the_microphone_goes_to_both_translators_and_back_to_aira_after_stop(live):
    s, rec, bridge, backend = live
    await bridge.send_audio(B64)
    assert backend.sent_audio == [PCM]
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    await bridge.send_audio(B64)
    await bridge.send_audio(B64)
    assert owner.audio == [PCM, PCM] and customer.audio == [PCM, PCM]
    assert backend.sent_audio == [PCM]  # the conversation session heard none of it
    assert not backend.closed and not bridge.closed  # ... and stays alive
    out = await translate_tools.translate_stop()
    assert out["was_on"] is True and out["translating"] is False and out["customer_language"] == "Hindi"
    assert owner.closed and customer.closed and not s.translating and not bridge.audio_routed
    await bridge.send_audio(B64)
    assert backend.sent_audio == [PCM, PCM] and len(owner.audio) == 2
    state = _of(rec, "translate")[-1]
    assert (state.on, state.owner, state.customer) == (False, "ta", "hi")
    assert not [t for t in backend.sent_text if "Translator mode" in t]  # the tool result is what AIRA says


async def test_the_microphone_reaches_the_translators_while_the_conversation_reconnects(live):
    _, _, bridge, _ = live
    await translate_tools.translate_start("Hindi")
    bridge._connected = False
    await bridge.send_audio(B64)
    assert _legs()[0].audio == [PCM]


async def test_a_second_translate_start_replaces_the_first(live):
    s, _, bridge, _ = live
    await translate_tools.translate_start("Hindi")
    first = _legs()
    await translate_tools.translate_start("Telugu")
    assert all(leg.closed for leg in first)
    assert [leg.target for leg in _legs()] == ["ta", "te"] and bridge.audio_routed
    await bridge.send_audio(B64)
    assert _legs()[1].audio == [PCM] and first[1].audio == []


# ---------- both outputs, tagged ----------
async def test_both_translations_reach_the_phone_tagged_by_channel(live):
    s, rec, _, _ = live
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    # The owner speaks Tamil: to_customer answers in Hindi; to_owner hears it and stays silent.
    for leg in (owner, customer):
        leg.push(LiveEvent("input_transcript", text="ரெண்டு தயிர் "))
        leg.push(LiveEvent("input_transcript", text="இருக்கு", final=True))
    customer.push(LiveEvent("audio", audio=b"\x11\x11"))
    customer.push(LiveEvent("output_transcript", text="दो दही "))
    customer.push(LiveEvent("output_transcript", text="हैं", final=True))
    # The customer answers in Hindi: to_owner speaks Tamil.
    owner.push(LiveEvent("audio", audio=b"\x22\x22"))
    owner.push(LiveEvent("output_transcript", text="எவ்வளவு விலை"))
    owner.push(LiveEvent("turn_complete"))
    await wait_until(lambda: len([m for m in _of(rec, "transcript") if m.final and m.channel]) == 2)
    audio = {m.channel: base64.b64decode(m.pcm24) for m in _of(rec, "audio")}
    assert audio == {"customer": b"\x11\x11", "owner": b"\x22\x22"}
    finals = {m.channel: (m.role, m.text, m.lang) for m in _of(rec, "transcript") if m.final and m.channel}
    assert finals == {"customer": ("aira", "दो दही हैं", "hi"), "owner": ("aira", "எவ்வளவு விலை", "ta")}
    # What was heard is captioned once, although both legs heard it.
    heard = [m.text for m in _of(rec, "transcript") if m.role == "user" and m.final]
    assert heard == ["ரெண்டு தயிர் இருக்கு"]
    wire = contracts.dump_server_msg(next(m for m in _of(rec, "audio") if m.channel == "customer"))
    assert '"channel":"customer"' in wire


async def test_airas_own_voice_carries_no_channel(live):
    _, rec, _, backend = live
    backend.push(LiveEvent("audio", audio=b"\x33\x33"))
    await wait_until(lambda: _of(rec, "audio"))
    msg = _of(rec, "audio")[0]
    assert msg.channel is None and "channel" not in contracts.dump_server_msg(msg)


async def test_the_monitor_feed_gets_both_sides_of_the_conversation(live, monkeypatch):
    s, rec, _, _ = live
    seen: list[tuple] = []
    monkeypatch.setattr(monitor, "monitored", lambda shop: True)
    monkeypatch.setattr(monitor, "publish", lambda shop, kind, sid, **f: seen.append((kind, f)) or 1)
    send = rec.__call__

    async def mirrored(msg):  # what main.py's send does
        await send(msg)
        monitor.mirror(s, msg)

    s._send = mirrored
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    customer.push(LiveEvent("output_transcript", text="दो दही हैं", final=True))
    owner.push(LiveEvent("output_transcript", text="எவ்வளவு விலை", final=True))
    await wait_until(lambda: len([k for k, _ in seen if k == "transcript"]) == 2)
    lines = {(f["role"], f["text"], f["lang"]) for k, f in seen if k == "transcript"}
    # A translation for the customer is what the owner said, and the other way round.
    assert lines == {("owner", "दो दही हैं", "hi"), ("customer", "எவ்வளவு விலை", "ta")}
    assert ("event", {"name": "translate", "detail": {"on": True, "owner": "ta", "customer": "hi"}}) in seen


# ---------- stopping by voice and by long-press ----------
async def test_a_stop_phrase_gives_the_microphone_back_and_aira_says_so(live):
    s, rec, bridge, backend = live
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    owner.push(LiveEvent("input_transcript", text="ஐரா, நிறுத்து.", final=True))
    await wait_until(lambda: translate.active(s.session_id) is None and owner.closed and customer.closed)
    await wait_until(lambda: any("Translator mode is off" in t for t in backend.sent_text))
    assert not bridge.audio_routed and not s.translating
    assert _of(rec, "translate")[-1].on is False
    await bridge.send_audio(B64)
    assert backend.sent_audio == [PCM]


async def test_an_unmistakable_stop_phrase_stops_before_the_utterance_is_final(live):
    s, _, _, _ = live
    await translate_tools.translate_start("Hindi")
    _, customer = _legs()
    customer.push(LiveEvent("input_transcript", text="okay stop "))
    customer.push(LiveEvent("input_transcript", text="translation please"))
    await wait_until(lambda: translate.active(s.session_id) is None)


async def test_shop_talk_with_a_stop_word_inside_keeps_translating(live):
    s, _, _, _ = live
    await translate_tools.translate_start("Hindi")
    owner, _ = _legs()
    owner.push(LiveEvent("input_transcript", text="पंखा बंद करो", final=True))
    owner.push(LiveEvent("turn_complete"))
    await asyncio.sleep(0.05)
    assert translate.active(s.session_id) is not None


async def test_the_long_press_stop_ends_translator_mode(live):
    s, rec, bridge, backend = live
    await translate_tools.translate_start("Hindi")
    await bridge.hard_stop()
    await translate.stop_session(s)  # main.py's StopMsg hook
    assert translate.active(s.session_id) is None and not bridge.audio_routed
    assert any("Translator mode is off" in t for t in backend.sent_text)
    assert not bridge.stopped  # the notice is new: AIRA may say it
    await translate.stop_session(s)  # a long-press with no translator mode: nothing
    assert len([t for t in backend.sent_text if "Translator mode is off" in t]) == 1


async def test_main_stop_message_and_disconnect_end_translator_mode(monkeypatch):
    from starlette.testclient import TestClient

    from aira_live import main

    async def fake_prompt(*a, **kw):
        return "prompt"

    backend = FakeBackend()
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("AIRA_MOCK", "0")
    monkeypatch.setenv("AIRA_TRANSLATE", "1")
    monkeypatch.setenv("AIRA_ALLOW_NO_TOKEN", "1")
    monkeypatch.delenv("AIRA_APP_KEY", raising=False)
    monkeypatch.setattr(main, "build_system_prompt", fake_prompt)
    monkeypatch.setattr(main.app.state, "backend_factory", lambda session: backend)
    origin = {"origin": main.DEFAULT_ALLOWED_ORIGINS[0]}
    with TestClient(main.app) as client, client.websocket_connect("/ws", headers=origin) as ws:
        ws.send_json({"t": "hello", "uid": "u1", "lang": "ta", "verbosity": "short", "appVersion": "t"})
        ready = ws.receive_json()
        assert ready["t"] == "ready"
        s = next(sess for sess, _ in sessions.by_shop(config.load().demo_shop_id) if sess.session_id == ready["sessionId"])
        start = next(t for t in backend.tools if getattr(t, "__name__", "") == "translate_start")
        client.portal.call(start, "Hindi")
        assert ws.receive_json() == {"t": "translate", "on": True, "owner": "ta", "customer": "hi"}
        ws.send_json({"t": "audio", "pcm16": B64})
        ws.send_json({"t": "stop"})
        assert ws.receive_json() == {"t": "translate", "on": False, "owner": "ta", "customer": "hi"}
        assert ws.receive_json() == {"t": "cue", "cue": "done"}
        assert _legs()[1].audio == [PCM] and backend.sent_audio == []
        assert translate.active(s.session_id) is None
        client.portal.call(start, "Hindi")  # on again, then the phone leaves
        assert ws.receive_json()["on"] is True
        legs = _legs()
    assert all(leg.closed for leg in legs) and translate.active(s.session_id) is None


# ---------- echo gate, drops, limits ----------
async def test_the_echo_gate_keeps_the_phones_own_playback_out_of_the_translators(live, monkeypatch):
    s, _, bridge, _ = live
    clock = [100.0]
    monkeypatch.setenv("AIRA_TRANSLATE_ECHO_GATE", "1")
    monkeypatch.setattr(translate, "_monotonic", lambda: clock[0])
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    tr = translate.active(s.session_id)
    customer.push(LiveEvent("audio", audio=LOUD * 24000))  # one second of translated speech
    await wait_until(lambda: customer.audio == [] and tr._play_until > 100.0)
    await bridge.send_audio(B64)  # the phone is playing the translation: not heard
    assert owner.audio == [] and tr.chunks_gated == 1
    clock[0] = 101.0 + translate.ECHO_TAIL_S + 0.01
    await bridge.send_audio(B64)
    assert owner.audio == [PCM] and customer.audio == [PCM]


async def test_without_the_echo_gate_words_said_over_a_playing_translation_are_heard(live):
    """The default: the translation starts while the speaker is still talking, so his words must keep flowing."""
    s, _, bridge, _ = live
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    customer.push(LiveEvent("audio", audio=LOUD * 24000))
    await wait_until(lambda: translate.active(s.session_id)._play_until > 0)
    await bridge.send_audio(B64)
    assert owner.audio == [PCM]


async def test_a_dropped_leg_is_reopened_and_keeps_translating(live):
    s, rec, bridge, _ = live
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    customer.drop()
    await wait_until(lambda: len(FakeLeg.made) == 3 and FakeLeg.made[2].target == "hi")
    assert customer.closed and translate.active(s.session_id) is not None
    await bridge.send_audio(B64)
    assert FakeLeg.made[2].audio == [PCM] and owner.audio == [PCM]
    FakeLeg.made[2].push(LiveEvent("audio", audio=b"\x44\x44"))
    await wait_until(lambda: [m for m in _of(rec, "audio") if m.channel == "customer"])


async def test_a_leg_that_cannot_reopen_ends_the_mode_and_the_owner_is_told(live):
    s, _, bridge, backend = live
    await translate_tools.translate_start("Hindi")
    FakeLeg.fail_start = True
    _legs()[0].drop()
    await wait_until(lambda: translate.active(s.session_id) is None)
    await wait_until(lambda: any("connection was lost" in t for t in backend.sent_text))
    assert not bridge.audio_routed and all(leg.closed for leg in FakeLeg.made if leg.target)


async def test_silence_and_the_time_cap_turn_the_mode_off(live, monkeypatch):
    s, _, _, backend = live
    monkeypatch.setattr(translate, "WATCH_TICK_S", 0.01)
    monkeypatch.setattr(translate, "IDLE_STOP_S", 0.05)
    await translate_tools.translate_start("Hindi")
    await wait_until(lambda: translate.active(s.session_id) is None)
    await wait_until(lambda: any("nobody spoke" in t for t in backend.sent_text))
    monkeypatch.setattr(translate, "IDLE_STOP_S", 60.0)
    monkeypatch.setattr(translate, "MAX_SESSION_S", 0.05)
    await translate_tools.translate_start("Hindi")
    await wait_until(lambda: translate.active(s.session_id) is None)
    await wait_until(lambda: any("after 10 minutes" in t for t in backend.sent_text))


async def test_a_transcript_never_marked_finished_still_stops_the_mode(live, monkeypatch):
    s, _, _, _ = live
    monkeypatch.setattr(translate, "WATCH_TICK_S", 0.01)
    monkeypatch.setattr(translate, "PARTIAL_FINAL_S", 0.03)
    await translate_tools.translate_start("Hindi")
    _legs()[0].push(LiveEvent("input_transcript", text="நிறுத்து"))  # no final, no turn_complete
    await wait_until(lambda: translate.active(s.session_id) is None)


async def test_silence_from_a_leg_is_not_activity_and_is_not_sent_to_the_phone(live, monkeypatch):
    """The leg that is not translating streams digital silence (real API: rms about 0.8)."""
    s, rec, bridge, _ = live
    clock = [100.0]
    monkeypatch.setenv("AIRA_TRANSLATE_ECHO_GATE", "1")
    monkeypatch.setattr(translate, "_monotonic", lambda: clock[0])
    await translate_tools.translate_start("Hindi")
    owner, customer = _legs()
    tr = translate.active(s.session_id)
    clock[0] = 150.0
    for chunk in (b"\x00" * 4800, b"\x01\x00\xff\xff" * 1200, b"\xc7\x00\x39\xff" * 1200):  # peaks 0, 1, 199
        owner.push(LiveEvent("audio", audio=chunk))
    await wait_until(lambda: tr.legs["owner"].silent_chunks == 3)
    assert tr.last_activity == 100.0 and tr._play_until == float("-inf")
    assert tr.legs["owner"].audio_chunks == 0 and not _of(rec, "audio")
    await bridge.send_audio(B64)  # silence is not a playing translation: the echo gate stays open
    assert owner.audio == [PCM] and tr.chunks_gated == 0
    customer.push(LiveEvent("audio", audio=b"\xc8\x00" * 2400))  # peak 200: speech
    await wait_until(lambda: _of(rec, "audio"))
    assert [m.channel for m in _of(rec, "audio")] == ["customer"]
    assert tr.last_activity == 150.0 and tr.legs["customer"].audio_chunks == 1


def test_pcm_peak():
    assert translate.pcm_peak(b"") == 0 and translate.pcm_peak(b"\x05") == 0
    assert translate.pcm_peak(b"\x00\x00\x38\xff") == 200  # 0, -200
    assert translate.pcm_peak(b"\x00\x80") == 32768
    assert translate.pcm_peak(b"\xff\x7f\x01") == 32767  # a trailing odd byte is ignored


async def test_only_silent_audio_still_lets_the_idle_stop_fire(live, monkeypatch):
    s, _, _, backend = live
    clock = [100.0]
    monkeypatch.setattr(translate, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(translate, "WATCH_TICK_S", 0.01)
    await translate_tools.translate_start("Hindi")
    owner, _ = _legs()
    tr = translate.active(s.session_id)
    clock[0] = 100.0 + translate.IDLE_STOP_S - 1
    owner.push(LiveEvent("audio", audio=b"\x00" * 4800))
    await wait_until(lambda: tr.legs["owner"].silent_chunks == 1)
    clock[0] = 100.0 + translate.IDLE_STOP_S + 1
    await wait_until(lambda: translate.active(s.session_id) is None)
    await wait_until(lambda: any("nobody spoke" in t for t in backend.sent_text))


async def test_a_caption_never_marked_finished_is_finalised_after_a_pause(live, monkeypatch):
    """The real API sends neither ``finished`` on the output transcription nor ``turn_complete``."""
    s, rec, _, _ = live
    clock = [100.0]
    monkeypatch.setattr(translate, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(translate, "WATCH_TICK_S", 0.01)
    await translate_tools.translate_start("Hindi")
    _, customer = _legs()
    leg = translate.active(s.session_id).legs["customer"]

    def finals():
        return [m for m in _of(rec, "transcript") if m.final and m.channel]

    customer.push(LiveEvent("output_transcript", text="दो दही "))
    clock[0] = 101.0
    customer.push(LiveEvent("output_transcript", text="हैं"))
    await wait_until(lambda: leg.said == "दो दही हैं")
    clock[0] = 101.0 + translate.PARTIAL_FINAL_S  # exactly the pause, not more: not yet
    await asyncio.sleep(0.05)
    assert not finals() and leg.said == "दो दही हैं"
    clock[0] = 101.0 + translate.PARTIAL_FINAL_S + 0.1
    await wait_until(finals)
    await asyncio.sleep(0.05)  # ... and only once
    assert [(m.role, m.text, m.lang, m.channel) for m in finals()] == [("aira", "दो दही हैं", "hi", "customer")]
    assert leg.said == ""
    customer.push(LiveEvent("output_transcript", text="बीस रुपये"))  # the next translation starts clean
    await wait_until(lambda: leg.said == "बीस रुपये")
    clock[0] += translate.PARTIAL_FINAL_S + 0.1
    await wait_until(lambda: len(finals()) == 2)
    assert finals()[-1].text == "बीस रुपये"


async def test_a_stop_that_cancels_translate_start_leaves_no_session_open(live, monkeypatch):
    s, _, bridge, _ = live
    gate = asyncio.Event()

    class Slow(FakeLeg):
        async def start(self, target):
            await gate.wait()

    monkeypatch.setattr(translate, "backend_factory", Slow)
    task = asyncio.ensure_future(translate_tools.translate_start("Hindi"))
    await wait_until(lambda: len(FakeLeg.made) == 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(leg.closed for leg in FakeLeg.made)
    assert translate.active(s.session_id) is None and not bridge.audio_routed
