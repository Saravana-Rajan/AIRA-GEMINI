# Translator mode: serving a customer who speaks another language

What AIRA does when the owner (say, a Tamil speaker) has a customer who speaks Hindi, which flag switches it
on, what it costs, and what is and is not verified on the real API.
Flag: `AIRA_TRANSLATE=1` (backend). Off by default; off means the two tools are not offered to Gemini Live, the
prompt does not mention translation and no translation session is ever opened. The app needs no build flag: it
only reacts to messages the server sends in this mode.
Code: `backend/aira_live/translate.py`, `backend/aira_live/tools/translate.py`,
`backend/aira_live/live_bridge.py` (`route_audio`), `frontend/app/src/ui/translator.ts`.

## 1. Behaviour

```
phone                         Cloud Run (aira_live)                              Gemini
-----                         ---------------------                              ------
"இவருக்கு ஹிந்தி தான் தெரியும்"  ->  LiveBridge -> conversation session              gemini-3.8-live
                                 '- tool translate_start("Hindi")
                                      '- translate.start: opens two sessions      gemini-4-live-translate x 2
                                           to_owner    target = ta (the owner's language)
                                           to_customer target = hi (the customer's language)
                                      '- LiveBridge.route_audio(translator)
  <- translate {on, owner:"ta", customer:"hi"}        (chip "Translator: Tamil ⇄ Hindi")
  <- AIRA: "Translator mode is on: Tamil and Hindi"   (the conversation session's own voice)

mic 16 kHz PCM  ------------>  both translation sessions (never the conversation session)
  <- audio {pcm24, channel:"customer"}   the owner's Tamil, in Hindi
  <- audio {pcm24, channel:"owner"}      the customer's Hindi, in Tamil
  <- transcript {role:"user"}            what was heard (once, though both sessions hear it)
  <- transcript {role:"aira", channel}   the caption of each translation

"மொழிபெயர்ப்பை நிறுத்து" / long-press  ->  translate.stop: both sessions closed, microphone back to AIRA
  <- translate {on:false}
  <- AIRA: "Translator mode is off"
```

- **One target language per session**, so two sessions run side by side. Each is opened with
  `echo_target_language=False`: speech that is already in a session's target language produces no audio, so
  whoever speaks, exactly one of the two answers.
- **The conversation session stays connected** but hears no microphone audio while the mode is on. It can
  still be told a notice (a vendor reply, an alert) and say it. The camera's "speak up on a scene change"
  nudge is held back so AIRA does not talk over a translation.
- **Starting it.** The owner asks in his own words; Gemini Live calls `translate_start(customer_language)`.
  The language may be a name in any script ("Hindi", "हिंदी", "ஹிந்தி") or a code ("hi", "hi-IN"). An unknown
  language, the owner's own language, or a session that cannot open each return a fact and change nothing.
  The owner's side is the session's current language (Tamil when it is not one the translator has).
- **Stopping it.** Any of:
  - a stop phrase heard in the input transcription: "stop translation", "மொழிபெயர்ப்பை நிறுத்து",
    "अनुवाद बंद करो" anywhere in an utterance, or "நிறுத்து" / "बंद करो" / "stop" as the whole utterance
    (optionally with "AIRA"). Inside a sentence those short words are ordinary shop talk ("पंखा बंद करो")
    and do not stop it;
  - the long-press stop on the phone;
  - `translate_stop` (the owner typed the request, or asked AIRA after the mode ended some other way);
  - nobody spoke for 2 minutes, or the mode has run for 10 minutes (the owner can ask again);
  - a translation connection dropped and could not be reopened (2 tries per drop).
  In every case but `translate_stop` AIRA says in one line that the mode is off and why.
- **Nothing here writes stock or money.** The tools return facts; neither proposes or confirms anything.

## 2. Phone protocol

| Message | Change |
|---|---|
| `audio` | optional `channel`: `"owner"` or `"customer"`, the translation's listener. Absent: AIRA's own voice. |
| `transcript` | optional `channel` on a role `aira` line: the caption of a translation. |
| `translate` (new) | `{on, owner, customer}`: the mode went on or off; language codes. Never spoken. |

The app plays both channels through its one output. The status chip shows `Translator: Tamil ⇄ Hindi` in the
owner's label language; the screen reader is told a sentence through the live region ("Translator mode on:
Tamil and Hindi. Say stop translation, or long-press, to end it."), never the arrow. A translated caption is
labelled "For you" or "For the customer" instead of "AIRA".

