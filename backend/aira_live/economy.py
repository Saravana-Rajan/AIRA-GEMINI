"""Economy voice: routine turns without a busy Gemini Live session (AIRA_ECONOMY=1, default off).

    mic PCM -> end of speech -> speech-to-text -> the SAME AIRA agent and tools on a text model -> text-to-speech

- ``Endpointer``: a simple energy-based end-of-speech detector over the phone's 16 kHz PCM16.
- ``transcribe``: Gemini Transcribe (``model_for("transcribe")``, Interactions API) for the languages it
  supports; any other language (Tamil) goes to the Flash read model with a "transcribe verbatim" instruction.
- ``AdkTextAgent``: an ADK text ``Runner`` over the same prompt (``prompt.build_system_prompt``) and the same
  tool functions (``tools.active_tools`` wrapped by ``tool_runtime``), so confirmation-before-commit works as in
  Live. Tools that need the camera are replaced by stubs of the same name that hand the turn back to Live.
- ``synthesize``: Gemini TTS (``model_for("tts")``, Interactions API) streamed as 24 kHz PCM16, the format the
  phone already plays from Live.
- ``EconomySession``: one phone session in economy mode. It stands where the ``LiveBridge`` stands in
  ``sessions`` (``speak_notice`` / ``send_text``), so notices and tapped confirmations still reach the owner.
  The number safety check (``aira_live.safety``) runs BEFORE the reply is spoken.
- ``EconomyVoice``: the per-session switch between Live and economy (the ``economy_mode`` tool, ``hello.economy``
  and the automatic handback for camera questions). While economy is on, the Live session is closed.

Limits (shared/docs/ops/economy-voice.md): higher latency, no barge-in, no camera.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import inspect
import io
import logging
import os
import re
import time
import wave
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Literal, Protocol

from aira_live import config, live_bridge, monitor, safety, tool_runtime
from aira_live.contracts import AudioOutMsg, CueMsg, ErrorMsg, TranscriptMsg
from aira_live.diag import diag, trunc
from aira_live.models import model_for
from aira_live.prompt import LANG_NAME, build_system_prompt, last_catalog_facts, last_vocabulary, unclear_note
from aira_live.session import NOTICE_DEDUPE_S, notice_key
from aira_live.system_lines import line

if TYPE_CHECKING:
    from aira_live.session import Session

log = logging.getLogger(__name__)
_monotonic = time.monotonic  # tests swap in a clock

MIC_RATE = 16_000
TTS_RATE = 24_000  # the only rate asked for: the phone plays 24 kHz, and the TTS API rejects 16 kHz
TTS_VOICE = "Kore"
TTS_FRAME_BYTES = 9_600  # 200 ms of 24 kHz PCM16 per ``audio`` message

# ---------------------------------------------------------------------------------------------------------------
# End of speech
# ---------------------------------------------------------------------------------------------------------------
VAD_RMS = 500            # int16 RMS above this is speech (env AIRA_ECONOMY_VAD_RMS)
VAD_FRAME_MS = 20
VAD_START_MS = 120       # this much speech starts an utterance
VAD_SILENCE_MS = 700     # this much silence after speech ends it
VAD_PREROLL_MS = 200     # audio kept from before the speech started
VAD_MAX_S = 20.0         # an utterance is cut here (the timeout)
SILENCE_RMS = 100        # an utterance quieter than this overall is not sent to speech-to-text at all


def _rms(frame: bytes) -> float:
    samples = memoryview(frame).cast("h")
    if not len(samples):
        return 0.0
    return (sum(x * x for x in samples) / len(samples)) ** 0.5


class Endpointer:
    """Energy-based end of speech. ``feed(pcm)`` returns one whole utterance (PCM16 bytes, with a short
    pre-roll) when the speaker has been silent for ``silence_ms`` after speaking, or when ``max_s`` is reached;
    otherwise None. Pure: no clock, time is counted in audio."""

    def __init__(self, rate: int = MIC_RATE, threshold: float | None = None, start_ms: int = VAD_START_MS,
                 silence_ms: int = VAD_SILENCE_MS, max_s: float = VAD_MAX_S, preroll_ms: int = VAD_PREROLL_MS):
        if threshold is None:
            threshold = float(os.getenv("AIRA_ECONOMY_VAD_RMS") or VAD_RMS)
        self.threshold = threshold
        self._frame = rate * 2 * VAD_FRAME_MS // 1000
        self._start_frames = max(1, start_ms // VAD_FRAME_MS)
        self._silence_frames = max(1, silence_ms // VAD_FRAME_MS)
        self._max_frames = max(1, int(max_s * 1000) // VAD_FRAME_MS)
        self._pre: deque[bytes] = deque(maxlen=max(1, preroll_ms // VAD_FRAME_MS) + self._start_frames)
        self.reset()

    def reset(self) -> None:
        self._rest = b""
        self._pre.clear()
        self._utt: list[bytes] = []
        self._loud = self._quiet = 0
        self._speaking = False

    @property
    def speaking(self) -> bool:
        return self._speaking

    def feed(self, pcm: bytes) -> bytes | None:
        data = self._rest + pcm
        n = len(data) - len(data) % self._frame
        self._rest = data[n:]
        done: bytes | None = None
        for i in range(0, n, self._frame):
            out = self._step(data[i:i + self._frame])
            if out is not None and done is None:
                done = out  # at most one utterance per feed: phone chunks are far shorter than an utterance
        return done

    def flush(self) -> bytes | None:
        """End the utterance now (an explicit end of turn). None when nobody was speaking."""
        out = b"".join(self._utt) if self._speaking else None
        self.reset()
        return out

    def _step(self, frame: bytes) -> bytes | None:
        loud = _rms(frame) >= self.threshold
        if not self._speaking:
            self._pre.append(frame)
            self._loud = self._loud + 1 if loud else 0
            if self._loud >= self._start_frames:
                self._speaking, self._utt, self._quiet = True, list(self._pre), 0
                self._pre.clear()
            return None
        self._utt.append(frame)
        self._quiet = 0 if loud else self._quiet + 1
        if self._quiet >= self._silence_frames or len(self._utt) >= self._max_frames:
            return self.flush()
        return None


# ---------------------------------------------------------------------------------------------------------------
# Speech-to-text
# ---------------------------------------------------------------------------------------------------------------
# Base languages sent to Gemini Transcribe. It supports about 85 languages (en-IN and hi-IN among them) but NOT
# Tamil (ta-IN); only the ones checked for AIRA's shops are listed, every other language takes the Flash path.
TRANSCRIBE_LANGS: frozenset[str] = frozenset({"en", "hi"})
STT_TIMEOUT_S = 12.0
FLASH_TRANSCRIBE = (
    "Transcribe the speech in this audio verbatim, in the language and script it is spoken in. Do not "
    "translate, do not answer it, do not describe sounds, add nothing. If there is no speech, reply with "
    "nothing at all.")
MAX_VOCAB_HINTS = 60
_client: Any = None


def set_client(c: Any) -> None:
    """Inject the Interactions client (tests). None resets to the real one."""
    global _client
    _client = c


def client() -> Any:
    """The google-genai client for the Interactions API (v1beta): Transcribe and TTS."""
    global _client
    if _client is None:
        from google import genai

        _client = genai.Client(api_key=config.load().gemini_api_key, http_options={"api_version": "v1beta"})
    return _client


def _bases(languages) -> list[str]:
    out: list[str] = []
    for code in languages or ():
        base = str(code or "").strip().lower().split("-")[0]
        if base and base not in out:
            out.append(base)
    return out


def transcribe_route(languages) -> tuple[Literal["transcribe", "flash"], list[str]]:
    """Which speech-to-text path the expected ``languages`` take: Gemini Transcribe (with its BCP-47
    ``language_codes``) only when it supports EVERY one of them; else the Flash fallback (Tamil, anything
    unknown, or no language at all)."""
    bases = _bases(languages)
    if bases and all(b in TRANSCRIBE_LANGS for b in bases):
        return "transcribe", live_bridge.transcription_language_codes(bases)
    return "flash", live_bridge.transcription_language_codes(bases)


def wav_bytes(pcm16: bytes, rate: int = MIC_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16)
    return buf.getvalue()


async def _transcribe_api(wav: bytes, codes: list[str]) -> str:
    resp = await asyncio.wait_for(client().aio.interactions.create(
        model=model_for("transcribe"),
        input=[{"type": "audio", "data": base64.b64encode(wav).decode(), "mime_type": "audio/wav"}],
        generation_config={"transcription_config": {"language_codes": codes}},
    ), STT_TIMEOUT_S)
    return str(getattr(resp, "output_text", "") or "").strip()


async def _transcribe_flash(wav: bytes, bases: list[str], vocabulary=()) -> str:
    from google.genai import types

    from aira_live.vision import gemini as vgemini

    prompt = FLASH_TRANSCRIBE
    names = [LANG_NAME[b] for b in bases if b in LANG_NAME]
    if names:
        prompt += " The speaker most likely speaks " + " or ".join(names) + "."
    vocab = [str(v) for v in vocabulary if v][:MAX_VOCAB_HINTS]
    if vocab:
        prompt += " Words that may occur: " + ", ".join(vocab) + "."
    resp = await asyncio.wait_for(vgemini.client().aio.models.generate_content(
        model=model_for("read"), contents=[types.Part.from_bytes(data=wav, mime_type="audio/wav"), prompt],
    ), STT_TIMEOUT_S)
    return str(getattr(resp, "text", "") or "").strip()


async def transcribe(pcm16: bytes, languages, vocabulary=()) -> str:
    """One utterance (16 kHz PCM16) -> its text, in the spoken language. Gemini Transcribe when it supports the
    expected ``languages``; the Flash read model otherwise, and also when Transcribe fails."""
    if _rms(pcm16) < SILENCE_RMS:  # near-digital silence: a Flash read invents words for it (real API, 2026-12-06)
        return ""
    route, codes = transcribe_route(languages)
    wav = wav_bytes(pcm16)
    started = time.perf_counter()
    text = None
    if route == "transcribe":
        try:
            text = await _transcribe_api(wav, codes)
        except Exception as exc:
            log.warning("economy: transcribe failed, falling back to flash: %r", exc)
            route = "flash_after_error"
    if text is None:
        text = await _transcribe_flash(wav, _bases(languages), vocabulary)
    diag("latency", stage="economy_stt", route=route, ms=round((time.perf_counter() - started) * 1000),
         audio_ms=len(pcm16) * 1000 // (MIC_RATE * 2))
    return text


# ---------------------------------------------------------------------------------------------------------------
# Text-to-speech
# ---------------------------------------------------------------------------------------------------------------
async def synthesize(text: str) -> AsyncIterator[bytes]:
    """``text`` as streamed speech: headerless 24 kHz mono PCM16 chunks (the language is detected from the
    text; Tamil, Hindi and English are supported)."""
    result = client().aio.interactions.create(
        model=model_for("tts"),
        input=[{"type": "user_input", "content": [{"type": "text", "text": text}]}],
        response_format={"type": "audio", "mime_type": "audio/l16", "sample_rate": TTS_RATE},
        generation_config={"speech_config": [{"voice": os.getenv("AIRA_TTS_VOICE") or TTS_VOICE}]},
        stream=True,
    )
    stream = await result if inspect.isawaitable(result) else result
    async for event in stream:
        if getattr(event, "event_type", None) != "step.delta":
            continue
        delta = getattr(event, "delta", None)
        data = getattr(delta, "data", None)
        if getattr(delta, "type", None) != "audio" or not data:
            continue
        yield data if isinstance(data, (bytes, bytearray)) else base64.b64decode(data)


async def pcm_frames(chunks: AsyncIterator[bytes], size: int = TTS_FRAME_BYTES) -> AsyncIterator[bytes]:
    """Re-cut a PCM16 stream into frames of at most ``size`` bytes, always a whole number of samples."""
    rest = b""
    async for chunk in chunks:
        rest += bytes(chunk)
        while len(rest) >= size:
            yield rest[:size]
            rest = rest[size:]
    even = len(rest) - len(rest) % 2
    if even:
        yield rest[:even]


# ---------------------------------------------------------------------------------------------------------------
# The same agent on a text model
# ---------------------------------------------------------------------------------------------------------------
# Tools that need the camera (frames from the phone, Robotics-ER, the walk, the switch board). In economy mode
# each is a stub of the same name and signature: calling it hands the turn back to Gemini Live.
CAMERA_TOOLS: frozenset[str] = frozenset({
    "camera_ask", "product_identify", "product_find", "describe_mode", "delivery_count", "invoice_check",
    "walk_to", "light_switch_find",
})
# Live-only system reports (answers to [NAV CHECK] / [SCENE CHECK]): never part of the text agent.
LIVE_ONLY_TOOLS: frozenset[str] = frozenset({"nav_report", "scene_report"})
HANDBACK_RESULT = {"ok": False, "handback": True, "status": "error", "retryable": False, "say_en": "",
                   "message": "This needs the camera. Live voice is taking over now: say nothing more."}
ECONOMY_RULES = (
    "\n\nECONOMY VOICE MODE (this conversation): you receive the owner's words as text (a transcript of his "
    "speech) and your reply text is read aloud by a speech engine. Reply with ONLY the words to say: short plain "
    "sentences in the language he is speaking, no markdown, no lists, no emojis, no stage directions. Every rule "
    "above still applies: confirmation before any commit, and numbers only from tool results. A tool finishes "
    "before you answer, so never say a holding line. You cannot see the camera in this mode: for anything that "
    "needs seeing (what is in front of him, reading, counting, finding or identifying something, walking or "
    "guiding) call the camera tool as usual, or camera_handback when no tool fits, and say nothing; live voice "
    "takes over and answers. When he asks to leave economy voice, call economy_mode with on=false."
)
# Clear camera intents, caught on the transcript before the text model runs (English, Hindi, Tamil).
_CAMERA_INTENT = re.compile(
    r"what(?:'s| is| do you see)?\b.{0,24}\b(?:in front of me|ahead of me|around me|in my hand|am i holding)"
    r"|\bwhat (?:is|are) (?:this|that|these|those)\b|\bwhat do you see\b|\bcan you see\b|\bdescribe (?:this|the|my|what)"
    r"|\blook at\b|\bread (?:this|that|it|the)\b|\bcount (?:this|these|the|them|how)\b|\bhow many\b.{0,30}\b(?:here|in front|on the (?:shelf|table|counter))"
    r"|\bwalk with me\b|\bwalk me\b|\bguide me\b|\btake me to\b|\bwalk to\b|\bwhere is the (?:door|switch|light)"
    r"|सामने क्या|ये क्या है|यह क्या है|क्या दिख|देखो|देखकर|पढ़ो|पढ़कर|गिनो|गिनकर|ले चलो|रास्ता दिखा"
    r"|முன்னால் என்ன|முன்னாடி என்ன|இது என்ன|என்ன தெரி|பார்த்து|பாரு|படி(?:த்து|ச்சு)|எண்ணி|வழி காட்டு|நடக்க|அழைத்து",
    re.IGNORECASE)


def needs_camera(text: str) -> bool:
    """True for an utterance that clearly asks for the camera or the walk: it goes back to Live at once."""
    return bool(_CAMERA_INTENT.search(text or ""))


def _camera_stub(fn: Callable[..., Any], trigger: Callable[[str], None]) -> Callable[..., Awaitable[dict]]:
    @functools.wraps(fn)  # same name, doc and signature: the model sees the tool it knows
    async def stub(*_args: Any, **_kwargs: Any) -> dict:
        trigger(fn.__name__)
        return dict(HANDBACK_RESULT)

    return stub


def economy_tools(session: Session, settings: config.Settings, handback: Callable[[str], None]) -> list:
    """The text agent's tools: the SAME functions Live gets (``tools.active_tools`` with the same flags, wrapped
    by ``tool_runtime`` so each call has its session, is logged and is recorded for the safety check), with the
    camera tools replaced by handback stubs, the Live-only reports left out, and ``camera_handback`` added."""
    from aira_live.tools import active_tools

    async def camera_handback(reason: str) -> dict:
        """Hand this turn to live voice because it needs the camera or eyes and no other tool fits (what is in
        front of the owner, anything he shows or points at, walking). Say nothing after calling it."""
        handback("camera_handback")
        return dict(HANDBACK_RESULT)

    fns: list = []
    for fn in active_tools(settings.er2, settings.walk, settings.scene_memory, settings.lowlight, settings.torch,
                           economy=True):
        if fn.__name__ in LIVE_ONLY_TOOLS:
            continue
        fns.append(_camera_stub(fn, handback) if fn.__name__ in CAMERA_TOOLS else fn)
    fns.append(camera_handback)
    return tool_runtime.live_tools(fns, session)  # no NON_BLOCKING / SILENT: those are Live behaviours


async def economy_prompt(session: Session, settings: config.Settings) -> str:
    """The Live system prompt of this session (same flags as ``main._start_live``) plus the economy rules."""
    prompt = await build_system_prompt(
        session.shop_id, session.lang, session.verbosity, **({} if settings.er2 else {"er2": False}),
        **({"walk": True} if settings.walk else {}), **({"scene": True} if settings.scene_memory else {}))
    return prompt + ECONOMY_RULES


class TextAgent(Protocol):
    async def start(self, system_prompt: str, tools: list) -> None: ...
    async def ask(self, text: str) -> str: ...
    async def close(self) -> None: ...


class AdkTextAgent:
    """Production text agent: the same ADK ``Agent`` definition as ``AdkLiveBackend`` (name, instruction
    provider, tool list) on ``model_for("economy_text")``, run turn by turn with ``Runner.run_async``. The ADK
    session keeps the conversation, so a "yes" after a proposal is understood."""

    APP_NAME = "aira-economy"

    def __init__(self, session: Session, model: Any = None):
        self._s = session
        self._model = model  # tests pass an ADK BaseLlm; None = model_for("economy_text")
        self._runner = None
        self._sid: str | None = None

    async def start(self, system_prompt: str, tools: list) -> None:
        from google.adk.agents import Agent
        from google.adk.runners import InMemoryRunner

        # A provider (not a str) so ADK never treats {braces} in shop data as session-state templates.
        agent = Agent(name="aira", model=self._model or model_for("economy_text"),
                      instruction=lambda _ctx: system_prompt, tools=list(tools))
        self._runner = InMemoryRunner(agent=agent, app_name=self.APP_NAME)
        adk_session = await self._runner.session_service.create_session(app_name=self.APP_NAME,
                                                                        user_id=self._s.uid)
        self._sid = adk_session.id

    async def ask(self, text: str) -> str:
        from google.genai import types

        said: list[str] = []
        message = types.Content(role="user", parts=[types.Part(text=text)])
        async for event in self._runner.run_async(user_id=self._s.uid, session_id=self._sid, new_message=message):
            if getattr(event, "error_code", None):
                log.warning("economy model error %s: %s", event.error_code, getattr(event, "error_message", ""))
            if not event.is_final_response():
                continue
            for part in (getattr(event.content, "parts", None) or []):
                if getattr(part, "text", None) and not getattr(part, "thought", False):
                    said.append(part.text)
        return " ".join(t.strip() for t in said if t.strip())

    async def close(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            with suppress(Exception):
                await runner.close()


# ---------------------------------------------------------------------------------------------------------------
# One session in economy mode
# ---------------------------------------------------------------------------------------------------------------
Transcriber = Callable[..., Awaitable[str]]
Synthesizer = Callable[[str], AsyncIterator[bytes]]
# (reason, the owner's words to answer in Live or None)
HandbackFn = Callable[[str, str | None], None]
PLAYBACK_TAIL_S = 0.3  # the mic stays ignored this long after AIRA's speech should have finished playing
_MARKUP = re.compile(r"[*_`#>]+")


def speakable(text: str) -> str:
    """The reply as plain words for the speech engine (markdown marks dropped, spaces collapsed)."""
    return re.sub(r"\s+", " ", _MARKUP.sub("", text or "")).strip()


class EconomySession:
    """The voice of one phone session while economy mode is on (it stands where the LiveBridge stands)."""

    RECENT_RESULT_TURNS = 2

    def __init__(self, session: Session, agent: TextAgent, *, transcriber: Transcriber | None = None,
                 synthesizer: Synthesizer | None = None, endpointer: Endpointer | None = None,
                 on_handback: HandbackFn | None = None):
        self.session = session
        self.agent = agent
        self._transcribe = transcriber or transcribe
        self._tts = synthesizer or synthesize
        self._ep = endpointer or Endpointer()
        self._on_handback = on_handback
        self._closed = False
        self._lock = asyncio.Lock()          # one turn at a time
        self._tasks: set[asyncio.Task] = set()
        self._voice_busy = False             # an utterance is being transcribed / answered / spoken
        self._answering = False
        self._deaf_until = float("-inf")     # AIRA's own speech is still playing on the phone (no barge-in)
        self._handback: str | None = None    # set by a camera stub / economy_mode(off) during a turn
        self._notices: dict[str, float] = {}
        self._recent: deque[list[dict]] = deque(maxlen=self.RECENT_RESULT_TURNS)
        self.last_speech_at = float("-inf")

    # ---------- what other modules read on a bridge ----------
    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def answering(self) -> bool:
        return self._answering

    @property
    def user_speaking(self) -> bool:
        return self._ep.speaking

    @property
    def stopped(self) -> bool:
        return False

    @property
    def in_turn(self) -> bool:
        return self._lock.locked()

    def lang_name(self) -> str:
        return LANG_NAME.get(str(self.session.lang or "en"), "English")

    async def request_nav_check(self, _text: str) -> bool:
        return False  # no video in economy mode: a walk cannot be guided from here

    # ---------- lifecycle ----------
    async def close(self) -> None:
        """Cancel the turns in flight and close the text agent. Idempotent; safe from inside a turn."""
        self._closed = True
        await self._cancel_turns()
        with suppress(Exception):
            await self.agent.close()

    async def _cancel_turns(self) -> None:
        me = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not me]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await t

    def _spawn(self, coro: Awaitable[None], name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=f"economy-{name}-{self.session.session_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def idle(self) -> None:
        """Wait until every queued turn has finished (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---------- phone -> economy ----------
    async def send_audio(self, pcm16_b64: str) -> None:
        """Mic audio (16 kHz PCM16, base64). Ignored while a spoken turn is being answered or AIRA's speech is
        still playing: economy mode has no barge-in."""
        if self._closed:
            return
        if self._voice_busy or _monotonic() < self._deaf_until:
            self._ep.reset()
            return
        try:
            pcm = base64.b64decode(pcm16_b64, validate=True)
        except (binascii.Error, ValueError):
            return
        utterance = self._ep.feed(pcm)
        if utterance:
            self._voice_busy = True
            self._spawn(self._voice_turn(utterance), "voice")

    async def send_text(self, text: str, _notice: bool = False, user_turn: bool = False) -> None:
        """Typed text (``user_turn``), a tapped confirmation's note or a notice: answered by the text agent and
        spoken, after any turn already running."""
        if self._closed or not text.strip():
            return
        self._spawn(self._text_turn(text, typed=user_turn), "text")

    async def speak_notice(self, text: str, urgent: bool = False) -> None:
        """A vendor reply, an alert or a payment line (``sessions.deliver``): the facts go to the text agent,
        which tells the owner in the language he is speaking. The same notice within ``NOTICE_DEDUPE_S`` is
        told once, as on the LiveBridge."""
        key = notice_key(text)
        if not key or self._closed:
            return
        now = _monotonic()
        for stale in [k for k, at in self._notices.items() if now - at > NOTICE_DEDUPE_S]:
            del self._notices[stale]
        if key in self._notices:
            return
        self._notices[key] = now
        prefix = live_bridge.URGENT_PREFIX if urgent else live_bridge.NOTICE_PREFIX
        self._spawn(self._text_turn(f"{prefix}: {text}", typed=False), "notice")

    async def hard_stop(self) -> None:
        """Long-press Stop: the answer in flight is dropped (tool calls are cancelled by ``tool_runtime.stop``)."""
        await self._cancel_turns()
        self._reset_listening()

    def user_turn(self) -> None:
        """A talk tap: the phone has cut AIRA's speech, so the mic counts again at once."""
        self._deaf_until = float("-inf")

    def defer_handback(self, reason: str) -> None:
        """Called from a tool during a turn: when the turn ends, Live takes over instead of a spoken reply."""
        self._handback = reason

    def _reset_listening(self) -> None:
        self._voice_busy = self._answering = False
        self._deaf_until = float("-inf")
        self._ep.reset()

    # ---------- turns ----------
    async def _voice_turn(self, pcm: bytes) -> None:
        s = self.session
        try:
            async with self._lock:
                started = _monotonic()
                languages = [s.lang, *(getattr(s, "languages", None) or [])]
                try:
                    text = (await self._transcribe(pcm, languages, last_vocabulary(str(s.shop_id or "")))).strip()
                except Exception:
                    log.exception("economy: speech-to-text failed (session %s)", s.session_id)
                    await self._fail()
                    return
                if not text:
                    return  # noise, or speech not meant for AIRA
                self.last_speech_at = _monotonic()
                step = s.judge(text)
                await s.send(TranscriptMsg(role="user", text=text, final=True, lang=step.lang,
                                           unclear=True if step.unclear else None))
                diag("transcript", session=s.session_id, role="user", text=trunc(text), final=True,
                     lang=step.lang, unclear=step.unclear or None, economy=True)
                self._notify_listeners(text)
                if needs_camera(text):  # a clear camera / walk intent: Live answers it
                    self._hand_back("camera_intent", text)
                    return
                prompt = f"{unclear_note(step.heard or '', step.lang)}\n{text}" if step.unclear else text
                await self._answer(prompt, replay=text, started=started)
        finally:
            self._voice_busy = False

    async def _text_turn(self, text: str, typed: bool) -> None:
        async with self._lock:
            if typed and needs_camera(text):
                self._hand_back("camera_intent", text)
                return
            await self._answer(text, replay=text if typed else None, started=_monotonic())

    async def _answer(self, prompt: str, replay: str | None, started: float) -> None:
        s = self.session
        self._handback = None
        monitor.status(s, "thinking")
        try:
            reply = await self._ask_checked(prompt)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("economy: the text agent failed (session %s)", s.session_id)
            await self._fail()
            return
        if self._handback:  # a camera tool was called, or the owner switched economy off
            self._hand_back(self._handback, replay)
            return
        diag("latency", stage="economy_reply", session=s.session_id, ms=round((_monotonic() - started) * 1000))
        await self._speak(reply)
        monitor.count_turn(s.session_id)

    async def _ask_checked(self, prompt: str) -> str:
        """The agent's reply to ``prompt``, checked by ``aira_live.safety`` BEFORE it is spoken: money and
        stock numbers must come from tool results, an exact object count too. A failing reply gets one
        correction round (the same instruction Live gets); if that fails as well, a fixed "not sure" line is
        said instead. Nothing unverified reaches the speaker."""
        s = self.session
        reply = speakable(await self.agent.ask(prompt))
        current = self._take_tool_results()
        facts = last_catalog_facts(str(getattr(s, "shop_id", "") or ""))
        backing = current + [r for turn in self._recent for r in turn] + ([facts] if facts else [])
        verdict = await self._verdict(reply, current, backing)
        if not verdict.ok and not self._handback:
            log.warning("economy: reply held back, numbers no tool returned: %s", verdict.unexpected)
            diag("economy", severity="WARNING", event="safety_block", session=s.session_id,
                 unexpected=verdict.unexpected, unverified=verdict.unverified)
            await s.send(CueMsg(cue="warn"))
            reply = speakable(await self.agent.ask(
                safety.correction_text(verdict.unexpected, s.lang, unverified=verdict.unverified)))
            more = self._take_tool_results()
            current, backing = current + more, backing + more
            if not (await self._verdict(reply, current, backing)).ok:
                reply = line("economy.unsure", s.lang)
        if current:
            self._recent.append(current)
        return reply

    @staticmethod
    async def _verdict(spoken: str, current: list[dict], backing: list[dict]) -> safety.SafetyVerdict:
        if not spoken or not (current or safety.states_object_count(spoken)):
            return safety.SafetyVerdict(ok=True)
        verdict = safety.check_turn(spoken, current, backing)
        if verdict.ok and verdict.needs_llm:
            verdict = await safety.llm_verify(spoken, backing)
        return verdict

    def _take_tool_results(self) -> list[dict]:
        entries = getattr(self.session, "tool_results", None)
        if not entries:
            return []
        taken = [e.get("result", e) for e in entries if isinstance(e, dict)]
        entries.clear()
        return [r for r in taken if isinstance(r, dict) and not r.get("handback")]

    async def _speak(self, text: str) -> None:
        """The caption, then the speech as ``audio`` messages (24 kHz PCM16, like Live's)."""
        s = self.session
        if not text or self._closed:
            return
        await s.send(TranscriptMsg(role="aira", text=text, final=True))
        diag("transcript", session=s.session_id, role="aira", text=trunc(text), final=True, economy=True)
        self._answering = True
        sent = 0
        first_at: float | None = None
        started = _monotonic()
        try:
            async for frame in pcm_frames(self._tts(text)):
                if first_at is None:
                    first_at = _monotonic()
                    diag("latency", stage="economy_tts_first_audio", session=s.session_id,
                         ms=round((first_at - started) * 1000))
                await s.send(AudioOutMsg(pcm24=base64.b64encode(frame).decode()))
                sent += len(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("economy: text-to-speech failed (session %s)", s.session_id)
            if not sent:  # nothing was heard: the phone says the reply with its own voice
                await s.send(ErrorMsg(code="network", say=text))
        finally:
            self._answering = False
            self.last_speech_at = _monotonic()
            if first_at is not None:  # ignore the mic until the phone has finished playing what was sent
                self._deaf_until = first_at + sent / (TTS_RATE * 2) + PLAYBACK_TAIL_S
            self._ep.reset()

    async def _fail(self) -> None:
        with suppress(Exception):
            await self.session.send(ErrorMsg(code="network", say=line("live.unavailable", self.session.lang)))

    def _hand_back(self, reason: str, replay: str | None) -> None:
        self._handback = None
        diag("economy", event="handback", session=self.session.session_id, reason=reason, replay=bool(replay))
        if self._on_handback is not None:
            self._on_handback(reason, replay)

    def _notify_listeners(self, text: str) -> None:
        for cb in live_bridge.input_transcript_listeners(self.session.session_id):
            self._spawn(live_bridge.LiveBridge._run_listener(cb, text), "listener")


# ---------------------------------------------------------------------------------------------------------------
# Switching between Live and economy
# ---------------------------------------------------------------------------------------------------------------
ECONOMY_ON_EN = "Economy voice is on. The camera is off in this mode."
ECONOMY_OFF_NOTE = ("[SYSTEM NOTE] Economy voice is now off and live voice is back on. Tell the owner that in a "
                    "few words, in the language he is speaking.")
CAMERA_BACK_NOTE = ("[SYSTEM NOTE] Economy voice was on; this needs the camera, so live voice is back on. First "
                    "tell the owner in a few words that live voice is back on for the camera, in the language he "
                    "is speaking.")
ANSWER_NOW = " Then answer what he just asked: "
WALKING_EN = "Economy voice cannot start during a walk. Stop the walk first."

StartLive = Callable[[str | None], Awaitable[Any]]
AgentFactory = Callable[["Session"], TextAgent]
_VOICES: dict[str, "EconomyVoice"] = {}


def voice_of(session_id: str) -> "EconomyVoice | None":
    """The session's Live/economy switch; None when AIRA_ECONOMY is off (or the session has no voice)."""
    return _VOICES.get(session_id)


class EconomyVoice:
    """One session's voice: either a LiveBridge (``bridge``) or an EconomySession (``economy``), never both.

    ``start_live(handle)`` is ``main._start_live`` for this session (it attaches the bridge to ``sessions``);
    ``agent_factory`` builds the text agent (tests pass a fake)."""

    def __init__(self, session: Session, start_live: StartLive, agent_factory: AgentFactory | None = None,
                 bridge: Any = None, **economy_kw: Any):
        self.session = session
        self.bridge = bridge
        self.economy: EconomySession | None = None
        self._start_live = start_live
        self._agent_factory = agent_factory or AdkTextAgent
        self._economy_kw = economy_kw
        self._handle: str | None = None
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        _VOICES[session.session_id] = self

    @property
    def handle(self) -> str | None:
        """The Live resumption handle (from the running bridge, else the one saved when Live was closed)."""
        return getattr(self.bridge, "_handle", None) or self._handle

    @property
    def on(self) -> bool:
        return self.economy is not None

    def request(self, on: bool, reason: str = "owner") -> dict:
        """The ``economy_mode`` tool: switch in the background (a tool call must not close the session it runs
        in) and return the tool result."""
        if on == self.on:
            return {"ok": True, "economy": on, "changed": False,
                    "say_en": f"Economy voice is already {'on' if on else 'off'}."}
        if on and self.session.walking:
            return {"ok": False, "economy": False, "error": "WALKING", "say_en": WALKING_EN}
        if not on and self.economy is not None and self.economy.in_turn:
            self.economy.defer_handback(reason)  # the running turn ends first, then Live takes over
        else:
            self._spawn(self.to_economy() if on else self.to_live(reason))
        return {"ok": True, "economy": on, "changed": True, "say_en": "",
                "message": "Switching now. Say nothing more; the new voice tells the owner."}

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        task = asyncio.create_task(coro, name=f"economy-switch-{self.session.session_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _on_handback(self, reason: str, replay: str | None) -> None:
        self._spawn(self.to_live(reason, replay))

    async def settle(self) -> None:
        """Wait for the switches in flight (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def to_economy(self, announce: bool = True) -> bool:
        """Start the text agent, then close Live (billing stops) and put the economy session in its place.
        False, with Live untouched, when the text agent cannot start."""
        from aira_live import sessions

        async with self._lock:
            if self._closed or self.economy is not None:
                return self.economy is not None
            s = self.session
            settings = config.load()
            eco = EconomySession(s, self._agent_factory(s), on_handback=self._on_handback, **self._economy_kw)
            try:
                await eco.agent.start(await economy_prompt(s, settings),
                                      economy_tools(s, settings, eco.defer_handback))
            except Exception:
                log.exception("economy: start failed for session %s; staying on live voice", s.session_id)
                await eco.close()
                return False
            bridge, self.bridge = self.bridge, None
            if bridge is not None:
                self._handle = getattr(bridge, "_handle", None) or self._handle
                await bridge.close(keep_listeners=True)
            self.economy = eco
            sessions.attach_bridge(s.session_id, eco)  # notices and payment lines now speak through economy
            diag("economy", event="on", session=s.session_id, had_live=bridge is not None)
            monitor.event(s, "economy", on=True)
            if announce:
                await eco.speak_notice(ECONOMY_ON_EN)
            return True

    async def to_live(self, reason: str = "owner", replay: str | None = None) -> bool:
        """Reconnect Live (resuming its earlier conversation when the handle is still good), then close the
        economy session. Live tells the owner it is back and, after a handback, answers ``replay`` (his words).
        False, with economy still on, when Live cannot start."""
        async with self._lock:
            if self._closed or (self.economy is None and self.bridge is not None):
                return not self._closed
            bridge = await self._start_live(self._handle)
            if bridge is None:  # main._start_live has told the phone; economy (if any) keeps running
                return False
            eco, self.economy = self.economy, None
            self.bridge = bridge
            if eco is not None:
                await eco.close()
            s = self.session
            diag("economy", event="off", session=s.session_id, reason=reason, replay=bool(replay))
            monitor.event(s, "economy", on=False, reason=reason)
            if eco is not None:
                camera = reason != "owner"
                note = CAMERA_BACK_NOTE if camera else ECONOMY_OFF_NOTE
                if replay and camera:
                    note += ANSWER_NOW + replay
                await bridge.send_text(note, user_turn=True)
            return True

    async def close(self) -> None:
        """The session ended: stop switching and close the economy session (the caller closes the bridge)."""
        self._closed = True
        if _VOICES.get(self.session.session_id) is self:
            del _VOICES[self.session.session_id]
        me = asyncio.current_task()
        for t in [t for t in self._tasks if t is not me]:
            t.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await t
        eco, self.economy = self.economy, None
        if eco is not None:
            await eco.close()
        live_bridge.drop_input_transcript_listeners(self.session.session_id)
