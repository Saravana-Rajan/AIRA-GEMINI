"""Translator mode (AIRA_TRANSLATE=1): the owner serves a customer who speaks another language.

Two speech-to-speech translation sessions (``model_for("translate")``, the Live API) are fed from the same
microphone audio while the mode is on:

- ``to_owner`` (channel ``owner``): target = the owner's language. The customer's words come out in it.
- ``to_customer`` (channel ``customer``): target = the customer's language. The owner's words come out in it.

Each session has ONE target language and does not echo speech that is already in it
(``echo_target_language=False``), so whoever speaks, exactly one of the two answers. Their audio goes to the phone
as ``audio`` messages tagged with ``channel``; their captions as ``transcript`` messages (role ``aira``, with
``channel``), which the monitor shows as the customer's and the owner's lines.

While the mode is on the conversation session (``LiveBridge``) stays connected but gets no microphone audio
(``LiveBridge.route_audio``). The mode ends on a stop phrase heard in the input transcription
(``is_stop_phrase``), the long-press stop (``stop_session``, called by main.py), ``translate_stop`` (the tool),
two minutes without speech, the ``MAX_SESSION_S`` cap or a translation connection that cannot be reopened.
Then the microphone goes back to AIRA, who says so in one line.

Nothing here writes stock or money. The translation model takes audio only: no text, no video, no tools.
See shared/docs/ops/live-translate.md.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import sys
import time
import unicodedata
from array import array
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, Protocol

from aira_live import config, monitor
from aira_live.contracts import AudioOutMsg, TranscriptMsg, TranslateMsg
from aira_live.diag import diag, trunc
from aira_live.live_bridge import LiveEvent
from aira_live.session import notice_key

if TYPE_CHECKING:
    from aira_live.session import Session

log = logging.getLogger(__name__)

Channel = Literal["owner", "customer"]

# ---------- languages ----------
# Base BCP-47 code -> English name. The first six are the ones the translation docs name; the rest are among
# the "70+ others" and are refused by the API itself (translate_start then says it could not start) if a
# model version drops one.
LANGUAGES: dict[str, str] = {
    "ta": "Tamil", "hi": "Hindi", "en": "English", "te": "Telugu", "kn": "Kannada", "ml": "Malayalam",
    "bn": "Bengali", "mr": "Marathi", "gu": "Gujarati", "pa": "Punjabi", "ur": "Urdu",
    "ar": "Arabic", "fr": "French", "de": "German", "es": "Spanish", "ja": "Japanese", "zh": "Chinese",
}
# What the owner may call a language: its English name, its own name, and the Tamil and Hindi words for it.
_ALIASES: dict[str, tuple[str, ...]] = {
    "ta": ("tamil", "tamizh", "தமிழ்", "तमिल"),
    "hi": ("hindi", "हिंदी", "हिन्दी", "ஹிந்தி", "இந்தி", "ஹிந்தீ"),
    "en": ("english", "inglish", "ஆங்கிலம்", "இங்கிலீஷ்", "इंग्लिश", "अंग्रेज़ी", "अंग्रेजी"),
    "te": ("telugu", "తెలుగు", "தெலுங்கு", "तेलुगु", "तेलुगू"),
    "kn": ("kannada", "ಕನ್ನಡ", "கன்னடம்", "கன்னடா", "कन्नड़", "कन्नड"),
    "ml": ("malayalam", "മലയാളം", "மலையாளம்", "मलयालम"),
    "bn": ("bengali", "bangla", "বাংলা", "வங்காளம்", "பெங்காலி", "बंगाली", "बांग्ला"),
    "mr": ("marathi", "मराठी", "மராத்தி"),
    "gu": ("gujarati", "ગુજરાતી", "குஜராத்தி", "गुजराती"),
    "pa": ("punjabi", "panjabi", "ਪੰਜਾਬੀ", "பஞ்சாபி", "पंजाबी"),
    "ur": ("urdu", "اردو", "உருது", "उर्दू"),
    "ar": ("arabic", "العربية", "அரபி", "अरबी"),
    "fr": ("french", "français", "francais", "பிரெஞ்சு", "फ़्रेंच", "फ्रेंच"),
    "de": ("german", "deutsch", "ஜெர்மன்", "जर्मन"),
    "es": ("spanish", "español", "espanol", "ஸ்பானிஷ்", "स्पेनिश"),
    "ja": ("japanese", "日本語", "ஜப்பானீஸ்", "जापानी"),
    "zh": ("chinese", "mandarin", "中文", "சைனீஸ்", "चीनी"),
}
# Words dropped around a language name: "Hindi language", "ஹிந்தி மொழி", "हिंदी भाषा", "in Hindi".
_NAME_NOISE = frozenset({"language", "in", "to", "the", "மொழி", "மொழியில்", "भाषा", "में"})
DEFAULT_OWNER_LANG = "ta"


def _norm(text: str) -> str:
    """Lowercased NFC text with punctuation removed and spaces collapsed (letters and combining marks kept)."""
    text = unicodedata.normalize("NFC", str(text or "")).lower()
    kept = [ch if (ch.isalnum() or unicodedata.category(ch).startswith("M")) else " " for ch in text]
    return " ".join("".join(kept).split())


_BY_NAME: dict[str, str] = {_norm(alias): code for code, names in _ALIASES.items() for alias in names}


def resolve_language(asked: str | None) -> str | None:
    """The base language code for what the owner called the customer's language: a code ("hi", "hi-IN"), an
    English name ("Hindi"), the language's own name ("हिंदी") or the Tamil / Hindi word for it ("ஹிந்தி").
    ``None`` when AIRA does not translate it."""
    raw = unicodedata.normalize("NFC", str(asked or "")).strip().lower()
    if not raw:
        return None
    base = raw.replace("_", "-").split("-")[0]
    if base in LANGUAGES:
        return base
    name = _norm(raw)
    if name in _BY_NAME:
        return _BY_NAME[name]
    words = [w for w in name.split() if w not in _NAME_NOISE]
    hits = {_BY_NAME[w] for w in words if w in _BY_NAME}
    return hits.pop() if len(hits) == 1 else None


def language_name(code: str) -> str:
    return LANGUAGES.get(code, code)


def owner_language(session: Any) -> str:
    """The owner's language: the session's current language when the translator has it, else Tamil."""
    base = str(getattr(session, "lang", "") or "").strip().lower().split("-")[0]
    return base if base in LANGUAGES else DEFAULT_OWNER_LANG


# ---------- stop phrases ----------
# Said anywhere in an utterance, these end translator mode.
STOP_PHRASES: tuple[str, ...] = (
    "stop translation", "stop translating", "stop the translation", "stop translator", "stop the translator",
    "end translation", "translation off", "translator off",
    "மொழிபெயர்ப்பை நிறுத்து", "மொழிபெயர்ப்பு நிறுத்து", "மொழிபெயர்ப்பு போதும்", "மொழிபெயர்ப்பு வேண்டாம்",
    "अनुवाद बंद", "अनुवाद रोको", "अनुवाद रोक दो", "ट्रांसलेशन बंद", "ट्रांसलेशन रोको",
)
# These end it only when they are the whole utterance (after an optional "AIRA"): in a sentence they are
# ordinary shop talk ("பால் ஊத்துறத நிறுத்து", "पंखा बंद करो").
STOP_WORDS: frozenset[str] = frozenset({
    "stop", "stop it", "நிறுத்து", "நிறுத்துங்க", "நிறுத்துங்கள்", "बंद करो", "बंद कर दो", "बंद कीजिए",
    # "நிறுத்து" as the translation model writes it when it hears the word as English
    "niruthu", "niruththu", "nirutthu", "nirutha",
})
_WAKE_WORDS = ("aira", "ஐரா", "आइरा", "ऐरा")


def _squash(text: str) -> str:
    """``_norm`` text for comparing stop phrases: no spaces, and Tamil "ப்ப" read as "ப". The translation
    model respells what it hears ("மொழி பெயர்ப்பை", "மொழிப்பெயர்ப்பை" for "மொழிபெயர்ப்பை")."""
    return _norm(text).replace(" ", "").replace("ப்ப", "ப")


_STOP_PHRASES_SQ = tuple(_squash(p) for p in STOP_PHRASES)
_STOP_WORDS_SQ = frozenset(_squash(w) for w in STOP_WORDS)


def is_stop_phrase(text: str | None, whole: bool = True) -> bool:
    """True when ``text`` (an input transcription) asks to end translator mode. ``whole=False`` is for an
    utterance still being heard: only the unmistakable phrases count, never the single words."""
    said = _norm(text or "")
    if not said:
        return False
    if any(p in _squash(said) for p in _STOP_PHRASES_SQ):
        return True
    if not whole:
        return False
    for wake in _WAKE_WORDS:
        if said.startswith(wake + " "):
            said = said[len(wake) + 1:]
        elif said.endswith(" " + wake):
            said = said[:-len(wake) - 1]
    return _squash(said) in _STOP_WORDS_SQ


# ---------- the translation connection ----------
class TranslateUnavailable(Exception):
    """Translator mode cannot run: the SDK has no translation config, or a translation session did not open."""


def translate_config(types: Any, target: str) -> Any:
    """``LiveConnectConfig`` of one translation session: audio out, one target language, no echo of speech that
    is already in it, both transcriptions. No tools, no video, no voice (the default replicates the speaker's)."""
    fields = getattr(getattr(types, "LiveConnectConfig", None), "model_fields", None) or {}
    if not hasattr(types, "TranslationConfig") or "translation_config" not in fields:
        raise TranslateUnavailable(
            "the installed google-genai has no LiveConnectConfig.translation_config / types.TranslationConfig; "
            "translator mode needs a google-genai release with Live translation")
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        translation_config=types.TranslationConfig(target_language_code=target, echo_target_language=False),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )


