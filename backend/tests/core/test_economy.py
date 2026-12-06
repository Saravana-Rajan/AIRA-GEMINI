"""Economy voice (aira_live.economy, AIRA_ECONOMY=1): speech -> text -> the same agent on a text model -> speech.

Everything is faked: the Interactions client (Transcribe, TTS), the Flash client, the text model (an ADK
``BaseLlm``) and the Live backend. No test touches the network.
"""
import asyncio
import base64
import struct
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from live_fakes import FakeBackend

from aira_live import config, confirm, economy, live_bridge, sessions, tools
from aira_live import main as main_mod
from aira_live.models import DEFAULTS, model_for
from aira_live.session import get_session
from aira_live.system_lines import line
from aira_live.tools.economy import economy_mode
from aira_live.vision import gemini as vgemini

ORIGIN = {"origin": "https://aira-shop.web.app"}
HELLO = {"t": "hello", "uid": "u1", "lang": "en", "verbosity": "short", "appVersion": "0.1.0"}


# ---------- fakes ----------
def loud(ms: int, amp: int = 6000) -> bytes:
    n = 16 * ms
    return struct.pack(f"<{n}h", *[amp if i % 2 else -amp for i in range(n)])


def quiet(ms: int) -> bytes:
    return b"\x00\x00" * 16 * ms


class FakeInteractions:
    """``client.aio.interactions``: records each create(); answers Transcribe with text and TTS with a stream."""

    def __init__(self, text="", audio=(), fail_transcribe=False):
        self.calls: list[dict] = []
        self.text, self.audio, self.fail_transcribe = text, list(audio), fail_transcribe

    async def create(self, **kw):
        self.calls.append(kw)
        if kw.get("stream"):
            return self._stream()
        if self.fail_transcribe:
            raise RuntimeError("transcribe down")
        return SimpleNamespace(output_text=self.text)

    async def _stream(self):
        yield SimpleNamespace(event_type="interaction.start")
        for chunk in self.audio:
            yield SimpleNamespace(event_type="step.delta",
                                  delta=SimpleNamespace(type="audio", data=base64.b64encode(chunk).decode()))
        yield SimpleNamespace(event_type="step.delta", delta=SimpleNamespace(type="text", data=None))
        yield SimpleNamespace(event_type="interaction.complete")


