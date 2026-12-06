<p align="center"><img src="shared/assets/logo/aira-logo-512.png" alt="AIRA logo" width="200"></p>

<h1 align="center">AIRA</h1>
<p align="center"><b>AIRA turns a blind person into a business owner: running a shop, serving customers, ordering stock and earning revenue, all by voice from one phone.</b><br>
Build with Gemini · PS 04: Open Innovation, Real-World Voice AI with Google Gemini · Team Techjays<br>
🥇 1st place, Google Cloud Build with AI: Code for Communities · 🥈 2nd place, India AI Impact Summit Buildathon by HCL GUVI (both national level, India)</p>

| | |
|---|---|
| **Demo video** | https://youtu.be/HnEDhV_T32k |
| **Live app** (PWA, no install) | https://aira-shop.web.app |
| **Owner dashboard** | https://aira-shop.web.app/dashboard/ |
| **Downloads** (Android app) | https://aira-shop.web.app/download/ |
| **Demo shop** | AIRA Cricket Store, a cricket gear shop |

**AIRA is not an assistant. It makes a blind person an entrepreneur.** Most technology for blind people helps them get through the day. AIRA is built to let them earn. The person is the owner: they take the customer's order, quote the price, collect the cash, give change, reorder from suppliers and check deliveries. AIRA is their eyes and their back office. The result is revenue, not charity: a blind person who runs a business and depends on no one.

It runs in the phone's browser, sees through the camera, talks in whatever language the owner speaks (Tamil, English, Hindi or any other, switching when they switch), and runs the shop by voice. The owner keeps their dignity and their independence; the business keeps a correct stock book and a correct cash box.

## New for Build with Gemini (Dec 2026)

Everything below was added for PS 04 (Open Innovation: Real-World Voice AI with Google Gemini). Numbers marked **measured** come from our own app talking to the real Gemini API; anything we have not measured says **to be measured**.

| What is new | Model | Switch | Measured on our app |
|---|---|---|---|
| The voice | `gemini-4-live` | default; roll back with `AIRA_MODEL_LIVE=gemini-3.8-live` | connect 0.21 s · first audio 0.53 s (English), 1.6 s (Tamil) |
| Translator mode | `gemini-4-live-translate` | `AIRA_TRANSLATE=1` | Hindi → Tamil translated correctly; speech started 2.6 s after the customer began speaking |
| Economy voice | `gemini-3.5-transcribe` or Gemini Flash → text model → `gemini-3.8-flash-lite-tts` | `AIRA_ECONOMY=1` | to be measured |
| Double reads | `gemini-4-hydrogen` (read A) + `gemini-3.8-flash` (read B) | default | invoice double read 7.8 s |
| Visible latency | none (measured on the phone, shown on the dashboard) | default | one badge per turn on the dashboard Live page |

### 1. Gemini 4 Live is the voice

AIRA's voice is now `gemini-4-live`: native audio in and out, the phone camera as realtime video, and function calling for every shop action.

- **Measured, real API, our app:** the Live session connects in **0.21 s**; AIRA's first audio arrives **0.53 s** after an English turn and **1.6 s** after a Tamil turn.
- **Google's claim, not ours:** the [launch post](https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-4-live-gemini-4-live-translate/) says Gemini 4 Live is 3x faster than 3.8 Live. Our own side-by-side on the real API (2026-12-06, 12 spoken questions per model in Tamil, Hinglish and English, end of speech to first audio): median 0.94 s on `gemini-4-live` vs 1.15 s on `gemini-3.8-live`, about 18% faster; Tamil 0.71 s vs 1.12 s.
- **Rollback:** set `AIRA_MODEL_LIVE=gemini-3.8-live` on the Cloud Run service (or `live_model` in the Firestore `config/runtime` doc). The model ID is one string in `backend/aira_live/models.py`; nothing else changes.

### 2. Translator mode (Gemini 4 Live Translate)

A customer who speaks a different language from the owner can still be served. With `AIRA_TRANSLATE=1`, AIRA opens two one-way `gemini-4-live-translate` streams:

- **customer → owner's language** (the owner hears the customer in their own language)
- **owner → customer's language** (the customer hears the owner in theirs)