def events_of(msg: Any) -> list[LiveEvent]:
    """One google-genai ``LiveServerMessage`` of a translation session -> LiveEvents. Transcripts arrive as
    fragments; ``final`` marks the end of one (its text may be empty)."""
    out: list[LiveEvent] = []
    sc = getattr(msg, "server_content", None)
    if sc is not None:
        if getattr(sc, "interrupted", False):
            out.append(LiveEvent("interrupted"))
        for kind, tr in (("input_transcript", getattr(sc, "input_transcription", None)),
                         ("output_transcript", getattr(sc, "output_transcription", None))):
            text, done = (getattr(tr, "text", None) or ""), bool(getattr(tr, "finished", False))
            if tr is not None and (text or done):
                out.append(LiveEvent(kind, text=text, final=done))
        for part in (getattr(getattr(sc, "model_turn", None), "parts", None) or []):
            blob = getattr(part, "inline_data", None)
            if blob is not None and getattr(blob, "data", None):
                out.append(LiveEvent("audio", audio=blob.data))
        if getattr(sc, "turn_complete", False):
            out.append(LiveEvent("turn_complete"))
    if getattr(msg, "go_away", None):
        out.append(LiveEvent("go_away"))
    return out


class TranslateBackend(Protocol):
    async def start(self, target: str) -> None: ...
    async def send_audio(self, pcm16: bytes) -> None: ...
    def events(self) -> AsyncIterator[LiveEvent]: ...
    async def close(self) -> None: ...