The dashboard's Live page gets both sides without any change: a translation for the customer appears as the
owner's line in the customer's language, a translation for the owner as the customer's line in the owner's
language, plus a `translate` event when the mode starts and ends. With `AIRA_MONITOR_AUDIO=1` a listening
monitor hears the translations as well.

## 3. Languages

The translation model works with base BCP-47 codes and names more than 70 languages. AIRA accepts, by name
or code: Tamil (ta), Hindi (hi), English (en), Telugu (te), Kannada (kn), Malayalam (ml), which the API
documentation names, and also Bengali (bn), Marathi (mr), Gujarati (gu), Punjabi (pa), Urdu (ur), Arabic
(ar), French (fr), German (de), Spanish (es), Japanese (ja), Chinese (zh). The second group is taken from
the "70+ others" and has not been tried one by one: if the API refuses one, `translate_start` reports that
the mode could not start. Add a language in `translate.LANGUAGES` and `translate._ALIASES` (backend) and
`LANGUAGE_NAMES` in `frontend/app/src/ui/translator.ts` (the chip).

## 4. Cost

About $0.0368 per minute per session, and two sessions run at once: roughly **$0.074 a minute**, about $0.74
for the 10-minute cap. The conversation session keeps running (and is billed) as well. Every stop logs one
`aira="translate" event="stop"` line with the seconds and `est_usd`. The idle stop (2 minutes) and the cap
(10 minutes) are `IDLE_STOP_S` and `MAX_SESSION_S` in `translate.py`.

## 5. Limits

- **Audio only.** The translation model takes 16 kHz PCM16 and returns 24 kHz PCM16 with optional
  transcripts. No text, no video, no tools: AIRA cannot answer a question, look at the camera or sell
  anything while the mode is on. To do any of that the owner stops the mode first.
- **One output.** Both translations play through the same speaker or earphone. With an earphone the customer
  does not hear his side; for a customer the phone's speaker has to be used.
- **Echo.** The phone's echo cancellation (`echoCancellation: true` on the microphone) is what keeps a
  translation from being heard and translated back. `AIRA_TRANSLATE_ECHO_GATE=1` adds a server-side gate
  that drops microphone audio while a translation is estimated to be playing. It is off by default because
  the translation starts while the speaker is still talking (about 2.6 s after he starts, measured), so the
  gate cuts the rest of a long sentence; turn it on only for a loud speakerphone that feeds back.
- **The voice** is the model's default (it imitates the speaker's voice). No voice is configured.
- **Language detection** may struggle with a heavy accent, rapid switching, or a sentence that mixes both
  languages; both sessions may then stay silent or both may speak.
- **The stop phrase is translated too**: the customer may hear "stop" in his language just before the mode
  ends.
- **A phone that reconnects** comes back without translator mode (it ends with the phone's socket).
- **Session length.** A dropped or expired translation connection is reopened (the words spoken during the
  gap are lost); after two failed tries the mode ends and AIRA says so.

## 6. Verified, and not yet

Verified on the real API (google-genai 2.29, 2026-12-06): `client.aio.live.connect(model="gemini-4-live-translate",
config=LiveConnectConfig(response_modalities=["AUDIO"], translation_config=TranslationConfig(target_language_code="ta"),
input_audio_transcription=..., output_audio_transcription=...))`, 3200-byte 16 kHz chunks every 100 ms through
`send_realtime_input(audio=Blob(..., mime_type="audio/pcm;rate=16000"))`; Hindi in, correct Tamil audio and
both transcripts out, first audio about 2.6 s after speech starts.

Covered by tests with fake connections only (`backend/tests/core/test_translate.py`,
`frontend/app/test/translator.test.tsx`), still to be tried on the real API and a real phone:

1. `echo_target_language=False` on both sessions at once: the owner's Tamil must produce Hindi audio and no
   Tamil audio, and the other way round.
2. Whether `input_transcription` carries `finished`, and how soon: the stop phrase is acted on at
   `finished`, at `turn_complete`, or 1.5 s after the last fragment, whichever comes first.
3. The stop phrases as the model actually transcribes them (spelling, script, punctuation) in Tamil and Hindi.
4. The whole path through Gemini Live: "translate to Hindi" must call `translate_start`, and AIRA's one-line
   confirmation must not be translated to the customer (the phone's echo cancellation).
5. Echo on a real phone speaker at shop volume, with and without `AIRA_TRANSLATE_ECHO_GATE=1`.
6. The conversation session staying alive through 10 minutes without microphone audio.
7. The languages of the second group in section 3.