class FakeFlash:
    """``vision.gemini.client()``: records generate_content calls and answers with ``text``."""

    def __init__(self, text=""):
        self.calls: list[dict] = []
        self.text = text
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._gen))

    async def _gen(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(text=self.text)


@pytest.fixture
def clients():
    def _set(interactions: FakeInteractions, flash: FakeFlash | None = None):
        economy.set_client(SimpleNamespace(aio=SimpleNamespace(interactions=interactions)))
        vgemini.set_client(flash)
        return interactions, flash

    yield _set
    economy.set_client(None)
    vgemini.set_client(None)


class FakeAgent:
    """A scripted TextAgent: each step is a reply, or ``async (agent) -> reply`` that may call the tools."""

    def __init__(self, *script):
        self.script = list(script)
        self.asked: list[str] = []
        self.tools: dict = {}
        self.prompt = None
        self.closed = False

    async def start(self, system_prompt, tools):
        self.prompt = system_prompt
        self.tools = {getattr(t, "__name__", None) or t.name: t for t in tools}

    async def ask(self, text):
        self.asked.append(text)
        step = self.script.pop(0) if self.script else ""
        return await step(self) if callable(step) else step

    async def close(self):
        self.closed = True


async def tts_of(*chunks):
    async def tts(text):
        tts.said.append(text)
        for c in chunks:
            yield c

    tts.said = []
    return tts


def audio_of(rec) -> bytes:
    return b"".join(base64.b64decode(m.pcm24) for m in rec.msgs if m.t == "audio")


def captions(rec, role="aira") -> list[str]:
    return [m.text for m in rec.msgs if m.t == "transcript" and m.role == role]


class FakeBridge:
    """What EconomyVoice needs of a LiveBridge."""

    def __init__(self, handle="h1"):
        self._handle = handle
        self.closed_with = None
        self.sent: list[str] = []

    async def close(self, keep_listeners=False):
        self.closed_with = keep_listeners

    async def send_text(self, text, _notice=False, user_turn=False):
        self.sent.append(text)


@pytest.fixture
def eco_env(monkeypatch, mk_session):
    """An EconomyVoice on a fake Live bridge, a scripted agent and fake speech: ``voice, agent, rec, live``."""
    async def fake_prompt(shop_id, lang, verbosity, **kw):
        return f"prompt for {shop_id}"

    monkeypatch.setattr(economy, "build_system_prompt", fake_prompt)
    made: list = []

    async def _make(*script, heard="", lang="en", bridge=True):
        s, rec = mk_session(lang=lang)
        agent = FakeAgent(*script)
        live = SimpleNamespace(started=[], bridges=[])

        async def start_live(handle):
            live.started.append(handle)
            live.bridges.append(FakeBridge())
            sessions.attach_bridge(s.session_id, live.bridges[-1])
            return live.bridges[-1]

        async def transcriber(pcm, languages, vocabulary=()):
            transcriber.calls.append(languages)
            return heard

        transcriber.calls = []
        first = FakeBridge() if bridge else None
        sessions.register(s, first)
        voice = economy.EconomyVoice(s, start_live, agent_factory=lambda _s: agent, bridge=first,
                                     transcriber=transcriber, synthesizer=await tts_of(b"\x01\x00" * 100))
        made.append((s, voice))
        return SimpleNamespace(voice=voice, agent=agent, rec=rec, live=live, s=s, first=first,
                               transcriber=transcriber)

    yield _make
    for s, _voice in made:
        sessions.unregister(s)
        economy._VOICES.pop(s.session_id, None)
        live_bridge.drop_input_transcript_listeners(s.session_id)


async def speak_utterance(eco: economy.EconomySession) -> None:
    await eco.send_audio(base64.b64encode(loud(400) + quiet(800)).decode())
    await eco.idle()


# ---------- models and the flag ----------
def test_the_three_roles_are_in_models_and_nowhere_else():
    assert DEFAULTS["transcribe"] == "gemini-3.5-transcribe"
    assert DEFAULTS["tts"] == "gemini-3.8-flash-lite-tts"
    assert DEFAULTS["economy_text"] == "gemini-3.8-flash"  # the cheaper Flash; read A is Gemini 4 Hydrogen
    import inspect
    assert "gemini-" not in inspect.getsource(economy)


def test_flag_is_off_by_default_and_then_there_is_no_tool(monkeypatch):
    monkeypatch.delenv("AIRA_ECONOMY", raising=False)
    assert config.load().economy is False
    assert "economy_mode" not in {f.__name__ for f in tools.active_tools(True, walk=True, scene=True, light=True,
                                                                         torch=True)}
    monkeypatch.setenv("AIRA_ECONOMY", "1")
    assert config.load().economy is True
    assert "economy_mode" in {f.__name__ for f in tools.active_tools(economy=True)}


async def test_the_tool_without_a_voice_switch_says_unavailable(mk_session):
    from aira_live.session import current_session

    s, _ = mk_session()
    token = current_session.set(s)
    try:
        out = await economy_mode(True)
    finally:
        current_session.reset(token)
    assert out["ok"] is False and out["error"] == "UNAVAILABLE"


# ---------- end of speech ----------
def test_endpointer_returns_the_utterance_after_trailing_silence():
    ep = economy.Endpointer()
    assert ep.feed(quiet(500)) is None and not ep.speaking
    assert ep.feed(loud(300)) is None and ep.speaking
    assert ep.feed(quiet(400)) is None           # a pause inside the sentence
    assert ep.feed(loud(200)) is None
    utt = ep.feed(quiet(economy.VAD_SILENCE_MS + 40))
    assert utt is not None and not ep.speaking
    assert 900 * 32 <= len(utt) <= 2000 * 32 and len(utt) % 2 == 0   # speech + pause + pre-roll + the silence
    assert ep.feed(quiet(1000)) is None          # silence alone never makes an utterance


def test_endpointer_ignores_a_click_and_cuts_at_the_timeout():
    ep = economy.Endpointer(max_s=1.0)
    assert ep.feed(loud(40) + quiet(1000)) is None and not ep.speaking   # shorter than VAD_START_MS
    out = None
    for _ in range(60):
        out = out or ep.feed(loud(20))
    assert out is not None and len(out) == 1000 * 32   # nobody stopped talking: cut at max_s


# ---------- speech-to-text routing ----------
@pytest.mark.parametrize("languages,route,codes", [
    (["hi"], "transcribe", ["hi-IN"]),
    (["en", "hi"], "transcribe", ["en-IN", "hi-IN"]),
    (["en-IN"], "transcribe", ["en-IN"]),
    (["ta"], "flash", ["ta-IN"]),
    (["en", "ta"], "flash", ["en-IN", "ta-IN"]),   # one unsupported language sends the whole shop to Flash
    (["te"], "flash", ["te-IN"]),
    ([], "flash", []),
])
def test_transcribe_route(languages, route, codes):
    assert economy.transcribe_route(languages) == (route, codes)


async def test_hindi_and_english_go_to_gemini_transcribe(clients):
    inter, flash = clients(FakeInteractions(text=" दो पैकेट दूध "), FakeFlash("unused"))
    assert await economy.transcribe(loud(300), ["hi", "en"]) == "दो पैकेट दूध"
    (call,) = inter.calls
    assert call["model"] == model_for("transcribe")
    assert call["generation_config"] == {"transcription_config": {"language_codes": ["hi-IN", "en-IN"]}}
    (audio,) = call["input"]
    assert audio["type"] == "audio" and audio["mime_type"] == "audio/wav"
    assert base64.b64decode(audio["data"])[:4] == b"RIFF"
    assert flash.calls == []


async def test_tamil_goes_to_the_flash_read_model_verbatim(clients):
    inter, flash = clients(FakeInteractions(text="unused"), FakeFlash("இரண்டு பால் பாக்கெட்"))
    out = await economy.transcribe(loud(300), ["ta", "en"], vocabulary=["Aavin"])
    assert out == "இரண்டு பால் பாக்கெட்"
    assert inter.calls == []                       # Transcribe does not support Tamil: never asked
    (call,) = flash.calls
    assert call["model"] == model_for("read")
    instruction = call["contents"][-1]
    assert "verbatim" in instruction and "Do not translate" in instruction
    assert "Tamil" in instruction and "Aavin" in instruction
    assert call["contents"][0].inline_data.mime_type == "audio/wav"


async def test_a_transcribe_failure_falls_back_to_flash(clients):
    inter, flash = clients(FakeInteractions(fail_transcribe=True), FakeFlash("two milk packets"))
    assert await economy.transcribe(loud(300), ["en"]) == "two milk packets"
    assert len(inter.calls) == 1 and len(flash.calls) == 1


# ---------- text-to-speech ----------
async def test_tts_streams_24k_pcm_from_the_interactions_api(clients):
    inter, _ = clients(FakeInteractions(audio=[b"\x01\x02\x03", b"\x04\x05\x06\x07"]))
    chunks = [c async for c in economy.synthesize("வணக்கம்")]
    assert chunks == [b"\x01\x02\x03", b"\x04\x05\x06\x07"]
    (call,) = inter.calls
    assert call["model"] == model_for("tts") and call["stream"] is True
    assert call["input"] == [{"type": "user_input", "content": [{"type": "text", "text": "வணக்கம்"}]}]
    # 24 kHz only: the phone plays 24 kHz and the API rejects sample_rate 16000
    assert call["response_format"] == {"type": "audio", "mime_type": "audio/l16", "sample_rate": 24000}
    assert call["generation_config"] == {"speech_config": [{"voice": "Kore"}]}


async def test_the_reply_reaches_the_phone_as_caption_and_audio_frames(clients, mk_session):
    pcm = bytes(range(256)) * 100                                     # 25 600 bytes, sent in odd-sized chunks
    clients(FakeInteractions(audio=[pcm[:7], pcm[7:20001], pcm[20001:]]))
    s, rec = mk_session()
    eco = economy.EconomySession(s, FakeAgent("Added to the sale."))
    await eco.send_text("add two milk packets", user_turn=True)
    await eco.idle()
    assert captions(rec) == ["Added to the sale."]
    frames = [base64.b64decode(m.pcm24) for m in rec.msgs if m.t == "audio"]
    assert b"".join(frames) == pcm
    assert all(len(f) % 2 == 0 and len(f) <= economy.TTS_FRAME_BYTES for f in frames) and len(frames) == 3
    assert [m.t for m in rec.msgs][0] == "transcript"                 # the caption comes before the audio


async def test_tts_failure_lets_the_phone_say_the_reply_itself(mk_session):
    async def broken(text):
        raise RuntimeError("tts down")
        yield b""

    s, rec = mk_session()
    eco = economy.EconomySession(s, FakeAgent("Added to the sale."), synthesizer=broken)
    await eco.send_text("add two", user_turn=True)
    await eco.idle()
    assert [(m.t, getattr(m, "say", None)) for m in rec.msgs if m.t == "error"] == [("error", "Added to the sale.")]


# ---------- the voice turn ----------
async def test_a_spoken_turn_is_transcribed_answered_and_spoken(eco_env):
    env = await eco_env("Curd is 45 rupees.", "ok", heard="what is the price of curd")
    assert await env.voice.to_economy(announce=False)
    await speak_utterance(env.voice.economy)
    assert env.agent.asked == ["what is the price of curd"]
    user = [m for m in env.rec.msgs if m.t == "transcript" and m.role == "user"]
    assert [(m.text, m.final, m.lang) for m in user] == [("what is the price of curd", True, "en")]
    assert captions(env.rec) == ["Curd is 45 rupees."] and audio_of(env.rec) == b"\x01\x00" * 100
    assert env.transcriber.calls == [["en"]]


async def test_no_barge_in_while_aira_is_still_speaking(eco_env, monkeypatch):
    env = await eco_env("First answer.", "Second answer.", heard="hello there")
    await env.voice.to_economy(announce=False)
    eco = env.voice.economy
    now = [100.0]
    monkeypatch.setattr(economy, "_monotonic", lambda: now[0])
    await speak_utterance(eco)
    await speak_utterance(eco)                     # AIRA's own speech is still playing: the mic is ignored
    assert env.agent.asked == ["hello there"]
    now[0] += 5.0
    await speak_utterance(eco)
    assert env.agent.asked == ["hello there", "hello there"]


async def test_input_transcript_listeners_still_hear_the_owner(eco_env):
    heard: list[str] = []

    async def listener(text):
        heard.append(text)

    env = await eco_env("ok", heard="received 60 rupees")
    live_bridge.on_input_transcript(env.s.session_id, listener)
    await env.voice.to_economy(announce=False)
    assert env.first.closed_with is True           # Live closed, the soundbox listener kept
    await speak_utterance(env.voice.economy)
    assert heard == ["received 60 rupees"]
    await env.voice.close()
    assert live_bridge.input_transcript_listeners(env.s.session_id) == []


# ---------- the same agent and tools ----------
def test_economy_tools_are_the_live_tools_with_camera_stubs(mk_session, monkeypatch):
    monkeypatch.setenv("AIRA_WALK", "1")
    monkeypatch.setenv("AIRA_SCENE_MEMORY", "1")
    s, _ = mk_session()
    settings = config.load()
    wrapped = economy.economy_tools(s, settings, lambda name: None)
    by_name = {t.__name__: t for t in wrapped}
    live = {f.__name__: f for f in tools.active_tools(settings.er2, settings.walk, settings.scene_memory,
                                                      settings.lowlight, settings.torch, economy=True)}
    assert set(by_name) == (set(live) - economy.LIVE_ONLY_TOOLS) | {"camera_handback"}
    assert all(callable(t) and not hasattr(t, "behavior") for t in wrapped)   # no Live NON_BLOCKING tools
    for name in ("confirm_action", "sale_start", "sale_pay", "order_create", "stock_query", "economy_mode"):
        assert by_name[name].__wrapped__ is live[name]         # the very same function, wrapped by tool_runtime
    for name in economy.CAMERA_TOOLS & set(live):
        assert by_name[name].__wrapped__ is not live[name]     # a stub ...
        assert by_name[name].__doc__ == live[name].__doc__     # ... the model sees as the tool it knows
    assert economy.CAMERA_TOOLS <= set(tools.TOOLS_BY_NAME) and economy.LIVE_ONLY_TOOLS <= set(tools.TOOLS_BY_NAME)


async def test_the_text_runner_invokes_the_tools_of_the_registry(mk_session, monkeypatch):
    """A real ADK Runner on a scripted model: the model calls stock_query, ADK runs the registry function with
    the session set, and the model's final text is the reply."""
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    seen: dict = {}

    async def stock_query(product: str | None = None) -> dict:
        """How much of a product is in stock."""
        seen["session"], seen["product"] = get_session(), product
        return {"product": product, "quantity": 12, "say_en": "12 packets of curd."}

    monkeypatch.setattr(tools, "TOOL_FUNCS", [stock_query, tools.camera_ask, tools.confirm_action])
    requests: list = []

    class ScriptedLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            requests.append(llm_request)
            if len(requests) == 1:
                part = types.Part(function_call=types.FunctionCall(name="stock_query", args={"product": "curd"}))
            else:
                part = types.Part(text="There are 12 packets of curd.")
            yield LlmResponse(content=types.Content(role="model", parts=[part]))

    s, _ = mk_session()
    agent = economy.AdkTextAgent(s, model=ScriptedLlm(model="scripted"))
    await agent.start("You are AIRA. {not a template}" + economy.ECONOMY_RULES,
                      economy.economy_tools(s, config.load(), lambda name: None))
    try:
        assert await agent.ask("how much curd do we have") == "There are 12 packets of curd."
    finally:
        await agent.close()
    assert seen == {"session": s, "product": "curd"}
    assert [e["tool"] for e in s.tool_results] == ["stock_query"] and s.tool_results[0]["result"]["quantity"] == 12
    declared = {d.name for t in requests[0].config.tools for d in t.function_declarations}
    assert declared == {"stock_query", "camera_ask", "confirm_action", "camera_handback"}
    assert "ECONOMY VOICE MODE" in requests[0].config.system_instruction
    assert "{not a template}" in requests[0].config.system_instruction
    # the second model call carries the tool result: the same conversation
    assert any(p.function_response for c in requests[1].contents for p in c.parts)


async def test_a_tapped_confirmation_reaches_the_text_agent(eco_env):
    env = await eco_env("Order sent to Sakthi vendor.")
    await env.voice.to_economy(announce=False)
    await env.voice.economy.send_text("[CONFIRMATION] The owner answered 'yes' on the phone for cf_1.",
                                      user_turn=True)
    await env.voice.economy.idle()
    assert env.agent.asked[0].startswith("[CONFIRMATION]")
    assert captions(env.rec) == ["Order sent to Sakthi vendor."]


# ---------- safety ----------
async def _priced(agent):
    await agent.tools["sale_start"](items=[])     # a tool ran this turn: its numbers are the only ones allowed
    return "The total is 999 rupees."


@pytest.fixture
def sale_tool(monkeypatch):
    async def sale_start(items: list) -> dict:
        """Start a sale."""
        return {"total": 120, "say_en": "Total 120 rupees."}

    monkeypatch.setattr(tools, "TOOL_FUNCS", [sale_start, tools.camera_ask])


async def test_a_number_no_tool_returned_is_never_spoken(eco_env, sale_tool):
    env = await eco_env(_priced, "Sorry, the total is 120 rupees.")
    await env.voice.to_economy(announce=False)
    await env.voice.economy.send_text("bill it", user_turn=True)
    await env.voice.economy.idle()
    assert captions(env.rec) == ["Sorry, the total is 120 rupees."]      # 999 was never captioned or spoken
    assert env.voice.economy._tts.said == ["Sorry, the total is 120 rupees."]
    assert "999" in env.agent.asked[1] and "Correction needed" in env.agent.asked[1]
    assert [m.cue for m in env.rec.msgs if m.t == "cue"] == ["warn"]


async def test_a_second_wrong_number_becomes_the_fixed_not_sure_line(eco_env, sale_tool):
    env = await eco_env(_priced, "It is 950 rupees.", lang="hi")
    await env.voice.to_economy(announce=False)
    await env.voice.economy.send_text("bill it", user_turn=True)
    await env.voice.economy.idle()
    assert captions(env.rec) == [line("economy.unsure", "hi")]
    assert not any("9" in t for t in env.voice.economy._tts.said)


async def test_an_exact_count_without_a_tool_is_held_back_and_a_supported_reply_passes(eco_env, sale_tool):
    env = await eco_env("There are 7 bottles on the shelf.", "I cannot count without the camera.",
                        "Hello! How can I help?")
    await env.voice.to_economy(announce=False)
    eco = env.voice.economy
    await eco.send_text("how many bottles", user_turn=False)
    await eco.idle()
    await eco.send_text("hi", user_turn=False)
    await eco.idle()
    assert captions(env.rec) == ["I cannot count without the camera.", "Hello! How can I help?"]
    assert len(env.agent.asked) == 3                                     # only the count needed a correction


# ---------- switching and handback ----------
async def test_switching_on_closes_live_and_speaks_through_tts(eco_env):
    env = await eco_env("Economy voice is on. The camera is off.")
    out = env.voice.request(True)
    assert out["ok"] and out["changed"] and out["say_en"] == ""
    await env.voice.settle()
    eco = env.voice.economy
    await eco.idle()
    assert env.voice.on and env.voice.bridge is None
    assert env.first.closed_with is True                                 # the Live session is closed: no billing
    assert env.voice.handle == "h1"                                      # its handle is kept for the way back
    assert dict(sessions._REG)[env.s.session_id][1] is eco               # notices now speak through economy
    assert economy.ECONOMY_ON_EN in env.agent.asked[0] and env.agent.asked[0].startswith("[SYSTEM NOTE]")
    assert captions(env.rec) == ["Economy voice is on. The camera is off."] and audio_of(env.rec)
    assert "ECONOMY VOICE MODE" in env.agent.prompt and env.agent.prompt.startswith("prompt for")
    assert env.voice.request(True)["changed"] is False


async def test_a_notice_is_told_once_through_the_text_agent(eco_env):
    env = await eco_env("Vendor confirmed, delivery at 6 pm.", "again")
    await env.voice.to_economy(announce=False)
    assert await sessions.notify(env.s.shop_id, "Sakthi vendor confirmed: delivery at 6 pm.") == 1
    await env.voice.economy.speak_notice("Sakthi vendor confirmed: delivery at 6 pm.")
    await env.voice.economy.idle()
    assert len(env.agent.asked) == 1 and env.agent.asked[0].startswith(live_bridge.NOTICE_PREFIX)
    assert captions(env.rec) == ["Vendor confirmed, delivery at 6 pm."]


@pytest.mark.parametrize("text", [
    "what is in front of me", "What's in front of me?", "what is this", "can you see the shelf",
    "read this label", "walk with me to the door", "guide me to the counter", "count these packets",
    "मेरे सामने क्या है", "ये क्या है", "इसे पढ़ो", "எனக்கு முன்னால் என்ன இருக்கு", "இது என்ன", "வழி காட்டு",
])
def test_camera_intents(text):
    assert economy.needs_camera(text)


@pytest.mark.parametrize("text", [
    "add two milk packets to the sale", "what is the price of curd", "how much stock of ghee do we have",
    "order ten litres from Sakthi", "yes", "दो पैकेट दूध जोड़ो", "தயிர் விலை என்ன", "how many orders are open",
])
def test_routine_turns_stay_in_economy(text):
    assert not economy.needs_camera(text)


async def test_a_camera_question_goes_back_to_live_and_live_answers_it(eco_env):
    env = await eco_env("never asked", heard="what is in front of me")
    await env.voice.to_economy(announce=False)
    eco = env.voice.economy
    await speak_utterance(eco)
    await env.voice.settle()
    assert env.agent.asked == []                                         # the text model never saw it
    assert not env.voice.on and env.voice.economy is None and eco.closed and env.agent.closed
    assert env.live.started == ["h1"]                                    # Live resumed with the saved handle
    back = env.live.bridges[0]
    assert env.voice.bridge is back and dict(sessions._REG)[env.s.session_id][1] is back
    (note,) = back.sent
    assert note.startswith(economy.CAMERA_BACK_NOTE) and note.endswith("what is in front of me")
    assert captions(env.rec, "user") == ["what is in front of me"]
    assert captions(env.rec) == [] and audio_of(env.rec) == b""          # economy itself said nothing


async def test_a_camera_tool_call_from_the_text_model_hands_back(eco_env, monkeypatch):
    async def look(agent):
        out = await agent.tools["camera_ask"](question="is the milk expired", kind="read")
        assert out["handback"] is True
        return "Let me look."                                            # must never be spoken

    env = await eco_env(look, heard="is this milk still good")
    await env.voice.to_economy(announce=False)
    await speak_utterance(env.voice.economy)
    await env.voice.settle()
    assert not env.voice.on and env.live.bridges[0].sent[0].endswith("is this milk still good")
    assert captions(env.rec) == [] and audio_of(env.rec) == b""
    assert env.s.frames.recent(10) is None                               # the stub asked the phone for no frame


async def test_economy_off_by_voice_returns_to_live_and_says_so(eco_env):
    async def off(agent):
        out = await agent.tools["economy_mode"](on=False)
        assert out["ok"] and out["changed"]
        return ""

    env = await eco_env(off, heard="switch to normal voice")
    await env.voice.to_economy(announce=False)
    await speak_utterance(env.voice.economy)
    await env.voice.settle()
    assert not env.voice.on and env.live.bridges[0].sent == [economy.ECONOMY_OFF_NOTE]


async def test_live_failing_to_start_keeps_economy_running(eco_env):
    env = await eco_env("still here")
    await env.voice.to_economy(announce=False)

    async def no_live(handle):
        return None

    env.voice._start_live = no_live
    assert await env.voice.to_live("camera_ask", "what is this") is False
    assert env.voice.on and not env.voice.economy.closed


async def test_no_economy_during_a_walk(eco_env, monkeypatch):
    from aira_live.tools import walk

    env = await eco_env()
    monkeypatch.setitem(walk._ACTIVE, env.s.session_id, object())
    out = env.voice.request(True)
    assert out["ok"] is False and out["error"] == "WALKING" and not env.voice.on


async def test_stop_drops_the_answer_in_flight(eco_env):
    gate = asyncio.Event()

    async def slow(agent):
        await gate.wait()
        return "too late"

    env = await eco_env(slow)
    await env.voice.to_economy(announce=False)
    eco = env.voice.economy
    await eco.send_text("long question", user_turn=True)
    await asyncio.sleep(0)
    await eco.hard_stop()
    gate.set()
    await eco.idle()
    assert captions(env.rec) == [] and audio_of(env.rec) == b""


# ---------- the WebSocket ----------
@pytest.fixture
def real_mode(monkeypatch, fake_db):
    """Real mode with a FakeBackend per Live connection, a scripted text agent and fake speech."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("AIRA_ALLOW_NO_TOKEN", "1")
    previous = confirm._store
    confirm.set_store(confirm.MemoryProposalStore())
    backends: list[FakeBackend] = []
    agents: list[FakeAgent] = []

    async def fake_prompt(shop_id, lang, verbosity, **kw):
        return f"prompt for {shop_id}"

    def backend_factory(session):
        backends.append(FakeBackend())
        return backends[-1]

    def agent_factory(session):
        agents.append(FakeAgent("Economy voice is on.", "Curd is 45 rupees."))
        return agents[-1]

    async def tts(text):
        yield b"\x05\x00" * 50

    monkeypatch.setattr(main_mod, "build_system_prompt", fake_prompt)
    monkeypatch.setattr(economy, "build_system_prompt", fake_prompt)
    monkeypatch.setattr(economy, "synthesize", tts)
    monkeypatch.setattr(main_mod.app.state, "backend_factory", backend_factory)
    monkeypatch.setattr(main_mod.app.state, "economy_agent_factory", agent_factory, raising=False)
    yield SimpleNamespace(backends=backends, agents=agents)
    confirm.set_store(previous)


def _tool_names(backend: FakeBackend) -> set[str]:
    return {getattr(t, "__name__", None) or t.name for t in backend.tools}


def test_flag_off_means_live_only_even_when_the_app_asks(real_mode, monkeypatch):
    monkeypatch.delenv("AIRA_ECONOMY", raising=False)
    with TestClient(main_mod.app).websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_json({**HELLO, "economy": True})
        sid = ws.receive_json()["sessionId"]
        assert len(real_mode.backends) == 1 and real_mode.agents == []    # Live as always, no text agent
        assert "economy_mode" not in _tool_names(real_mode.backends[0])
        assert economy.voice_of(sid) is None
        ws.send_json({"t": "text", "text": "price of curd"})
        ws.send_json({"t": "stop"})
        assert ws.receive_json() == {"t": "cue", "cue": "done"}
        assert real_mode.backends[0].sent_text[0] == "price of curd"


def test_flag_on_gives_live_the_tool_and_hello_economy_never_opens_live(real_mode, monkeypatch):
    monkeypatch.setenv("AIRA_ECONOMY", "1")
    with TestClient(main_mod.app).websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_json(HELLO)                                               # no setting: Live, with the tool
        sid = ws.receive_json()["sessionId"]
        assert "economy_mode" in _tool_names(real_mode.backends[0]) and real_mode.agents == []
        assert economy.voice_of(sid) is not None and not economy.voice_of(sid).on
    assert economy.voice_of(sid) is None                                  # forgotten when the session ends
    real_mode.backends.clear()
    with TestClient(main_mod.app).websocket_connect("/ws", headers=ORIGIN) as ws:
        ws.send_json({**HELLO, "economy": True})
        got = [ws.receive_json() for _ in range(3)]                       # ready, then the spoken announcement
        assert real_mode.backends == [] and len(real_mode.agents) == 1    # Live was never opened
        ws.send_json({"t": "text", "text": "price of curd"})
        got += [ws.receive_json() for _ in range(2)]
        assert {m["t"] for m in got} == {"ready", "transcript", "audio"}
        assert [m["text"] for m in got if m["t"] == "transcript"] == ["Economy voice is on.", "Curd is 45 rupees."]
        assert base64.b64decode([m for m in got if m["t"] == "audio"][0]["pcm24"]) == b"\x05\x00" * 50
        assert real_mode.agents[0].asked[1] == "price of curd" and real_mode.backends == []
    assert real_mode.agents[0].closed


async def test_silence_is_not_sent_to_speech_to_text(monkeypatch):
    """Real API, 2026-12-06: a Flash read of digital silence invents words, so silence never reaches a model."""
    async def boom(*a, **k):
        raise AssertionError("no speech-to-text call for silence")
    monkeypatch.setattr(economy, "_transcribe_api", boom)
    monkeypatch.setattr(economy, "_transcribe_flash", boom)
    assert await economy.transcribe(bytes(32000), ["ta"]) == ""
    assert await economy.transcribe(bytes(32000), ["hi", "en"]) == ""
