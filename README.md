# Atlas — Agentic Travel & Lifestyle Assistant

Atlas is a full-stack AI chat application that helps users plan trips, check live weather, stay on top of the news, and build a personal itinerary. Instead of guessing, Atlas **always fetches real data** before answering — then turns it into practical recommendations like what to pack, when to go out, or what's happening in a city. Any change to the user's saved itinerary pauses for human approval before it's written anywhere.

This repo contains three services that work together: a data API (`mcp-server`), a LangGraph multi-agent backend powered by Groq (`backend`), and a browser chat UI (`frontend`).

---

## Project Overview

**Atlas** is a travel and lifestyle assistant with a friendly personality. Ask it things like:

- *"What's the weather in Tokyo right now?"*
- *"I'm visiting London for 4 days — what should I expect?"*
- *"What's the latest tech news?"*
- *"What's happening in Berlin this week?"*
- *"Add a 3-night trip to Lisbon starting April 10"* — proposes an itinerary item, but won't save it until you approve it

Behind the scenes, a supervisor routes each message to one or more specialist sub-agents (weather, news, itinerary) that call live tools; an aggregator then combines whatever ran into a single human-friendly reply. The chat UI shows live status updates while Atlas works (e.g. *"Atlas is checking the weather..."*), and itinerary changes show up as an approval card instead of being saved silently.

### What each layer does

| Layer | Role |
|-------|------|
| **Frontend** | Chat UI — sends messages, streams status updates, displays replies, and renders itinerary approval cards plus an audit log viewer |
| **Backend** | Groq-powered LangGraph multi-agent graph (supervisor, specialist sub-agents, aggregator) with 5 tools; itinerary writes pause for human approval and are recorded in a SQLite audit trail |
| **MCP Server** | REST API wrapping OpenWeatherMap and NewsAPI |

### Agent tools

| Tool | Data source | Example use |
|------|-------------|-------------|
| `current_weather` | OpenWeatherMap | Current conditions for a city |
| `weather_forecast` | OpenWeatherMap | 1–5 day forecast |
| `news_headlines` | NewsAPI | Headlines by topic |
| `local_news` | NewsAPI | Local news for a city |
| `propose_itinerary_item` | SQLite (`atlas.db`) | Propose saving a trip (city + dates + notes) — pauses for human approval before anything is written |

---

## Architecture

```
┌──────────────────┐   POST /chat/stream (SSE)   ┌──────────────────┐   HTTP GET    ┌──────────────────┐
│                  │ ───────────────────────────► │                  │ ────────────► │                  │
│     frontend     │                              │     backend      │               │    mcp-server    │
│   (static HTML)  │ ◄─────────────────────────── │  (FastAPI +      │ ◄──────────── │    (FastAPI)     │
│   port 3000      │   status/pending_approval/   │   LangGraph      │   JSON data   │    port 8001     │
│                  │   done SSE events            │   multi-agent    │               │                  │
└──────────────────┘                              │   graph + Groq)  │               └────────┬─────────┘
                                                  │   port 8000      │                        │
                                                  │        │         │                        │
                                                  │        ▼         │       ┌────────────────┴────────────────┐
                                                  │  atlas.db        │       ▼                                 ▼
                                                  │  (SQLite:        │  OpenWeatherMap API                  NewsAPI
                                                  │  itinerary,      │  (weather + geocoding)          (headlines + search)
                                                  │  audit log,      │
                                                  │  checkpoints)    │
                                                  └──────────────────┘
```

### The backend graph (`backend/graph.py`)

The backend is no longer a single ReAct agent — it's a LangGraph `StateGraph` with a supervisor, three specialist sub-agents that can run in parallel, and an aggregator that composes the final reply:

```
        conversation history + new message
                    │
                    ▼
            ┌───────────────┐
            │   supervisor   │   structured-output routing decision:
            │                │   which of weather / news / itinerary
            └───────┬────────┘   does this message need? (can be several,
                    │            or none for plain conversation)
                    │
     fan out — every matching sub-agent runs in parallel
                    │
      ┌─────────────┼──────────────────┐
      ▼             ▼                  ▼
┌───────────┐ ┌───────────┐   ┌─────────────────────┐
│ weather_  │ │  news_    │   │   itinerary_agent    │
│ agent     │ │  agent    │   │                      │
│           │ │           │   │ propose_itinerary_   │
│ current_  │ │ news_     │   │   item(city, dates,  │
│ weather,  │ │ headlines,│   │   notes)             │
│ weather_  │ │ local_news│   │        │             │
│ forecast  │ │           │   │        ▼             │
└─────┬─────┘ └─────┬─────┘   │  interrupt() — see   │
      │             │         │  "Human-in-the-Loop" │
      │             │         │  below               │
      │             │         └──────────┬───────────┘
      └──────┬──────┴────────────────────┘
             ▼
      ┌──────────────┐
      │  aggregator   │   combines whichever sub-agent
      │               │   result(s) actually ran into
      └──────┬────────┘   ONE final reply
             ▼
      final AIMessage → streamed to the frontend as SSE
```

### Request flow

1. **User** sends a message in the browser (`frontend/index.html`), tagged with a `conversation_id` that stays stable for the whole chat session.
2. **Frontend** POSTs to `http://localhost:8000/chat/stream` with the message, conversation history, and `conversation_id`.
3. **Backend**'s `supervisor` node (a structured-output Groq call) decides which specialist sub-agents the message needs — `weather_agent`, `news_agent`, `itinerary_agent`, any combination, or none.
4. Every selected sub-agent runs **in parallel** in the same step. `weather_agent`/`news_agent` call the MCP server over HTTP and return factual findings; `itinerary_agent` calls `propose_itinerary_item`, which pauses the whole graph for human approval (see below) if a save is proposed.
5. **MCP server** geocodes cities, calls OpenWeatherMap and NewsAPI, and returns clean JSON.
6. Once every selected branch has finished (or the itinerary branch is paused awaiting approval), the **aggregator** node composes one final, persona-consistent reply from whatever findings are available.
7. **Frontend** removes the status bubble and displays the reply — or, if the graph paused, renders an approval card instead.

### Service summary

| Service | Folder | Stack | Default port |
|---------|--------|-------|--------------|
| MCP Server | `mcp-server/` | Python, FastAPI, httpx | `8001` |
| Backend | `backend/` | Python, FastAPI, LangChain, LangGraph, Groq, SQLite | `8000` |
| Frontend | `frontend/` | Static HTML/CSS/JS | `3000` |

---

## Human-in-the-Loop Itinerary Approval

Nothing is ever written to the itinerary without an explicit human decision. When `itinerary_agent` calls `propose_itinerary_item`:

```
POST /chat/stream                                    POST /approve
        │                                                   ▲
        ▼                                                   │
 supervisor → itinerary_agent → propose_itinerary_item(...)  │
                                        │                    │
                          assess_itinerary_risk()            │
                          deterministic, no LLM call:         │
                          • start date in the past  → high    │
                          • end date before start   → high    │
                          • overlaps an existing trip → medium │
                          • longer than 21 nights     → medium │
                          • otherwise                 → low    │
                                        │                    │
                          one cheap extra LLM call →           │
                          short human-readable context note    │
                                        │                    │
                                        ▼                    │
                                  interrupt(payload) ─────────┘
                                        │      graph execution pauses here;
                                        │      state is checkpointed to
                                        │      atlas.db (LangGraph's
                                        │      AsyncSqliteSaver) so the pause
                                        │      survives the HTTP round trip
                                        ▼
                        SSE event: pending_approval
                        { thread_id, proposed_item, risk, context_note }
```

1. **Risk assessment is deterministic**, not LLM-judged (`backend/risk.py`) — the same inputs always produce the same risk level and reasons, so it can't be talked out of flagging a real problem.
2. **A separate, cheap LLM call** adds a one-line human-readable context note (e.g. *"This is a 30-night stay, unusually long"*) — informational only, not part of the risk decision.
3. The graph then calls LangGraph's `interrupt()`, which pauses execution and returns a `pending_approval` SSE event instead of a final reply. The paused state is checkpointed to `atlas.db`, so it survives across the HTTP request boundary until someone resolves it.
4. A human resolves it — via the approval card in the UI, or directly with `POST /approve` — with one of three decisions:
   - **`approve`** — saves exactly what was proposed.
   - **`edit`** — saves human-corrected city/dates/notes instead of the original proposal.
   - **`reject`** — nothing is saved.
