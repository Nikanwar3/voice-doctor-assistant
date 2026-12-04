# Aura Clinic — Voice Doctor Appointment Assistant

A voice AI agent that checks doctor availability, books appointments, and
cancels appointments over a live, phone-style call in the browser — plus a
dashboard to place the call and watch it happen in real time.

## Contents

- [Features](#features)
- [Stack](#stack)
- [Architecture](#architecture)
- [Setup](#setup)
- [The three tools](#the-three-tools)
- [Observability & reliability](#observability--reliability)
- [Running with Docker](#running-with-docker)
- [Project structure](#project-structure)
- [Pipeline description](#pipeline-description-for-the-submission-form)
- [Notes](#notes--things-worth-knowing-before-youre-asked-about-them)

## Features

**Part A — Voice pipeline**
- [x] Real-time voice pipeline built with Pipecat: caller audio → STT → LLM → TTS → caller audio
- [x] `check_doctor_availability`, `book_appointment`, `cancel_appointment` registered as LLM tools
- [x] Caller identified only by the phone number they speak — no login, no OTP, no caller ID
- [x] Agent reads the phone number back and confirms it before booking or cancelling
- [x] Silero VAD (bonus)

**Part B — Frontend dashboard**
- [x] Start/end a voice call with the agent from the browser
- [x] Live transcript of the conversation
- [x] List of doctors and their available slots
- [x] List of appointments that updates after a booking or cancellation
- [x] Phone-style call screen — ringing/connecting → connected → ended, caller name, timer, mute, end call (bonus)
- [x] Live audio waveform reacting to the agent's voice (bonus)
- [x] Booking/cancellation confirmation card inside the call screen (bonus)
- [x] Dashboard rows flash when the agent books or cancels (bonus)
- [x] Ring and end-call tones, mobile-friendly layout (bonus)

**Part C — Observability & reliability**
- [x] OpenTelemetry tracing across incoming call → STT → LLM → TTS → response, console exporter by default, OTLP when configured
- [x] Prometheus `/metrics` endpoint + Grafana dashboard JSON + `docker-compose` services for both
- [x] Separate latency histograms for API, STT, LLM and TTS (not one aggregate)
- [x] Structured JSON logs carrying a request id and conversation id through every line of one call
- [x] Bounded-exponential-backoff retry for STT/LLM/TTS provider calls
- [x] Per-stage timeouts with a spoken fallback apology when a stage exhausts its retries
- [x] `/health/live` and `/health/ready` (checks SQLite + provider API keys)
- [x] Every tool call (book/cancel/check) recorded with outcome + reason, queryable via `/api/tool-calls`; `appointment_bookings_failed_total` metric
- [x] Per-turn LLM token counts and $ cost, aggregate + per-conversation via `/api/usage`
- [x] Dockerfiles for backend + frontend, `docker-compose.yml` (dev) + `docker-compose.prod.yml` (prod overlay)

## Stack

| Piece          | Choice                                                                                                                                            |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Voice pipeline | [Pipecat](https://github.com/pipecat-ai/pipecat) (Python)                                                                                         |
| STT / TTS      | ElevenLabs                                                                                                                                         |
| LLM            | Google Gemini via Pipecat's `GoogleLLMService`|
| Transport      | Pipecat's SmallWebRTC (peer-to-peer, no third-party calling account needed)                                                                       |
| VAD            | Silero                                                                                                                                             |
| Frontend       | React + Vite, official `@pipecat-ai/client-js` / `@pipecat-ai/client-react` SDKs                                                                  |
| Mock data      | SQLite (`backend/clinic.db`, created and seeded automatically on first run)                                                                       |

## Architecture

```
Browser (React dashboard)
 ├─ REST polling ───────────────► FastAPI  /api/doctors, /api/appointments  ───► SQLite
 └─ WebRTC call ────────────────► FastAPI  /api/offer  ───► one Pipecat pipeline per call;
                                    caller audio → ElevenLabs STT → Gemini LLM (+ tools)
                                    → ElevenLabs TTS → caller audio
                                    Gemini's tool calls read/write the same SQLite file.
```

Each call gets its own pipeline instance and its own fresh conversation
history — `server.py` spawns `run_bot()` as a background task per WebRTC
offer, so nothing from one caller's conversation leaks into another's. The
dashboard and the voice pipeline are two views onto the same SQLite file,
which is what makes a booking made by voice show up on the dashboard a moment
later. The dashboard uses periodic polling to keep appointment and doctor availability data synchronized.

## Setup

### 1. Get API keys

- **Google Gemini** — free key at https://aistudio.google.com/apikey
- **ElevenLabs** — key at https://elevenlabs.io/app/settings/api-keys (used
  for both STT and TTS)

### 2. Backend

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate        # .venv\Scripts\activate on Windows
pip install -r requirements.txt
cp .env.example .env             # fill in GOOGLE_API_KEY and ELEVENLABS_API_KEY
python server.py                 # serves on http://localhost:7860
```

### 3. Frontend

```bash
cd frontend
cp .env.example .env             # defaults already point at localhost:7860
npm install
npm run dev                      # opens on http://localhost:5173
```

Open the dashboard, click **Try Call**, allow microphone access, and talk to
Aura. Say a phone number, ask what's available, and book or cancel — the
appointments panel updates within a few seconds.

Three slots are pre-booked under these phone numbers, so you can demo the
*cancel* flow immediately without booking first: `9876543210`, `9123456780`,
`9988776655`.

## The three tools

Defined in `backend/tools.py`, registered into the LLM context in
`backend/bot.py`. Pipecat builds each tool's JSON schema straight from the
function's type hints and docstring, so there's no separate schema to keep in
sync with the code:

| Tool | Signature | What it does |
| --- | --- | --- |
| `check_doctor_availability` | `(doctor_name, date)` | Looks up open slots. Either field can be `"any"` if the caller has no preference. |
| `book_appointment` | `(phone_number, doctor_name, date, time)` | Books a specific open slot under the caller's phone number. |
| `cancel_appointment` | `(phone_number, date)` | Cancels the caller's booked appointment, found only by phone number (`date` can be `"any"`). |

The system prompt (in `bot.py`) instructs the agent to read the phone number
back in digit groups and get an explicit "yes" before calling
`book_appointment` or `cancel_appointment` — this is enforced at the prompt
level, not in code, matching how a real receptionist would confirm it by ear.

Phone numbers are normalized to their last 10 digits in `store.py`, so it
doesn't matter whether the caller says them with spaces, dashes, or a country
code — `book_appointment` and `cancel_appointment` always match on the same
normalized form.

## Observability & reliability

### Tracing

`backend/observability.py` configures an OpenTelemetry `TracerProvider` on
import. `OTEL_TRACES_EXPORTER` picks where spans go:

- `console` (default) — one short summary line per finished span via loguru,
  no external infra required.
- `otlp` — spans ship to `OTEL_EXPORTER_OTLP_ENDPOINT` (an OTel Collector,
  Jaeger, etc).
- `none` — spans are created (so code depending on "a current span exists"
  still works) but nothing is exported.

Each call gets one root span (`incoming_call`), with a child span per
STT/LLM/TTS attempt and per tool call, all tagged with `conversation_id` and
`request_id`.

### Metrics

`GET /metrics` on the backend exposes Prometheus-format counters and
histograms, including:

| Metric | What it tracks |
| --- | --- |
| `api_request_latency_seconds` | HTTP request latency (separate from pipeline stages) |
| `stt_latency_seconds` / `llm_latency_seconds` / `tts_latency_seconds` | **Separate** histograms per pipeline stage |
| `pipeline_stage_retries_total` / `pipeline_stage_errors_total` / `pipeline_stage_fallbacks_total` | Retry attempts, exhausted-retry failures, and spoken fallbacks, by stage |
| `tool_calls_total{tool,outcome}` | Every tool invocation, by outcome |
| `appointment_bookings_failed_total{reason}` | Failed bookings specifically |
| `llm_tokens_total{kind}`, `tts_characters_total`, `stt_audio_seconds_total`, `inference_cost_usd_total{stage}` | Usage and modeled $ cost |
| `active_calls` | Gauge of in-progress calls |

See [Running with Docker](#running-with-docker) for the bundled
Prometheus + Grafana setup; the dashboard JSON lives at
`deploy/grafana/dashboards/voice-doctor-assistant.json`.

### Structured logging & correlation ids

Every log line is one JSON object (`LOG_FORMAT=text` for human-readable
instead) carrying `conversation_id` (one per call) and `request_id` (one per
conversational turn — reset each time a new transcript comes in), so one
call's logs can be pulled out of a shared stream:

```bash
docker compose logs backend | grep '"conversation_id": "call_abc123"'
```

### Retry, timeout & fallback

`backend/resilience.py` + `backend/resilient_services.py` wrap each
provider call (ElevenLabs STT, Gemini LLM, ElevenLabs TTS) in bounded
exponential backoff with full jitter, a per-attempt timeout, and a spoken
fallback apology if every attempt is exhausted — see the docstrings on
`ResilientSTTService`/`ResilientLLMService`/`ResilientTTSService` for the
reasoning behind each one's specific retry point (in short: TTS runs over
HTTP rather than Pipecat's websocket variant specifically so a failed
utterance can always be retried wholesale without risking duplicate audio).
Tunable per stage via `{STT,LLM,TTS}_MAX_ATTEMPTS`, `*_TIMEOUT_SECONDS`,
`*_RETRY_BASE_DELAY_SECONDS`, `*_RETRY_MAX_DELAY_SECONDS` (see `.env.example`).

### Health checks

- `GET /health/live` — process is up, no dependency checks.
- `GET /health/ready` — 200 only if SQLite is reachable and both
  `GOOGLE_API_KEY`/`ELEVENLABS_API_KEY` are configured; 503 otherwise.

### Tool-call audit & cost tracking

Every `check_doctor_availability` / `book_appointment` / `cancel_appointment`
call is recorded (outcome, failure reason, duration) and queryable:

```bash
curl 'http://localhost:7860/api/tool-calls?tool_name=book_appointment&success=false'
curl 'http://localhost:7860/api/usage'                     # aggregate totals
curl 'http://localhost:7860/api/usage?conversation_id=call_abc123'
```

The $/token price table defaults to current Gemini Flash / ElevenLabs list
pricing and is overridable via `.env` (`LLM_PROMPT_PER_1K_TOKENS_USD`, etc., or
one `COST_TABLE_JSON` blob) — see `.env.example`.

## Running with Docker

```bash
cp backend/.env.example backend/.env   # fill in GOOGLE_API_KEY, ELEVENLABS_API_KEY
docker compose up --build
```

This starts four services on one network:

| Service | URL | What |
| --- | --- | --- |
| `backend` | http://localhost:7860 | FastAPI + Pipecat voice pipeline |
| `frontend` | http://localhost:5173 | React dashboard (nginx-served build) |
| `prometheus` | http://localhost:9090 | Scrapes `backend:7860/metrics` every 10s |
| `grafana` | http://localhost:3000 | Pre-provisioned "Voice Doctor Assistant" dashboard (anonymous viewer access in dev; `admin`/`admin`) |

For a production-flavored run (no dev bind mounts, restart policies, JSON
logs forced, Grafana auth required), copy `backend/.env.prod.example` to
`backend/.env.prod`, set a `GRAFANA_ADMIN_PASSWORD`, and layer the prod
overlay on top:

```bash
cp backend/.env.prod.example backend/.env.prod   # fill in real keys
GRAFANA_ADMIN_PASSWORD=change-me \
  docker compose -f docker-compose.yml -f docker-compose.prod.yml up --build -d
```

## Project structure

```
backend/
  server.py              FastAPI app: WebRTC signaling (/api/offer), REST API, /metrics, /health/*
  bot.py                 The Pipecat pipeline for one call (STT → LLM → TTS, VAD, system prompt)
  tools.py                The three LLM-callable tool functions, instrumented with outcome tracking
  store.py               SQLite-backed data layer (doctors, slots, appointments, tool calls, usage)
  observability.py       Tracing, Prometheus metrics, structured logging, cost table
  resilience.py          Generic bounded-retry/timeout helper used by every stage wrapper
  resilient_services.py  STT/LLM/TTS subclasses: retry, timeout, spoken fallback
  usage_sink.py           Pipeline tap: Pipecat usage metrics -> token/cost accounting
  Dockerfile
deploy/
  prometheus/prometheus.yml                       Scrape config
  grafana/provisioning/...                        Datasource + dashboard provisioning
  grafana/dashboards/voice-doctor-assistant.json  The Grafana dashboard
frontend/
  src/App.jsx                     Top-level layout and shared poll timer
  src/pipecatClient.js            PipecatClient + SmallWebRTCTransport setup
  src/api.js                      REST calls to the backend
  src/components/DoctorsPanel.jsx      Doctors & availability list
  src/components/AppointmentsPanel.jsx Appointments list with new-row highlighting
  src/components/CallPhone.jsx         The phone-style call overlay
  src/components/Waveform.jsx          Canvas audio visualizer
  Dockerfile, nginx.conf
docker-compose.yml       Dev: backend + frontend + Prometheus + Grafana
docker-compose.prod.yml  Prod overlay: restart policies, no dev mounts, env-file driven
```

## Pipeline description (for the submission form)

> The agent is a single Pipecat pipeline: the browser streams mic audio over
> WebRTC straight into the backend (no telephony provider — Pipecat's
> SmallWebRTC transport handles the peer connection directly), ElevenLabs
> transcribes it, the text goes to Gemini along with the running conversation
> history and three function tools, and Gemini's reply is spoken back through
> ElevenLabs TTS. Silero VAD sits in front of the LLM so it only responds once
> the caller has actually stopped talking. The three tools
> (`check_doctor_availability`, `book_appointment`, `cancel_appointment`) are
> plain Python functions that read and write a small SQLite database of mock
> doctors, slots, and appointments; Pipecat auto-generates their JSON schemas
> from type hints and docstrings, so Gemini sees exactly what each tool needs.
> The caller is identified purely by the phone number they say out loud —
> there's no auth — so the system prompt requires the agent to read it back
> and get explicit confirmation before it's allowed to book or cancel
> anything. The React dashboard polls the same database over a small REST
> API, which is how a booking made mid-call shows up live in the appointments
> list.

## Notes / things worth knowing before you're asked about them

- One call = one pipeline instance with its own fresh conversation history;
  nothing about a prior call leaks into the next one.
- Mock data lives in `backend/clinic.db`, created and seeded the first time
  `server.py` or `bot.py` runs. Delete the file to reset to the seed data.
- No API keys are committed — `backend/.env`, `backend/.env.prod` and
  `frontend/.env` are git-ignored; only the `.env*.example` files are tracked.
- Tool-call audit rows and usage/cost rows live in the same `clinic.db`
  SQLite file as doctors/slots/appointments (see `store.py`); deleting the
  file resets all of it, not just the clinic data.