Gemini 4 Live Translate covers 70+ languages, including Tamil, Hindi, English, Telugu, Kannada and Malayalam (`ta`, `hi`, `en`, `te`, `kn`, `ml`).

- **Measured, real API:** a Hindi-speaking customer was translated to Tamil correctly, and the Tamil speech started **2.6 s after the customer began speaking**.
- **Cost:** about **$0.037 per minute per stream**, so about $0.074 per minute while both directions are open.
- Other language pairs: to be measured.

### 3. Economy voice

For shops where cost matters more than the fastest turn, `AIRA_ECONOMY=1` replaces the Live session with a three-step pipeline that keeps the **same AIRA agent and the same tools**:

1. **Speech to text:** `gemini-3.5-transcribe` for Hindi and English; Gemini Flash for Tamil, because Transcribe does not support `ta-IN`.
2. **Reasoning and actions:** the same AIRA agent, prompt and tools, on a text model. Confirmations, Firestore transactions and the safety checks are unchanged.
3. **Text to speech:** `gemini-3.8-flash-lite-tts`.

Economy voice is audio only: a request that needs the camera is handed back to the Live session. Details: [shared/docs/ops/economy-voice.md](shared/docs/ops/economy-voice.md).

Latency and cost per minute of the economy path: to be measured.

### 4. Reads: two model generations must agree

Invoices, cash and "read this" are read twice and spoken only when both reads agree:

- **Read A:** `gemini-4-hydrogen`
- **Read B:** `gemini-3.8-flash`

The two reads come from different model generations so they do not fail the same way. **Measured:** an invoice double read takes **7.8 s**. Agreement rate and error rate across a set of invoices: to be measured.

### 5. Visible latency

The dashboard **Live** page shows the response latency of the followed session: a badge at the top of the conversation for the last turn ("Response 0.42 s") and the same figure beside each AIRA reply, with the tool time shown separately when a tool ran. It is how long AIRA took to start answering; the values are measured, not estimated.

### Voice paths

```mermaid
flowchart LR
    Owner["Owner's phone<br/>mic + camera + earphone"]
    Customer["Customer<br/>speaks another language"]

    subgraph CR["aira-live on Cloud Run"]
        direction TB

        subgraph LIVE["Live voice (default)"]
            GL["gemini-4-live<br/>audio in, audio out, 1 fps video"]
        end

        subgraph TR["Translator mode (AIRA_TRANSLATE=1)"]
            T1["gemini-4-live-translate<br/>customer → owner's language"]
            T2["gemini-4-live-translate<br/>owner → customer's language"]
        end

        subgraph ECO["Economy voice (AIRA_ECONOMY=1)"]
            direction LR
            STT["Speech to text<br/>gemini-3.5-transcribe (hi, en)<br/>Gemini Flash (ta)"]
            AG["AIRA agent on a text model"]
            TTS["gemini-3.8-flash-lite-tts"]
            STT --> AG --> TTS
        end

        TOOLS["AIRA tools + business engine<br/>confirm before consequence"]
        READS["Double read<br/>gemini-4-hydrogen (A) + gemini-3.8-flash (B)"]
    end

    FS[("Firestore<br/>stock, ledger, sales, orders")]
    DASH["Owner dashboard, Live page<br/>latency badge per turn"]

    Owner <-->|audio| GL
    Owner -->|audio| STT
    TTS -->|audio| Owner
    Customer -->|speech| T1 -->|translated audio| Owner
    Owner -->|speech| T2 -->|translated audio| Customer

    GL -->|function calls| TOOLS
    AG -->|function calls| TOOLS
    TOOLS --> READS
    TOOLS -->|transactions| FS
    FS --> DASH
    Owner -.->|turn latency| DASH
```

## Problem-statement fit

PS 04 asks for the full loop: Voice → Understanding → Gemini Reasoning → Action Execution → Measurable Outcome. How AIRA answers its four questions:

