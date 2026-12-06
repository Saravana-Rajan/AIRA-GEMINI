# Economy voice

A cheaper voice path for routine turns (sales, stock, prices, orders). Instead of keeping a Gemini Live session
busy, the server does:

    mic audio -> end of speech -> speech-to-text -> the same AIRA agent and tools on a text model -> text-to-speech

Code: `backend/aira_live/economy.py`, the tool `backend/aira_live/tools/economy.py`, tests
`backend/tests/core/test_economy.py`.

## Flag

`AIRA_ECONOMY=1` on the aira-live service. Default: off. With the flag off there is no `economy_mode` tool, the
app's `hello.economy` is ignored and every session runs on Gemini Live as before.

Other settings:

| Env | Default | Meaning |
|---|---|---|
| `AIRA_ECONOMY_VAD_RMS` | `500` | Loudness (int16 RMS) above which mic audio counts as speech. Raise it in a noisy shop. |
| `AIRA_TTS_VOICE` | `Kore` | The TTS voice. |
| `AIRA_MODEL_TRANSCRIBE`, `AIRA_MODEL_TTS`, `AIRA_MODEL_ECONOMY_TEXT` | see below | Model overrides, like every other role in `aira_live/models.py`. |

## How it is switched

- By voice: the owner says "economy mode" (or "normal voice" to leave). The model calls `economy_mode(on)`. His
  request is the consent; there is no confirmation step.
- By the app: `hello.economy: true` starts the session in economy voice. Gemini Live is then never opened. The
  field is in the shared contract; the app does not send it yet (no setting in the UI).
- Automatic handback to Live for anything that needs the camera:
  - a clear camera intent in the transcript ("what is in front of me", "read this", "count these", "walk with
    me", and the Hindi and Tamil forms: `economy.needs_camera`), caught before the text model runs;
  - the text model calling a camera tool. In economy mode these tools are stubs that hand back: `camera_ask`,
    `product_identify`, `product_find`, `describe_mode`, `delivery_count`, `invoice_check`, `walk_to`,
    `light_switch_find`, plus `camera_handback` for anything else that needs seeing.
  Live reconnects (resuming its earlier conversation when the handle is still valid), says in a few words that
  live voice is back on for the camera, and answers the question the owner just asked. The session then stays
  on Live until the owner asks for economy voice again.
- Economy voice cannot start during a walk.

While economy voice is on, the Live session is closed, so Live audio and video are not billed. The phone still
sends its 1 fps live frames; the server caches the newest one and forwards none.

## What stays the same

- The agent: the same system prompt (`prompt.build_system_prompt`, same flags) plus a short economy rule block,
  and the same tool functions (`tools.active_tools`), wrapped by `tool_runtime` as for Live.
- Confirmation before commit: tools still propose and `confirm_action` still commits only after the owner's yes.
  A yes tapped on the phone reaches the text agent the same way it reaches Live.
- The number safety check (`aira_live/safety.py`). In economy voice it runs before the reply is spoken, so a
  number no tool returned is never said. The reply gets one correction round; if that fails too the owner hears
  a fixed "I am not sure of that number" line.
- Notices (vendor replies, payment lines) are told through the text agent and TTS.
- Captions: the same `transcript` messages. Audio: the same `audio` messages (24 kHz PCM16).

## Languages

| Language | Speech-to-text | Text-to-speech |
|---|---|---|
| English (en-IN) | `gemini-3.5-transcribe` | `gemini-3.8-flash-lite-tts` |
| Hindi (hi-IN) | `gemini-3.5-transcribe` | `gemini-3.8-flash-lite-tts` |
| Tamil (ta-IN) | Flash fallback | `gemini-3.8-flash-lite-tts` |
| any other | Flash fallback | not checked |

`gemini-3.5-transcribe` does not support Tamil. Tamil utterances (and any language not on the short list in
`economy.TRANSCRIBE_LANGS`) are transcribed by the Flash read model (`model_for("read")`, `generateContent` with
the audio and a "transcribe verbatim, do not translate" instruction, plus the shop's vocabulary as hints).

The route is chosen per shop, not per utterance: Transcribe is used only when every language the shop speaks
(shop doc `languages`, plus the session language) is supported. A shop that speaks Tamil and English therefore
uses the Flash fallback for both. If a Transcribe call fails, that utterance is retried on Flash.

TTS detects the language from the text. The server asks for 24 kHz only: the API rejects `sample_rate` 16000.

## Cost per minute

List prices from the model docs (December 2026). Live prices change by model; take the current figure from the
pricing page and from `shared/scripts/cost_per_sale.py`.

| Part | Price | Billed on |
|---|---|---|
| `gemini-3.5-transcribe` (batch) | about $0.005 per minute of audio | the owner's speech only |
| `gemini-3.5-transcribe-live` (streaming, not used) | about $0.009 per minute | |
| `gemini-3.8-flash-lite-tts` | about $0.0015 per 10 s of audio, so about $0.009 per minute | AIRA's speech only |
| `gemini-3.8-flash` text turns | per token | the system prompt each turn, the reply |
| Flash fallback transcription (Tamil) | per token (audio input) | the owner's speech only |

A minute in which the owner speaks for 20 s and AIRA answers for 20 s costs about $0.0017 for transcription plus
$0.003 for speech, about $0.005, plus the text model's tokens. A silent minute costs nothing: no audio leaves
the server until the owner has spoken. A Gemini Live session is billed for audio in and out for as long as it
is connected and streaming, and for the 1 fps video on top.

The text model's cost is not small: the full system prompt (catalog included) is sent on every turn. Measure it
on real traffic before quoting a saving.

## Limits

- Higher latency. A turn waits for the end of speech (700 ms of silence), then transcription, then the text
  model and its tools, then the first TTS audio. Measured on the real API (2026-12-06): about 10-13 s from the
  end of speech to the first audio (each stage has a floor of about 3 s); Gemini 4 Live answers in about 1 s.
  Use economy voice for quiet routine moments and weak networks, not for a live customer conversation.
- No barge-in. The mic is ignored while a turn is being answered and while AIRA's speech is playing. A talk tap
  or a long-press Stop cuts the answer.
- No camera. Camera questions hand back to Live (above); the first answer after a handback waits for Live to
  reconnect.
- End of speech is a fixed loudness threshold, with a 20 s cap. In a loud shop it may cut late or not start.
- Speech not meant for AIRA is transcribed and answered: there is no proactive-audio judgement as in Live.
- The Live conversation and the economy conversation do not share history. After a switch the new voice knows
  the shop and its data, but not what was said a minute ago (Live resumes its own earlier conversation).
- The reply-language lock of the Live bridge is not applied.
- The safety check adds a model call when the reply has Tamil or Hindi number words.

## Checked against the real API (2026-12-06)

1. `gemini-3.5-transcribe`: Hindi and English transcribed exactly; silence and noise give an empty string.
2. Flash fallback on Tamil: Tamil script, nothing added, not translated. Digital silence made it invent words, so
   an utterance quieter than `SILENCE_RMS` is no longer sent to speech-to-text.
3. TTS streaming (`gemini-3.8-flash-lite-tts`): 24 kHz audio frames in Tamil, Hindi and English, no errors.
4. A full turn through `EconomySession`: the text agent called `price_query` and answered with the catalog price.

Still to check on a phone: a handback to Live resuming with the saved handle, and the loudness threshold in a
real shop.
