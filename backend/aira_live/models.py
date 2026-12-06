"""The ONLY place model IDs are written.

Priority (build overrides §7): env ``AIRA_MODEL_<ROLE>`` > the Firestore ``config/runtime`` doc
(``remote_config.override_for_role``, validated against this role's own models) > ``DEFAULTS``.

Rolling the voice back: ``AIRA_MODEL_LIVE=gemini-3.8-live`` on the service, or ``live_model`` in the Firestore doc
(``ROLLBACKS``). The Live config follows the model in use (``live_wants_proactivity_field``,
``live_uses_gemini_3_protocol``)."""
import os
from typing import Literal

Role = Literal["live", "point", "count", "read", "verify", "embed", "describe", "transcribe", "tts",
               "economy_text", "translate"]

DEFAULTS: dict[str, str] = {
    # Gemini 4 Live (stable). Moving from gemini-3.8-live changes only this string on the wire: same price, 1 fps
    # JPEG video, function calling, session resumption and sliding-window compression are all kept.
    "live": "gemini-4-live",
    "point": "gemini-robotics-er-2-preview",
    "count": "gemini-robotics-er-2-preview",
    # Read A: Gemini 4 Hydrogen, the everyday Gemini 4 model (image + JSON schema + thinking_level low/medium/high;
    # checked on the real API 2026-12-06). Read B stays on Gemini 3.8 Flash: a different model generation than
    # read A, so the two reads are not correlated (build overrides §7).
    "read": "gemini-4-hydrogen",
    "verify": "gemini-3.8-flash",
    # Text embeddings for Firestore vector search (aira_live.embeddings). Verified against the Gemini API
    # embeddings docs on 2026-10-12 (ai.google.dev/gemini-api/docs/embeddings): the API offers
    # "gemini-embedding-2" (multimodal, no task_type: the task goes in the text) and the older text-only
    # "gemini-embedding-001"; both accept output_dimensionality 128-3072. AIRA asks for 768 (embeddings.DIM),
    # which is also the dimension of the vector indexes in shared/infra/firestore.indexes.json.
    "embed": "gemini-embedding-2",
    # The photo-description script for the shop map (shared/scripts/describe_shop_photos.py): one view text per photo.
    "describe": "gemini-3.8-flash",
    # Economy voice (aira_live.economy, AIRA_ECONOMY=1; shared/docs/ops/economy-voice.md): speech -> text -> the
    # same agent and tools on a text model -> speech, instead of a busy Gemini Live session.
    # Batch speech-to-text on the Interactions API. No Tamil: those utterances go to the "read" model instead.
    "transcribe": "gemini-3.5-transcribe",
    # The cheapest text-to-speech (Interactions API, 24 kHz PCM16, the format the phone already plays from Live).
    "tts": "gemini-3.8-flash-lite-tts",
    # The text model that runs the AIRA agent and its tools in economy mode (the same Flash as "verify").
    "economy_text": "gemini-3.8-flash",
    # Translator mode (aira_live.translate): speech-to-speech translation over the Live API, one target language
    # per session, audio in and audio out only (no text, no video, no tools).
    "translate": "gemini-4-live-translate",
}
FALLBACKS: dict[str, str] = {"point": "gemini-3.8-flash", "count": "gemini-3.8-flash"}
# The model a role ran on before its current default: still a valid override (env or ``config/runtime``), so ops
# can go back without a deploy. Not a ``fallback``: nothing switches to it by itself.
ROLLBACKS: dict[str, str] = {"live": "gemini-3.8-live"}
# Live model families (id prefixes): the session config depends on them (see the predicates below).
_LIVE_LEGACY = ("gemini-live-2.5", "gemini-2.5-flash-native-audio", "gemini-2.5-flash-live")
_LIVE_4 = "gemini-4-live"


def model_for(role: Role) -> str:
    from aira_live import remote_config  # lazy: remote_config imports this module to validate overrides

    return os.getenv(f"AIRA_MODEL_{role.upper()}") or remote_config.override_for_role(role) or DEFAULTS[role]


def fallback_for(role: Role) -> str | None:
    return FALLBACKS.get(role)


def live_wants_proactivity_field(model: str) -> bool:
    """Only the legacy (2.5) Live models need ``proactivity`` asked for. From 3.8 Live on it is built in (4 Live:
    always on, and ``proactive_audio=false`` is an error) and ``enable_affective_dialog`` is gone, so neither
    legacy field is sent to them, nor to a Live model this list does not know."""
    return model.startswith(_LIVE_LEGACY)


def live_uses_gemini_3_protocol(model: str) -> bool:
    """Gemini 4 Live speaks the same Live protocol as 3.x Live ("change only the model string"). google-adk
    (checked: 2.11 and 2.16) only knows ids starting ``gemini-3.``, see ``live_bridge.teach_adk_gemini_4_live``."""
    return model.startswith(_LIVE_4)