class GenaiTranslateBackend:
    """Production: one google-genai Live connection on ``model_for("translate")`` with the shared Gemini client."""

    def __init__(self) -> None:
        self._live: Any = None
        self._stack: contextlib.AsyncExitStack | None = None

    async def start(self, target: str) -> None:
        from google.genai import types

        from aira_live.models import model_for
        from aira_live.vision import gemini

        cfg = translate_config(types, target)
        stack = contextlib.AsyncExitStack()
        self._live = await stack.enter_async_context(
            gemini.client().aio.live.connect(model=model_for("translate"), config=cfg))
        self._stack = stack

    async def send_audio(self, pcm16: bytes) -> None:
        from google.genai import types

        await self._live.send_realtime_input(audio=types.Blob(data=pcm16, mime_type="audio/pcm;rate=16000"))

    async def events(self):
        while True:
            got = False
            async for msg in self._live.receive():  # one turn per pass: loop for the next
                got = True
                for ev in events_of(msg):
                    yield ev
            if not got:  # the connection ended without a message
                return

    async def close(self) -> None:
        stack, self._stack, self._live = self._stack, None, None
        if stack is not None:
            with contextlib.suppress(Exception):
                await stack.aclose()


# What opens a translation connection (tests swap in a fake).
backend_factory: Callable[[], TranslateBackend] = GenaiTranslateBackend
_monotonic = time.monotonic  # tests swap in a clock