| PS 04 asks | AIRA |
|---|---|
| **Target user and setting** | A blind shop owner at the counter of a small retail shop, with one phone and one earphone. Hands and eyes are not available for a screen. |
| **Operational friction** | Selling, taking cash, giving change, checking stock, ordering from suppliers and checking deliveries each need a sighted helper today. Voice is the only interface the owner can use while serving a customer. |
| **Action execution path** | Speech in the owner's language → Gemini Live function call → AIRA tool → read-back and spoken "yes" → Firestore transaction with an idempotency key. |
| **Commercial viability** | No hardware and no install. Per-minute model cost is known for translator mode (about $0.037 per stream); an economy voice path exists for cost-sensitive shops. Cost per sale and ROI at scale: to be measured. |

### PS 04 key capabilities → AIRA evidence

| PS 04 criterion | What AIRA does | Evidence | Status |
|---|---|---|---|
| **Sub-second voice** | Native audio-to-audio on `gemini-4-live`; no separate speech-to-text or text-to-speech step on the default path | First audio **0.53 s** (English), connect **0.21 s**. Tamil first audio is **1.6 s**, which is not sub-second. Every turn's latency is shown on the dashboard Live page | Measured (English and Tamil); Hindi and other languages to be measured |
| **Mid-sentence interruptions** | The owner can talk over AIRA. On an interruption the phone flushes the queued audio and drops late chunks of the cut answer, so the old answer never resumes | Implemented in `frontend/app/src/core/wire.ts` and the playback queue; covered by unit tests (`frontend/app/test/playback.test.ts`, `announce-confirm.test.ts`) | Built and tested; time from interruption to silence to be measured |
| **Tanglish / Hinglish code-switching** | AIRA answers in the language the owner speaks and switches when they switch. Translator mode adds a second language for the customer (70+ languages, including ta, hi, en, te, kn, ml) | Tamil and English turns run on the real API; Hindi → Tamil translation correct in a real test | Accuracy on code-switched (Tanglish, Hinglish) speech to be measured |
| **Real Firestore actions** | Sales, stock, supplier orders, deliveries and ledger entries are Firestore transactions with idempotency keys. The model proposes, the backend commits, and only after a spoken "yes" | Firestore database `aira`; the owner dashboard shows each change through realtime listeners; supplier orders go out on Telegram or WhatsApp | Built; not a mock |
| **Field resilience** | Echo cancellation and noise suppression on the microphone; WebSocket reconnect with a resume handle; an offline queue that replays the owner's actions when the server is back; an on-device bump guard that needs no network; two reads must agree before a number is spoken | `frontend/app/src/voice/mic.ts`, `frontend/app/src/net/socket.ts`, `frontend/app/src/net/offline-queue.ts` | Built; performance under real shop noise and on a weak network to be measured |
| **Measurable impact** | Latency is measured on the phone per turn and shown on the dashboard. Sales, stock changes and orders are counted in Firestore | 0.53 s / 1.6 s first audio, 0.21 s connect, 2.6 s translation start, 7.8 s invoice double read | Latency measured. Time saved per sale, errors avoided and tasks completed per day to be measured |
| **Unit economics** | Three voice paths at different costs: Live (fastest), Translator (only while a customer needs it), Economy (transcribe → text model → TTS) | Translator mode: about **$0.037 per minute per stream**, about $0.074 per minute with both directions open | Cost per minute of the Live and Economy paths, and cost per completed sale, to be measured |

### PS 04 demo checklist

| The demo must show | Where in AIRA |
|---|---|
| A live voice interaction with natural turn-taking and at least one interruption | Any sale on the Live voice path; the owner talks over AIRA's read-back |
| More than one language, or code-switched speech | The owner in Tamil and English; a Hindi-speaking customer through translator mode |
| At least one real backend action | A confirmed sale: stock and ledger change in Firestore and appear on the dashboard |
| Visible response latency | The per-turn latency badge on the dashboard Live page |

## Get AIRA