5. Every proposal and its eventual decision is recorded in an **audit trail** (the `audit_log` table in `atlas.db`): proposed values, risk level and reasons, the context note, the human decision, the final (possibly edited) values, and both a `proposed_at` and `decided_at` timestamp. View it via `GET /audit-log` or the "View audit log" panel in the UI.

**Note:** while a proposal is pending on a given `conversation_id`, sending another chat message on that same conversation is blocked (the backend re-surfaces the same pending card) rather than silently abandoning the paused proposal — resolve it first via approve/edit/reject.

### Authentication and approval integrity

Every endpoint except `/health` and `/auth/login` requires a signed-in user (`backend/auth.py`, stdlib only):

- **Accounts** are created from the command line, never over HTTP: `cd backend && python auth.py create-user alice` (Docker: `docker compose exec backend python auth.py create-user alice`). Passwords are hashed with scrypt and a per-user salt.
- **Sessions** are a random token in an `HttpOnly`, `SameSite=Strict` cookie. Only its SHA-256 hash is stored, with an absolute expiry (`ATLAS_SESSION_TTL_SECONDS`, default 12 h) checked on every request. The cookie gets the `Secure` flag when the request arrives over HTTPS or `ATLAS_COOKIE_SECURE=true` (set this when TLS terminates in front of nginx). `POST /auth/logout` deletes the session.
- **CSRF**: every state-changing request (`/chat`, `/chat/stream`, `/approve`, `/auth/logout`) must send the session's token in an `X-CSRF-Token` header. The token comes from `/auth/login` or `/auth/me` and is held in page memory only.
- **Ownership**: a conversation (`conversation_id`) belongs to whoever uses it first. Another user's conversation or proposal returns `404`. `GET /audit-log` returns only the caller's proposals. The risk overlap rule only compares a user's own trips.
- **CORS** is off by default, since nginx serves the UI same-origin. To allow another origin, list it in `ATLAS_CORS_ORIGINS`.

Each proposal has a stable, unique **`proposal_id`**: `uuid5(thread_id | checkpoint_ns | tool_call_id)`.
- The tool call id is injected by LangGraph's ToolNode (`InjectedToolCallId`).
- `checkpoint_ns` names the exact tool task. LangGraph derives it from the checkpoint and step, so a resume re-runs the tool body with the same namespace and the same id, while every new turn gets a new one. That keeps ids unique even when a model provider reuses tool-call ids such as `call_0`.
- If two different proposals ever did derive the same id, the tool refuses to pause on the second one rather than reuse the first one's decision.

`POST /approve` takes `proposal_id`, not `thread_id`:

1. The proposal's audit row (status `pending`) is written by the tool **before** `interrupt()`.
2. `/approve` checks ownership, the edit's values, and that this proposal has a pending interrupt in its conversation. It then **claims** the proposal with one conditional `UPDATE … SET status='deciding' WHERE status='pending'`, recording the decision and any edited values. Only one concurrent request can win; the others get `409` and never resume the graph. Only one decision per conversation runs at a time.
3. The decision is applied by a **background task**, not by the HTTP request. The resume is keyed by the proposal's interrupt id, so it reaches exactly that proposal even when the model proposed several items in one turn; those are then decided one at a time. If the client disconnects, the task still finishes; the client just stops receiving events.
4. The resumed tool **finalizes** in one SQLite transaction: audit row → `decided` plus, for approve/edit, the itinerary insert. The database enforces exactly-once on its own, without the claim, the in-process checks or the HTTP layer:
   - a unique index on `itinerary_items.proposal_id`;
   - a trigger that only allows an item for a proposal already decided as approved/edited;
   - triggers that freeze decided rows and only allow `pending → deciding → decided`.

   If finalization fails, the run fails **without** consuming the interrupt, so the proposal can still be completed.

#### Recovering an interrupted decision

Retry `POST /approve` with the **same** decision (and the same edited values). A different decision gets `409`: once claimed, the human's decision is final. Recovery depends only on what is known to be running, **never on elapsed time**:

| State | Retry does |
|---|---|
| `deciding`, and this process is still applying it | `409` "still being processed", however old the claim is |
| `deciding`, nothing in this process is applying it (the run failed, e.g. a database error, or a previous backend process claimed it and is gone) | Atomically takes over (compare-and-set on `claim_attempt`) and re-applies the recorded decision. Finalization was atomic, so nothing had been written; it's written now, once. |
| `decided` but its interrupt is still pending (the process died after the commit, before LangGraph saved the checkpoint) | Lets the conversation catch up. The tool finds the proposal already decided, writes nothing, and reports the recorded outcome. |
| `decided` with no pending interrupt | `409` "already decided" |

This assumes a single backend process (SQLite, one uvicorn worker), as the deployment already requires. The approval card in the UI re-enables its buttons after an error, so the user can retry from there. After a page reload, the UI starts a new conversation, so recovering a proposal from an older conversation needs a direct `POST /approve` with its `proposal_id`, which is listed in `/audit-log`.

To give up on a `deciding` proposal instead: stop the backend, confirm `SELECT * FROM itinerary_items WHERE proposal_id = '<id>'` is empty, then run `UPDATE audit_log SET status = 'abandoned' WHERE proposal_id = '<id>' AND status = 'deciding'`.

#### Upgrading an existing `atlas.db`

`init_db()` migrates in place on startup by adding columns, tables, indexes and triggers; nothing is dropped.
- Rows created before this change become `status = 'legacy'` with no owner: no user can see or decide them, and they can't be changed.
- Proposals that were pending before the upgrade have no `proposal_id` and can't be approved.
- **Conversations from before the upgrade belong to no one, and nobody can claim them.** A conversation id that already has checkpoint data or a legacy audit row, but no owner, returns `404` to every user, so knowing an old id doesn't expose its messages. To hand one to a user deliberately: `INSERT INTO threads (thread_id, owner_user_id, created_at) VALUES ('<thread_id>', <user_id>, datetime('now'))`.

For a clean start, delete `atlas.db` (Docker: `docker compose down -v`).

### Date handling

`propose_itinerary_item` normalizes dates to ISO `YYYY-MM-DD` (`tools._normalize_date`) before the risk check. A year-less date such as `May 5` resolves to its next upcoming occurrence. **A year-less `Feb 29` is intentionally rejected** with an error asking for an explicit year (`Feb 29, 2028` is accepted): which leap year was meant is ambiguous, so the agent is made to ask instead of guessing. This behavior is pinned by `backend/tests/test_dates.py`.

City names are compared for the overlap rule after normalization (case-insensitive, with anything after the first comma dropped), so `Lisbon, Portugal` overlaps an existing `Lisbon` trip. Trade-off: same-name cities in different countries or states (`Paris, FR` vs `Paris, TX`) are also treated as the same city, which can only cause an extra warning, never a missed one. Tests: `cd backend && pip install -r requirements-dev.txt && python -m pytest`.

---

## Prerequisites

- **Python 3.11 specifically** for the backend (not 3.10 or earlier) — LangGraph's `interrupt()` relies on `contextvars` propagation through async execution that only works reliably on Python ≥ 3.11. `mcp-server` and the static frontend have no such constraint.
- **pip** and **venv**
- A modern web browser
- Free API keys from OpenWeatherMap, NewsAPI, and Groq (see below)

---

## Quick Start (~10 minutes)

```bash
# 1. Clone the repo
git clone <your-repo-url>
cd atlas-ai-agent

# 2. Set up API keys (see sections below), then configure .env files
cp mcp-server/.env.example mcp-server/.env
cp backend/.env.example backend/.env
# Edit both .env files and paste your keys

# 3. Start MCP server (terminal 1)
cd mcp-server
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8001

# 4. Start backend (terminal 2) — must be Python 3.11
cd backend
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python auth.py create-user alice   # prompts for a password (min 10 chars)
uvicorn main:app --reload --port 8000

# 5. Start frontend (terminal 3)
cd frontend
python -m http.server 3000

# 6. Open the app
# → http://localhost:3000
```

**Windows:** replace `source .venv/bin/activate` with `.venv\Scripts\activate`.

Verify the stack is healthy:

- MCP server: [http://localhost:8001/health](http://localhost:8001/health)
- Backend: [http://localhost:8000/health](http://localhost:8000/health)
- API docs: [http://localhost:8001/docs](http://localhost:8001/docs) and [http://localhost:8000/docs](http://localhost:8000/docs)

---

## Getting API Keys (Free Tiers)

All three providers offer free tiers sufficient for local development.

### 1. OpenWeatherMap

Used by the MCP server for current weather, forecasts, and city geocoding.

1. Go to [https://openweathermap.org/api](https://openweathermap.org/api) and click **Sign Up** (top right), or register directly at [https://home.openweathermap.org/users/sign_up](https://home.openweathermap.org/users/sign_up).
2. Confirm your email address.
3. Open [https://home.openweathermap.org/api_keys](https://home.openweathermap.org/api_keys).
4. Copy the default API key (or create a new one).
5. **Note:** new keys can take up to 2 hours to activate. If you get auth errors immediately after signup, wait and retry.

**Free tier:** 1,000 calls/day for Current Weather and 5-day Forecast.

### 2. NewsAPI

Used by the MCP server for topic headlines and local news search.

1. Go to [https://newsapi.org/register](https://newsapi.org/register).
2. Fill in your name, email, and intended use (e.g. *"Personal development project"*).
3. After registration, your API key is shown on the dashboard at [https://newsapi.org/account](https://newsapi.org/account).

**Free tier (Developer plan):** 100 requests/day. Local news uses the `/everything` endpoint with city-based search.

### 3. Groq

Used by the backend as the LLM for Atlas's reasoning and tool calling.

1. Go to [https://console.groq.com](https://console.groq.com) and sign up.
2. Open [https://console.groq.com/keys](https://console.groq.com/keys).
3. Click **Create API Key**, give it a name, and copy the key.

**Free tier:** generous rate limits on models that support tool calling, which Atlas requires (the project default is `openai/gpt-oss-120b`). See the note under [Environment Variables](#environment-variables) below — Groq's available model list changes, so this default can drift.

---

## Environment Variables

### `mcp-server/.env`

Copy the example file and fill in your keys:

```bash
cp mcp-server/.env.example mcp-server/.env
```

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENWEATHERMAP_API_KEY` | Yes | Your OpenWeatherMap API key |
| `NEWSAPI_KEY` | Yes | Your NewsAPI key |
| `HOST` | No | Bind address (default: `0.0.0.0`) |
| `PORT` | No | Server port (default: `8001`) |
| `REQUEST_TIMEOUT_SECONDS` | No | Upstream API timeout (default: `10`) |

Example:

```env
OPENWEATHERMAP_API_KEY=your_openweathermap_key_here
NEWSAPI_KEY=your_newsapi_key_here
HOST=0.0.0.0
PORT=8001
REQUEST_TIMEOUT_SECONDS=10
```

### `backend/.env`

```bash
cp backend/.env.example backend/.env
```

| Variable | Required | Description |
|----------|----------|-------------|
| `GROQ_API_KEY` | Yes | Your Groq API key |
| `GROQ_MODEL` | No | Groq model ID (default: `openai/gpt-oss-120b`) — must support tool calling |
| `MCP_SERVER_URL` | No | MCP server base URL (default: `http://localhost:8001`) |
| `HOST` | No | Bind address (default: `0.0.0.0`) |
| `PORT` | No | Server port (default: `8000`) |
| `REQUEST_TIMEOUT_SECONDS` | No | MCP tool call timeout (default: `15`) |

> **Note:** Groq periodically retires models — the default above has already changed once this way (the original default, `llama-3.3-70b-versatile`, was decommissioned). If `GROQ_MODEL` starts failing with a 404 / `model_not_found`, check `GET https://api.groq.com/openai/v1/models` (with your `GROQ_API_KEY` as a bearer token) for what's currently available on your account, and set `GROQ_MODEL` to one that supports tool calling.

Example:

```env
GROQ_API_KEY=your_groq_key_here
GROQ_MODEL=openai/gpt-oss-120b
MCP_SERVER_URL=http://localhost:8001
HOST=0.0.0.0
PORT=8000
REQUEST_TIMEOUT_SECONDS=15
```

> **Never commit `.env` files.** They are listed in `.gitignore`. Only commit `.env.example`.

---

## Running the Services

Start services **in this order** — the backend depends on the MCP server, and the frontend depends on the backend.

### Terminal 1 — MCP Server (start first)

```bash
cd mcp-server
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # skip if already configured
uvicorn main:app --reload --port 8001
```

MCP endpoints:

| Endpoint | Description |
|----------|-------------|
| `GET /health` | Health check |
| `GET /weather/current?city=London` | Current weather |
| `GET /weather/forecast?city=London&days=3` | Multi-day forecast (1–5 days) |
| `GET /news/headlines?topic=technology` | Headlines by topic |
| `GET /news/local?city=Berlin` | Local news by city |

### Terminal 2 — Backend (start second)

```bash
cd backend
python3.11 -m venv .venv           # must be 3.11 — see Prerequisites
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # skip if already configured
uvicorn main:app --reload --port 8000
```

Backend endpoints:

| Endpoint | Description |
|----------|-------------|
| `GET /health` | Health check (public) |
| `POST /auth/login` | `{username, password}` → session cookie + `{username, csrf_token}` (public) |
| `POST /auth/logout` | End the session (CSRF token required) |
| `GET /auth/me` | Current user and CSRF token |
| `POST /chat` | Synchronous chat (JSON response; CSRF token required) |
| `POST /chat/stream` | Streaming chat with tool status events (used by frontend; CSRF token required) |
| `POST /approve` | Resolve a pending itinerary proposal — `{proposal_id, decision: "approve"\|"edit"\|"reject", edited_item?}`, streamed like `/chat/stream`; `404` if not yours, `409` if already claimed/decided (CSRF token required) |
| `GET /audit-log` | The caller's most recent itinerary proposals/decisions (capped at 50), most recent first |

All endpoints except `/health` and `/auth/login` need a signed-in user; see [Authentication and approval integrity](#authentication-and-approval-integrity).

### Terminal 3 — Frontend (start last)

```bash
cd frontend
python -m http.server 3000
```

Open **[http://localhost:3000](http://localhost:3000)** in your browser.

Try: *"What's the weather in San Francisco this week?"* — you should see a status message like *"Atlas is checking the forecast..."* followed by a recommendation. Try *"Add a 3-night trip to Lisbon starting April 10"* to see the approval card.

---

## Evaluation

`evals/` is a reproducible evaluation harness. The harness itself changes no application code (the one fix it prompted, to the R3 city comparison in `risk.py`, is documented as a before/after in section 3 of RESULTS.md): it runs the real supervisor node, graph, risk rules and HTTP API against throwaway SQLite databases, with retry/backoff for Groq rate limits (every retry is logged). Definitions, n, how each number is computed, raw per-run records and known limitations are in **[evals/RESULTS.md](evals/RESULTS.md)** and `evals/results/`.

**Status: partial.** The free Groq tier caps this model at 200K tokens/day (8K/minute) and NewsAPI at 100 calls/day, and the full suite needs roughly 1M+ tokens, so the evals are resumable and run in priority order. Measured so far (model `openai/gpt-oss-120b`, all test sets author-written):

| Eval | Result | n |
|---|---|---|
| Supervisor routing, exact route-set match | 120/120 (95% CI 96.9-100%) | 40 queries x 3 runs (only 9 marked hard) |
| Risk rules (`risk.py`) | **After the R3 fix: 15/15 risky flagged, 0/15 clean flagged, precision and recall 1.00 for every rule** (16 rule instances). Before the fix: 14/15 flagged, R3 recall 0.80 (a duplicate trip with a variant city spelling was missed). The fix was made after seeing this result, so the set is no longer a blind test of R3 | 30 proposals |
| `_normalize_date` | 19/20 correct, unchanged. The one miss, year-less `"Feb 29"`, is a documented intentional rejection (see Date handling) and is still scored as a miss against the original expectation | 20 strings |
| Human-in-the-loop integrity, real API + SQLite audit | 20/20 passed, 0 orphan item rows, every decision and edit matched | 8 approve / 6 edit / 6 reject |
| Original single agent vs multi-agent, weather+news queries | single agent covered every part 3/3, multi-agent 3/4; single agent was faster and used fewer tokens. **Inconclusive at this n**, and not evidence the multi-agent graph is better | 3-4 runs each |
| Parallel fan-out vs sequential latency | **not run yet** (quota); no number is claimed | 0/70 |
| LangSmith token/cost/tool-error traces | **not enabled** (no key in the environment); token and tool counts are recorded locally instead | n/a |

```bash
# backend/.venv (Python 3.11) and mcp-server must be running; exact steps in evals/RESULTS.md
backend/.venv/bin/python evals/eval_risk.py
backend/.venv/bin/python evals/eval_routing.py
backend/.venv/bin/python evals/eval_hitl.py
backend/.venv/bin/python evals/report.py     # regenerates evals/results.json and evals/RESULTS.md
```

## Project Structure

```
atlas-ai-agent/
├── README.md
├── .gitignore
├── mcp-server/
│   ├── main.py                 # FastAPI app entry point
│   ├── config.py               # Environment config
│   ├── requirements.txt
│   ├── .env.example
│   ├── routers/
│   │   ├── weather.py          # /weather/current, /weather/forecast
│   │   └── news.py             # /news/headlines, /news/local
│   └── services/
│       ├── openweather.py      # OpenWeatherMap client + geocoding
│       └── newsapi.py          # NewsAPI client
├── backend/
│   ├── main.py                 # FastAPI app: /chat, /chat/stream, /approve, /audit-log
│   ├── agent.py                # Re-exports graph.py's compiled graph as get_agent()
│   ├── graph.py                # LangGraph StateGraph: supervisor, sub-agents, aggregator
│   ├── tools.py                # 5 tools; propose_itinerary_item calls interrupt()
│   ├── db.py                   # SQLite helpers: itinerary_items, audit_log tables
│   ├── risk.py                 # Deterministic (no LLM) itinerary risk assessment
│   ├── prompts.py              # Atlas system prompt (used by the aggregator)
│   ├── status_messages.py      # Tool/node → status text mapping
│   ├── config.py
│   ├── schemas.py               # Adds ApproveRequest, PendingApproval, AuditLogEntry, etc.
│   ├── requirements.txt
│   ├── .env.example
│   ├── atlas.db                 # SQLite DB — created at runtime, gitignored
│   └── .venv/                   # Python 3.11 virtualenv — gitignored
├── frontend/
│   └── index.html              # Chat UI + approval cards + audit log viewer
└── evals/                      # Evaluation harness, raw results, RESULTS.md (see Evaluation)
```

---

## Deployment with Docker Compose

For production, containerize each service and orchestrate them with Docker Compose. The frontend is static and served by nginx, which also reverse-proxies API calls to the backend; the two Python services run as separate containers on an internal network.

`docker-compose.yml` and each service's `Dockerfile`/`nginx.conf` are included in this repo — the excerpts below are for reference, not hypothetical examples.

### Recommended production layout

```
┌─────────────────────────────────────────────────────────────┐
│                     docker-compose network                   │
│                                                              │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐      │
│  │   nginx     │    │   backend   │    │ mcp-server  │      │
│  │  (frontend) │───►│  :8000      │───►│  :8001      │      │
│  │  :80/443    │    │             │    │             │      │
│  └─────────────┘    └─────────────┘    └─────────────┘      │
│        ▲                                                     │
└────────┼─────────────────────────────────────────────────────┘
         │
    Internet / users
```

nginx (`frontend/nginx.conf`) proxies every backend route the frontend calls, not just chat: `/chat/stream` and `/approve` are both SSE (buffering/caching off, `Connection ""`, a long `proxy_read_timeout`, since both stream status events before a final result), while `/chat`, `/audit-log`, `/auth/*`, and `/health` are plain request/response proxies.

### Example `docker-compose.yml`

```yaml
services:
  mcp-server:
    build: ./mcp-server
    env_file: ./mcp-server/.env
    expose:
      - "8001"
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8001/health"]
      interval: 30s
      timeout: 5s
      retries: 3

  backend:
    build: ./backend
    env_file: ./backend/.env
    environment:
      MCP_SERVER_URL: http://mcp-server:8001
    ports:
      - "8000:8000"
    depends_on:
      mcp-server:
        condition: service_healthy
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/health"]
      interval: 30s
      timeout: 5s
      retries: 3

  frontend:
    build: ./frontend
    ports:
      - "80:80"
    depends_on:
      - backend
    restart: unless-stopped
```

### Example Dockerfiles

**`mcp-server/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8001"]
```

**`backend/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**`frontend/Dockerfile`**

```dockerfile
FROM nginx:alpine
COPY index.html /usr/share/nginx/html/index.html
# nginx.conf proxies /chat/stream, /chat, /approve, /audit-log, and /health to backend:8000
COPY nginx.conf /etc/nginx/conf.d/default.conf
```

### Persistent data: `atlas.db` on a named volume

`atlas.db` holds `itinerary_items`, the `audit_log` audit trail, **and** LangGraph's own checkpoint tables for any itinerary proposal currently paused awaiting approval. Its location comes from the `ATLAS_DB_PATH` environment variable (default: `backend/atlas.db`). `docker-compose.yml` sets `ATLAS_DB_PATH=/data/atlas.db` and mounts the `atlas_data` named volume at `/data`, so the data — including pending approvals — survives `docker compose down` / `up --build`. Only `docker compose down -v` deletes it.

Tables are created by the backend's FastAPI lifespan at startup, not at import time.

Remaining limit: this is still single-file SQLite, so do not scale `backend` beyond one replica.

### Production checklist

| Concern | Recommendation |
|---------|----------------|
| **Secrets** | Inject via Docker secrets, a vault, or CI/CD — never bake keys into images |
| **Persistent data** | Done for Compose via the `atlas_data` volume and `ATLAS_DB_PATH` — see "Persistent data" above; back the volume up |
| **CORS** | Off by default (the UI is same-origin behind nginx); list any extra origins in `ATLAS_CORS_ORIGINS` |
| **Cookies** | Set `ATLAS_COOKIE_SECURE=true` once TLS is in front of nginx |
| **Frontend API URL** | Replace hardcoded `http://localhost:8000` in `index.html` with your production backend URL, or proxy API calls through nginx |
| **HTTPS** | Terminate TLS at nginx or a load balancer (e.g. Caddy, Traefik, AWS ALB) |
| **Scaling** | Keep `backend` at one replica while it uses SQLite (move to a server database first); keep `mcp-server` stateless and scale independently |
| **Rate limits** | OpenWeatherMap (1k/day) and NewsAPI (100/day) free tiers are dev-only — upgrade for production traffic |
| **Logging** | Add structured logging and health-check monitoring for all three services |
| **MCP server exposure** | Do **not** expose `mcp-server` publicly — keep it on the internal Docker network; only `backend` should reach it |

### Deploy commands

```bash
# Build and start all services
docker compose up -d --build

# Create a user (prompts for the password)
docker compose exec backend python auth.py create-user alice

# View logs
docker compose logs -f backend

# Tear down
docker compose down
```

---

## Troubleshooting

| Problem | Likely cause | Fix |
|---------|--------------|-----|
| `GROQ_API_KEY is not set` | Missing backend `.env` | Copy `backend/.env.example` → `.env` and add your key |
| `Could not reach the MCP server` | MCP server not running | Start `mcp-server` on port 8001 before the backend |
| OpenWeatherMap 401 | Key not activated yet | Wait up to 2 hours after signup |
| NewsAPI rate limit | Free tier exceeded (100/day) | Wait until reset or upgrade plan |
| Groq `tool_use_failed` | Model tool-call format issue | Ensure `GROQ_MODEL` is set to a model that supports tool calling (default: `openai/gpt-oss-120b`) |
| Groq `model_not_found` (404) | Configured model was decommissioned | Check `GET https://api.groq.com/openai/v1/models` for what's currently available and update `GROQ_MODEL` |
| CORS error in browser | Frontend served from a different origin | Serve it through nginx (same origin), or list its origin in `ATLAS_CORS_ORIGINS` |
| `401` / sign-in form keeps reappearing | No user, or session expired | Create a user with `python auth.py create-user <name>`; sessions expire after `ATLAS_SESSION_TTL_SECONDS` |
| `409` on approve | Proposal already claimed, decided, or still being processed | Expected for repeat/concurrent decisions; to recover an interrupted one, retry the same decision (see "Recovering an interrupted decision") |
| Frontend can't reach backend | Wrong API URL | Confirm `index.html` points to the running backend URL |

---

## License

MIT (or your chosen license — update as needed).