OPEN_TIMEOUT_S = 8.0
MAX_RECONNECTS = 2          # per leg, per drop; then the mode ends and the owner is told
RECONNECT_BACKOFF_S = 0.5
IDLE_STOP_S = 120.0         # nobody spoke for this long: the mode ends by itself (two sessions are billed)
MAX_SESSION_S = 600.0       # one translator mode lasts at most this long; the owner can ask again
WATCH_TICK_S = 0.5
PARTIAL_FINAL_S = 1.5       # a transcript (in or out) with no "finished" mark counts as said after this much quiet
SILENCE_PEAK = 200          # a translation chunk whose loudest int16 sample is below this is silence
ECHO_TAIL_S = 0.35          # the microphone stays closed this long after a translation stops playing
START_HOLD_MAX_S = 8.0      # ... and, at most this long after the start, while AIRA says the mode is on
OUT_BYTES_PER_S = 24000 * 2  # 24 kHz PCM16 mono
# Gemini Live translation price per session-minute (USD, the Dec 2026 price list); two sessions run at once.
PRICE_PER_MIN_USD = 0.0368

StopReason = Literal["voice", "stop", "tool", "idle", "limit", "error", "ended"]


def pcm_peak(pcm16: bytes) -> int:
    """The loudest sample (absolute value) of a little-endian PCM16 chunk; 0 for an empty one."""
    samples = array("h")
    samples.frombytes(pcm16[:len(pcm16) & ~1])
    if not samples:
        return 0
    if sys.byteorder == "big":
        samples.byteswap()
    return max(max(samples), -min(samples))


class _Leg:
    def __init__(self, channel: Channel, target: str):
        self.channel: Channel = channel
        self.target = target
        self.backend: TranslateBackend | None = None
        self.task: asyncio.Task | None = None
        self.heard = ""                 # input transcript fragments of the utterance being heard
        self.heard_at = 0.0
        self.said = ""                  # output transcript fragments of the translation being spoken
        self.said_at = 0.0
        self.audio_chunks = 0           # translation audio sent to the phone
        self.silent_chunks = 0          # ... and silence the model sent, dropped