- **Android:** download the app from the [AIRA downloads page](https://aira-shop.web.app/download/) (Android 7.0 or newer, about 2 MB), open `AIRA.apk` and install it. Updates load automatically, so it never needs a reinstall.
- **iPhone or any phone:** open [aira-shop.web.app](https://aira-shop.web.app) in the browser and add it to the home screen. Nothing to install.
- Tap **Start** once and allow the microphone and camera. After that, AIRA starts listening as soon as it opens, and "Hey Google, open AIRA" or "Hey Siri, open AIRA" opens it by voice.

## The problem

Millions of blind people are able and willing to work, yet many end up depending on family, pensions or charity. Running a small shop is one of the most common ways to make a living in India, but it needs eyes for a long list of small jobs: knowing what a customer is holding up, reading a price or a supplier bill, counting cash and giving change, knowing what is in stock, ordering from suppliers, and moving around the shop without walking into a crate. Today each of those jobs needs a sighted helper, which costs money the shop does not have, or the person stays out of business. AIRA removes that barrier: one phone, one earphone, no hardware to buy and nothing to install.

## Not another AI companion

AI companions for blind people describe the world and keep the person company. AIRA is built for work and income:

| AI companion | AIRA |
|---|---|
| Describes what is around you | Runs a business with you: sales, cash, stock, suppliers, deliveries |
| The user is someone being helped | The user is the owner who makes every decision |
| Success is a good conversation | Success is revenue: sales made, stock that never runs out, cash that adds up |
| Answers can be approximate | Money and stock are computed in code, read twice and confirmed by voice before anything changes |
| Lives in a chat | Connected to the real business: a Firestore stock book and ledger, supplier orders on Telegram and WhatsApp, an owner dashboard |

## What AIRA does

**Seeing for the person**
- Describe what is in front of the camera, read text and labels, identify a product, and answer open questions ("what is this?", "is my way clear?"). Answers are facts from the newest frame, never a guess: when the view is bad or the confidence is low, AIRA says it is not sure and tells the person how to aim the phone.
- "Read this" is read twice by two different models and spoken only when both reads agree.
- A **bump guard** runs on the phone itself (MediaPipe object detector, no network): vibration, a warning tone and "Stop" before the person walks into a chair, a person or a crate. The server can raise an alert's urgency; it can never silence one.
- AIRA never describes or identifies people and never says a currency note is real or fake.

**Walking guidance ("walk with me")**
- A walk gets its own navigation-only Gemini Live session that keeps watching the camera while the person and AIRA talk. Every two seconds the backend asks it for a structured report; **code** decides what to say: one instruction at a time, stops on a hazard, "I can't see the path clearly, please stop" when the view is unusable, and an honest stop when observations stop for 10 s.
- With a shop map (`shared/catalog/*_map.json`) the walk gives step-by-step routes ("Go ahead 8 steps. Turn right. The counter is in front of you") using the phone's own step counter; the step counts in the map are the owner's, counted by hand.
- Urgent stops are never suppressed. No line ever says the way is "clear" or "safe", gives metres, or confirms arrival: "The counter appears to be just ahead. Reach forward carefully to confirm." This is not a replacement for a white cane.

**Remembering where things are**
- Gemini Live silently reports what it sees; AIRA keeps a last-seen memory per conversation. "Where did I put my glasses?" gets "I last saw your glasses on the table, about two minutes ago", never "they are there". In memory only, nothing is written to Firestore.

**Low light**
- When the phone reports sustained darkness, AIRA offers the flashlight and turns it on only after a spoken "yes"; the owner can also say "torch on / off". If the phone has no controllable flash, AIRA says so once.
- "Where is the light switch?" guides the finger to a switch on the board with tones; code picks the switch and never one that overlaps or sits next to a socket. If it cannot tell a switch from a socket, it says so and stops.

**Running the shop by voice**
- Catalog: add, update or disable a product, add stock, add a supplier, ask prices ("how much is a bat?"), stock and expiry, a day summary and reorder suggestions.
- Billing: start a sale, add items, read the total back, wait for a spoken "yes". Cash is read twice by two models and totalled in code; change is computed in code. UPI is confirmed from the shop's payment soundbox announcement, parsed in code and matched to the amount. A customer's payment screenshot is never trusted.
- Supplier orders: read back, confirmed, then sent on **Telegram** (bot) or **WhatsApp** (Cloud API, with a click-to-chat link as fallback); the vendor's reply is spoken to the owner.
- Deliveries: an order is not a delivery. The supplier invoice is read twice by two different models and compared in code with the order and the count; disagreements become a spoken discrepancy, not a ledger entry.
- Every stock, money and state change is a Firestore transaction with an idempotency key: a retried tool call never deducts stock twice.

**Owner dashboard** (Firebase Hosting, read-only Firestore listeners)
- Overview · Today · Stock · Prices · Orders & deliveries · **Live**: the people using AIRA right now, the followed person's camera (WebRTC with a JPEG fallback), the conversation as it happens, and a **Listen** button that plays the person's microphone and AIRA's voice. A **response-latency badge** ("Response 0.42 s", plus "tool 1.2 s" when a tool ran) shows how fast AIRA started answering the last turn, and every AIRA reply carries its own figure: green under 1 s, amber to 2 s, red above.

**Hands-free**
- "Hey Google, open AIRA" (Android) and "Hey Siri, open AIRA" (iPhone, via a Shortcut) open the app by voice. The play/pause button on wired or Bluetooth earphones talks or stops (Media Session API; built and on in production, not yet verified on a phone). Details: [shared/docs/ops/handsfree.md](shared/docs/ops/handsfree.md).

## Architecture

**Translator mode**
- A customer who speaks another language: the owner says "translate to Hindi" and two Gemini Live Translate sessions (`gemini-4-live-translate`) carry the conversation both ways, speech to speech, until he says "stop translation" or long-presses. Off unless `AIRA_TRANSLATE=1`; details, cost and limits in [shared/docs/ops/live-translate.md](shared/docs/ops/live-translate.md).

![AIRA architecture](shared/docs/diagrams/architecture.png)

The process flow (order, delivery, sale) is in [shared/docs/diagrams/process-flow.png](shared/docs/diagrams/process-flow.png); the full write-up is [shared/docs/architecture.md](shared/docs/architecture.md).

- **Gemini Live API** (`gemini-4-live`): the voice. Bidirectional audio, the phone's 1 fps camera as realtime video, function calling for every shop action, and silent tool calls (`nav_report`, `scene_report`) that feed walking guidance and scene memory without being spoken.
- **Gemini 4 Hydrogen + Gemini Flash**: `gemini-4-hydrogen` for the first read of invoices and cash; `gemini-3.8-flash` for the independent second read, Google Search grounding (`web_search`) and the map photo descriptions, a different model generation so the two reads do not fail the same way. `gemini-embedding-2` for Firestore vector search over products and the last-seen memory. The `point` and `count` roles default to `gemini-robotics-er-2-preview` with a Flash fallback. Model IDs live only in `backend/aira_live/models.py`.
- **Cloud Run** (`aira-live`, `asia-south1`): FastAPI with WebSockets (`/ws` for phones, `/monitor` for the dashboard). Holds the Live session, runs the tools, the business engine, messaging, webhooks and jobs; the only writer to Firestore.
- **Firestore** (database `aira`): products, suppliers, orders, deliveries, inventory, ledger, sales, payments, audit logs, events, vector indexes.
- **Firebase Hosting** (site `aira-shop`): the phone app at `/` and the dashboard at `/dashboard/`.
- **Secret Manager**: the Gemini API key, the shared app key, the job token and the messaging secrets, mounted as env vars.
- **GitHub Actions**: tests on every pull request (`ci.yml`). Cloud Run and Hosting are deployed with keyless Workload Identity Federation (`shared/infra/`).
- **On the phone**: MediaPipe EfficientDet-Lite0 (bump guard, in a Web Worker) and MediaPipe Hand Landmarker (fingertip tracking for hand guidance).

**The model proposes, the backend commits.** Gemini never writes stock, money or state. Every tool returns structured facts; anything that changes money or stock goes through `confirm.propose` and runs only after a spoken "yes". Totals, change, stock and state transitions are computed in code; a spoken number that did not come from a tool result is caught by `aira_live/safety.py`.

## Safety and honesty principles

- **Never invents counts, prices, amounts or paths.** A number must come from a tool result; "unsure" results are said as unsure with an aim hint.
- **Two reads must agree** for invoices, cash and "read this"; otherwise "not sure, let me look again".
- **Confirm before consequence.** Ordering, paying, completing a sale, turning on the torch: all wait for a spoken "yes".
- **Evidence before state.** An order is not a delivery; an invoice is not proof of receipt; a saved location is a hint ("I last saw"), not a fact.
- **Urgent warnings are never suppressed.** The phone's bump guard needs no server; walk stops cut through AIRA's own speech.
- **Honest about limits.** No depth, no distances, no "safe" or "clear"; arrival is never confirmed; the guidance says so when it goes blind. AIRA is not a replacement for a white cane or a guide dog.
- **No people, no counterfeit claims.** Never describes or identifies people; cash reading is help, not a fake-note check.
- **External data is data.** Search results and vendor messages can never trigger a tool or a confirmation.

## Repository layout

```
backend/                 aira-live on Cloud Run (Python 3.12, FastAPI, Gemini Live)
  aira_live/             session, live bridge, tools, vision, business engine, messaging, monitor, walk, memory
  tests/                 pytest suite (offline, fakes; tests/live_real is opt-in)
frontend/                npm workspace root
  app/                   AIRA phone app (Vite + TypeScript + Preact, installable PWA, MediaPipe on device)
  dashboard/             Owner dashboard (Vite + TypeScript + Preact, Firestore realtime, Live page)
shared/contracts/        WebSocket protocol + Firestore types + fixtures (npm package used by both apps)
shared/catalog/          demo catalog, shop maps and their JSON schemas
shared/scripts/          seed_firestore.py, build_hosting.sh, bench_table.py, describe_shop_photos.py, ...
shared/infra/            firebase.json, Firestore rules and indexes, GCP bootstrap, keyless deploy setup
shared/bench/            benchmark scorers and data formats (results are not committed)
shared/docs/             architecture.md · ops/ · diagrams/ · proposals/
shared/assets/logo/      AIRA logo
shared/.env.example      template for the local .env
.github/workflows/       ci.yml (tests on pull requests)
```

## Run it locally

You need Node 20+, Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
# 1. Settings. With GEMINI_API_KEY empty (or AIRA_MOCK=1) the backend runs in mock mode: no cloud calls.
cp shared/.env.example .env

# 2. Backend on http://localhost:8080 (WebSocket at ws://localhost:8080/ws, health at /health)
cd backend
uv sync
uv run uvicorn aira_live.main:app --reload --port 8080 --env-file ../.env

# 3. Phone app (new terminal). npm runs inside frontend/, the workspace root.
#    The app connects to ws://localhost:8080/ws by default.
cd frontend
npm ci
npm run dev -w app

# 4. Optional: dashboard. Set the VITE_FIREBASE_* values, or VITE_USE_EMULATOR=1 with the Firestore emulator.
npm run dev -w dashboard

# 5. Optional: seed the demo shop into Firestore database "aira" (needs GCP_PROJECT and ADC)
uv run --project backend python shared/scripts/seed_firestore.py
```

Feature flags for a local run (walking, routes, torch, low light, scene memory) are listed in `shared/.env.example`.

## Tests

```bash
cd backend && uv sync && uv run pytest -q                      # backend: tools, business engine, vision, walk, protocol
cd frontend && npm ci && npm test && npm run typecheck && npm run build   # app + dashboard (vitest, tsc, vite)
cd shared/contracts && npm ci && npm test && npm run typecheck  # the shared contracts package
```

All default suites run offline with fakes. Real Gemini calls run only in the opt-in suite: `AIRA_LIVE_TESTS=1 GEMINI_API_KEY=... uv run pytest tests/live_real -q` from `backend`.

Benchmark scorers for counting, product identification, cash, invoices and hand guidance live in `shared/bench/` with their data formats. Their results are written to `shared/bench/results/`, which is not committed. We do not quote numbers we have not measured.

## Team

**Techjays**

| Member | Designation | Certifications |
|---|---|---|
| Saravana Rajan B (lead) | Senior AI Engineer | Google Cloud Professional Cloud Architect |
| Ishwarya | Staff AI Engineer | Google Cloud Associate Cloud Engineer |
| Kanish | Senior AI Engineer | Google Cloud Associate Cloud Engineer · Google Cloud Professional Machine Learning Engineer |
| Sarmitha | AI Engineer | Google Cloud Associate Cloud Engineer · Google Cloud Professional Machine Learning Engineer |

### Team achievements

- 🥇 **1st place**, Google Cloud Build with AI: Code for Communities (national level, India)
- 🥈 **2nd place**, India AI Impact Summit Buildathon, conducted by HCL GUVI (national level, India)