class TranslatorSession:
    """One translator mode of one phone session: the two legs, their pumps and the watchdog."""

    def __init__(self, session: Session, owner_lang: str, customer_lang: str, *,
                 factory: Callable[[], TranslateBackend] | None = None,
                 on_stop: Callable[[StopReason], Awaitable[None]] | None = None,
                 echo_gate: bool = False, busy: Callable[[], bool] | None = None):
        self.session = session
        self.owner_lang, self.customer_lang = owner_lang, customer_lang
        self._factory = factory or (lambda: backend_factory())
        self._on_stop = on_stop
        self._echo_gate = echo_gate
        self._busy = busy or (lambda: False)   # AIRA herself is speaking (her words are not for the customer)
        self.legs: dict[Channel, _Leg] = {"owner": _Leg("owner", owner_lang),
                                          "customer": _Leg("customer", customer_lang)}
        self.closed = False
        self.started_at = _monotonic()
        self.last_activity = self.started_at
        self._play_until = float("-inf")   # when the translation audio sent so far ends on the phone (estimate)
        self._stop_asked = False
        self._watch: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self.chunks_in = 0       # microphone chunks given to the translators
        self.chunks_gated = 0    # ... and dropped by the echo gate

    # ---------- lifecycle ----------
    async def start(self) -> None:
        """Open both legs (in parallel) and start pumping. Raises ``TranslateUnavailable`` when either fails;
        nothing stays open then."""
        try:
            await asyncio.wait_for(asyncio.gather(*(self._open(leg) for leg in self.legs.values())),
                                   OPEN_TIMEOUT_S)
        except BaseException as exc:  # a Stop cancelling the tool call included: never leave a session open
            await self.close()
            if isinstance(exc, TranslateUnavailable) or not isinstance(exc, Exception):
                raise
            raise TranslateUnavailable(f"translation session did not open: {type(exc).__name__}: {exc}") from exc
        self.started_at = self.last_activity = _monotonic()
        sid = self.session.session_id
        for leg in self.legs.values():
            leg.task = asyncio.create_task(self._pump(leg), name=f"translate-{leg.channel}-{sid}")
        self._watch = asyncio.create_task(self._watchdog(), name=f"translate-watch-{sid}")

    async def _open(self, leg: _Leg) -> None:
        backend = self._factory()
        leg.backend = backend
        await backend.start(leg.target)

    async def close(self) -> None:
        """Close both legs and stop the pumps. Idempotent; safe to call from a pump."""
        self.closed = True
        me = asyncio.current_task()
        tasks = [t for t in (self._watch, *(leg.task for leg in self.legs.values())) if t is not None]
        self._watch = None
        for leg in self.legs.values():
            leg.task = None
        for task in tasks:
            if task is not me:
                task.cancel()
        for task in tasks:
            if task is not me:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        for leg in self.legs.values():
            backend, leg.backend = leg.backend, None
            if backend is not None:
                with contextlib.suppress(Exception):
                    await backend.close()

    @property
    def seconds(self) -> float:
        return max(0.0, _monotonic() - self.started_at)

    # ---------- phone -> translators ----------
    async def send_audio(self, pcm16: bytes) -> None:
        """One microphone chunk (16 kHz PCM16) to both legs. With the echo gate on (AIRA_TRANSLATE_ECHO_GATE=1,
        off by default) it is dropped while a translation (or AIRA) is playing on the phone, so a loud speaker
        is never translated back; the price is that words said over a playing translation are lost."""
        if self.closed or not pcm16:
            return
        now = _monotonic()
        # AIRA's own "translator is on" line is held back too, but only at the start: a conversation session
        # that never reports its turn's end must not leave the translators deaf.
        aira_speaking = now - self.started_at < START_HOLD_MAX_S and self._busy()
        if self._echo_gate and (aira_speaking or now < self._play_until + ECHO_TAIL_S):
            self.chunks_gated += 1
            return
        self.chunks_in += 1
        await asyncio.gather(*(self._send_leg(leg, pcm16) for leg in self.legs.values()))

    async def _send_leg(self, leg: _Leg, pcm16: bytes) -> None:
        backend = leg.backend
        if backend is None:
            return
        try:
            await backend.send_audio(pcm16)
        except Exception as exc:  # the leg's pump notices a dead connection and reopens it
            log.debug("translate %s: audio send failed: %s", leg.channel, exc)

    # ---------- translators -> phone ----------
    async def _pump(self, leg: _Leg) -> None:
        failures = 0
        while not self.closed:
            stream = leg.backend.events()
            try:
                async for ev in stream:
                    failures = 0
                    try:
                        await self._handle(leg, ev)
                    except Exception:
                        log.exception("translate %s: event %r failed", leg.channel, ev.kind)
                    if ev.kind == "go_away":
                        break
                reason = "stream ended"
            except Exception as exc:  # CancelledError is a BaseException: close() stops the pump
                reason = f"{type(exc).__name__}: {exc}"
            finally:
                with contextlib.suppress(Exception):
                    await stream.aclose()
            if self.closed:
                return
            diag("translate", severity="WARNING", event="leg_lost", session=self.session.session_id,
                 channel=leg.channel, message=trunc(reason, 200))
            leg.heard = leg.said = ""
            while True:
                failures += 1
                if failures > MAX_RECONNECTS:
                    self.request_stop("error")
                    return
                await asyncio.sleep(RECONNECT_BACKOFF_S * failures)
                if self.closed:
                    return
                old, leg.backend = leg.backend, None
                if old is not None:
                    with contextlib.suppress(Exception):
                        await old.close()
                try:
                    await asyncio.wait_for(self._open(leg), OPEN_TIMEOUT_S)
                    break
                except Exception as exc:
                    log.warning("translate %s: reopen %d failed: %s", leg.channel, failures, exc)

    async def _handle(self, leg: _Leg, ev: LiveEvent) -> None:
        s = self.session
        if ev.kind == "audio":
            if not ev.audio:
                return
            # The leg that is not translating streams digital silence all the time: it is not speech (the idle
            # stop must still fire), plays nothing (the echo gate must stay open) and is not sent to the phone.
            if pcm_peak(ev.audio) < SILENCE_PEAK:
                leg.silent_chunks += 1
                return
            now = _monotonic()
            self.last_activity = now
            self._play_until = max(self._play_until, now) + len(ev.audio) / OUT_BYTES_PER_S
            leg.audio_chunks += 1
            await s.send(AudioOutMsg(pcm24=base64.b64encode(ev.audio).decode(), channel=leg.channel))
        elif ev.kind == "output_transcript":
            leg.said += ev.text
            if ev.text:
                leg.said_at = _monotonic()
            if ev.final:
                await self._said(leg)
            elif ev.text:
                await s.send(TranscriptMsg(role="aira", text=ev.text, final=False, lang=leg.target,
                                           channel=leg.channel))
        elif ev.kind == "input_transcript":
            now = _monotonic()
            self.last_activity = leg.heard_at = now
            leg.heard += ev.text
            # Both legs hear the same microphone: only one shows the words on the phone.
            if leg.channel == "owner" and ev.text and not ev.final:
                await s.send(TranscriptMsg(role="user", text=ev.text, final=False))
            if ev.final:
                await self._heard(leg)
            elif is_stop_phrase(leg.heard, whole=False):
                self.request_stop("voice")
        elif ev.kind == "turn_complete":
            await self._heard(leg)
            await self._said(leg)

    async def _heard(self, leg: _Leg) -> None:
        """The utterance this leg was hearing is complete: caption it (one leg only) and check for a stop."""
        text, leg.heard = leg.heard.strip(), ""
        if not text:
            return
        if leg.channel == "owner":
            diag("transcript", session=self.session.session_id, role="user", text=trunc(text), final=True,
                 translate=True)
            await self.session.send(TranscriptMsg(role="user", text=text, final=True))
        if is_stop_phrase(text):
            self.request_stop("voice")

    async def _said(self, leg: _Leg) -> None:
        text, leg.said = leg.said.strip(), ""
        if not text:
            return
        diag("transcript", session=self.session.session_id, role="translate", channel=leg.channel,
             lang=leg.target, text=trunc(text), final=True)
        await self.session.send(TranscriptMsg(role="aira", text=text, final=True, lang=leg.target,
                                              channel=leg.channel))

    # ---------- ending ----------
    def request_stop(self, reason: StopReason) -> None:
        """Ask for the mode to end (from a pump or the watchdog): runs ``on_stop`` once, as its own task, so
        the caller is never cancelled half way through its own shutdown."""
        if self._stop_asked or self.closed:
            return
        self._stop_asked = True
        if self._on_stop is not None:
            self._stop_task = asyncio.create_task(self._run_stop(reason))

    async def _run_stop(self, reason: StopReason) -> None:
        try:
            await self._on_stop(reason)
        except Exception:
            log.exception("translate: stop (%s) failed", reason)

    async def _watchdog(self) -> None:
        while not self.closed:
            await asyncio.sleep(WATCH_TICK_S)
            now = _monotonic()
            for leg in self.legs.values():  # a transcript that never got its "finished" mark
                if leg.heard and now - leg.heard_at > PARTIAL_FINAL_S:
                    try:
                        await self._heard(leg)
                    except Exception:
                        log.exception("translate %s: late transcript failed", leg.channel)
                # The real API sends neither "finished" on the output transcription nor turn_complete.
                if leg.said and now - leg.said_at > PARTIAL_FINAL_S:
                    try:
                        await self._said(leg)
                    except Exception:
                        log.exception("translate %s: late caption failed", leg.channel)
            if now - self.started_at > MAX_SESSION_S:
                self.request_stop("limit")
            elif now - self.last_activity > IDLE_STOP_S:
                self.request_stop("idle")


# ---------- one translator mode per phone session ----------
_ACTIVE: dict[str, TranslatorSession] = {}

# What AIRA is told to say when the mode ends without the owner asking her (facts; she says them in his language).
STOP_NOTICE: dict[str, str] = {
    "voice": "Translator mode is off. He is talking to you again.",
    "stop": "Translator mode is off. He is talking to you again.",
    "idle": "Translator mode turned itself off: nobody spoke for 2 minutes.",
    "limit": "Translator mode turned itself off after 10 minutes. He can ask for it again.",
    "error": "Translator mode stopped: the translation connection was lost. He can ask for it again.",
}


def active(session_id: str) -> TranslatorSession | None:
    return _ACTIVE.get(session_id)


def _bridge_of(session: Session):
    from aira_live import sessions

    return next((b for s, b in sessions.by_shop(session.shop_id) if s.session_id == session.session_id), None)


async def start(session: Session, customer_lang: str) -> TranslatorSession:
    """Turn translator mode on for ``session`` (replacing one already running): open the two translation
    sessions, then route the microphone to them and tell the phone and the monitor. Raises
    ``TranslateUnavailable`` when the sessions cannot open or the session has no Live bridge; nothing changes then."""
    bridge = _bridge_of(session)
    if bridge is None or not hasattr(bridge, "route_audio"):
        raise TranslateUnavailable("no live conversation to take the microphone from")
    if session.session_id in _ACTIVE:
        await stop(session, "tool")
    owner = owner_language(session)
    tr = TranslatorSession(session, owner, customer_lang,
                           on_stop=lambda reason: stop(session, reason, announce=True),
                           echo_gate=config.load().translate_echo_gate,
                           busy=lambda: bool(getattr(bridge, "answering", False)))
    await tr.start()
    _ACTIVE[session.session_id] = tr
    session.translating = True
    bridge.route_audio(tr.send_audio)
    diag("translate", event="start", session=session.session_id, owner=owner, customer=customer_lang)
    monitor.event(session, "translate", on=True, owner=owner, customer=customer_lang)
    await _tell_phone(session, TranslateMsg(on=True, owner=owner, customer=customer_lang))
    return tr


async def stop(session: Session, reason: StopReason = "tool", announce: bool = False) -> dict | None:
    """Turn translator mode off: the microphone goes back to AIRA, both translation sessions close, the phone
    and the monitor are told. With ``announce`` AIRA says so (``STOP_NOTICE``). Returns the facts of the mode
    that ended, or ``None`` when none was on. Idempotent."""
    tr = _ACTIVE.pop(session.session_id, None)
    if tr is None:
        return None
    session.translating = False
    bridge = _bridge_of(session)
    if bridge is not None and hasattr(bridge, "route_audio"):
        bridge.route_audio(None)
    seconds = tr.seconds
    await tr.close()
    facts = {"reason": reason, "seconds": round(seconds), "owner_language": language_name(tr.owner_lang),
             "customer_language": language_name(tr.customer_lang)}
    diag("translate", event="stop", session=session.session_id, reason=reason, seconds=round(seconds, 1),
         chunks_in=tr.chunks_in, chunks_gated=tr.chunks_gated,
         audio_out={ch: leg.audio_chunks for ch, leg in tr.legs.items()},
         silent_out={ch: leg.silent_chunks for ch, leg in tr.legs.items()},
         est_usd=round(2 * seconds / 60 * PRICE_PER_MIN_USD, 4))
    if reason == "ended":  # the phone is gone: nobody to tell
        return facts
    monitor.event(session, "translate", on=False, reason=reason, seconds=round(seconds))
    await _tell_phone(session, TranslateMsg(on=False, owner=tr.owner_lang, customer=tr.customer_lang))
    notice = STOP_NOTICE.get(reason)
    if announce and notice and bridge is not None:
        try:
            # A second translator mode ending within the dedupe window is said again.
            getattr(bridge, "_notices", {}).pop(notice_key(notice), None)
            await bridge.speak_notice(notice)
        except Exception:
            log.exception("translate: stop notice failed")
    return facts


async def _tell_phone(session: Session, msg: TranslateMsg) -> None:
    try:
        await session.send(msg)
    except Exception as exc:
        log.debug("translate: send to phone failed: %s", exc)


async def stop_session(session: Session) -> None:
    """main.py hook, the long-press stop: translator mode ends and AIRA says the microphone is hers again."""
    await stop(session, "stop", announce=True)


async def end_session(session: Session) -> None:
    """main.py hook, the phone left: close the translation sessions, tell nobody."""
    await stop(session, "ended")
