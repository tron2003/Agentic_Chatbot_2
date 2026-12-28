# Reittiä: an agentic chatbot that picks the route

*Reittiä* is Finnish for "route". It's a LangGraph assistant that sends every message down one of three routes, and remembers you between conversations:

| Route | Used for | What happens |
|---|---|---|
| **Chat** | Explanations, writing, small talk, questions about the conversation | One model call with the conversation and what it knows about you |
| **Documents** | Questions about files in your library | MMR retrieval over pgvector; the answer cites passages like `[1]` |
| **Deep research** | Anything current, look-ups, calculations, research reports | Quick questions go to a tool agent (web search, calculator, spreadsheets, your library, MCP tools). Research requests are planned into sub-questions, searched in parallel and written up as a cited report you can export as a PDF |

While Reittiä works, the timeline shows what it's doing and which sites it found. Sources appear under each answer. In production, the answer text appears after the checks finish.

![Welcome screen](docs/screenshots/welcome-dark.png)

## Features

### Answers
- **Live progress** over Server-Sent Events includes the route decision, steps and sources. Development mode also streams ordinary answers token by token by default.
- **Live activity line**: instead of a loading skeleton, the current step is typed out (the query being searched, the site being read, "Crunching the numbers…", "Writing the report…"), with a stack of badges for the sites found. Finished searches list their results as linked chips in the timeline.
- **Stop, regenerate, copy, export**: regenerate forks the LangGraph checkpoint, so the model never sees the question twice. Conversations export as Markdown.
- **Conversation history**: search, rename, delete, auto-generated titles, grouped by date.

### Approvals and connections
- **Nothing acts without your OK.** Look-ups run on their own. When the agent wants to send, create, delete, write or hand a task to OpenClaw/Hermes, it stops and the chat shows an approval card with exactly what it will send. Approve and the answer carries on in the same message; decline and the agent is told it wasn't done. Sending a new message instead also declines.
- How it works: the agent saves its loop in graph state and the graph pauses in a small `approval` node with LangGraph `interrupt()`; `/api/chat/approve` resumes it with `Command(resume=…)`. Read vs act comes from the MCP server's `readOnlyHint`/`destructiveHint` labels, else the tool's name; anything unclear asks.
- **Connections panel** (sidebar → Connections → Manage): add MCP servers by URL (streamable HTTP or SSE) or as a local command, test them before saving, switch them on and off, reconnect, and set every tool to **Always allow**, **Ask first** or **Off**. Saved in `config/connections.json`, applied without a restart. Secrets are masked in the browser; write them as `${VAR}`.
- The OpenAI-compatible API and the MCP server have nobody to approve, so act tools are declined there with a note to approve them in the app. `TOOL_APPROVALS=off` runs everything without asking.

### Deep research
- Switch on **Deep research** in the composer (one message at a time), or just ask for research, a report, a comparison or an analysis.
- `research_plan` splits the question into up to 4 sub-questions → one `research_worker` per sub-question runs in parallel (LangGraph `Send`) → `research_review` checks for gaps and runs one follow-up round → `research_write` streams a Markdown report with a summary, themed sections, tables and links like `[3](url)`.
- Built to work with small free models: sources are spread evenly across sub-questions and kept to a text budget, an empty report is retried with fewer sources, and structured calls ask for plain JSON first (`utils/structured.py`).
- **Export PDF** under every report: the report's heading as the title, the question, date and model, tables and lists kept, and a linked source list. Unicode fonts (Segoe UI on Windows, DejaVu in Docker), so ₹ and € print correctly.

### Your spreadsheets, calculated exactly
- Every uploaded `.xlsx`, `.xlsm`, `.xls`, `.csv` or `.tsv` becomes a SQL table as well as searchable text. Ask "total refund per party" or "revenue by month" and the agent runs a query instead of estimating.
- Parsing handles real-world exports: title rows above the header, `₹ 1,250.50`, `Rs`, `%`, `(300)` as negative, real dates, and **Total** rows removed so sums aren't doubled.
- Queries run in DuckDB with file and network access turned off: one `SELECT`/`WITH` only, at most 50 rows, and the file used is cited as the source.

### Memory
- **Short-term**: the conversation in each thread (LangGraph checkpointer). Each turn sends the newest messages that fit a token budget, and a **summarise** block folds older messages into a running summary once the thread grows past 6,000 tokens or 24 messages.
- **Long-term**: facts about you (name, role, projects, preferences) kept across conversations in the LangGraph store, in **PostgreSQL** when `DB_URI` is reachable. A **recall** block loads them at the start of every turn; a **remember** block runs after the answer, only when you said something about yourself, and adds, updates or deletes facts. Passwords, keys and card numbers are never stored.
- The **Memory** panel in the sidebar lists, adds and deletes memories; a "Memory updated" pill appears under an answer when something was saved. `LONG_TERM_MEMORY=off` turns it off.

### Documents
- Drag in files or folders: PDF, Word (`.docx`), Excel (`.xlsx`, `.xlsm`, `.xls`), CSV, Markdown, text, JSON and code. Remove documents one at a time; answers cite passages.
- Oversized files are stopped before upload with the reason shown. In development, Reittiä starts Ollama for embeddings if it's installed but not running.
- Files index in the background with progress on each file chip ("Indexing 48/120 passages · 41%"). Embedding calls have time limits, so a slow model ends in a clear error instead of an endless spinner, and the embedding model stays loaded between uploads (`OLLAMA_KEEP_ALIVE`).
- Follow-up questions are rewritten into standalone search queries ("how long is it kept there?" → "how long are dead-letter messages kept"), and a small CPU reranker (FlashRank) picks the best passages from the candidates.
- `python evals/run_eval.py` measures retrieval and answers: Hit@k/MRR with and without rewriting and reranking, plus an LLM judge for faithfulness and correctness, checked against your own labels ([evals/README.md](evals/README.md)).

### Models and search
- **Model picker**: click the model name in the sidebar to choose a provider and model from live lists (OpenRouter with free models first, installed Ollama models, OpenAI, Anthropic, any OpenAI-compatible server). Models that can't call tools are marked. The choice applies on the next message, with an optional separate model for routing, titles and summaries.
- **Providers**: Claude, OpenAI, OpenRouter, Ollama, any OpenAI-compatible server, plus a `demo` model that needs no key.
- **Web search**: Tavily when `TAVILY_API_KEY` is set, otherwise DuckDuckGo (no key needed); Tavily failures also fall back to DuckDuckGo.
- **Identity guardrail**: whatever model answers, the assistant introduces itself as Reittiä (`APP_NAME`) and names the model in use; free models that call themselves something else ("I'm Particle-1, created by Particle AI") are corrected before the answer is shown or saved. With `openrouter/free`, each answer shows the free model that wrote it.
- **Routing**: the router model decides, with a plain one-word retry and a keyword fallback when the model is rate-limited. Explicit research requests always go to Deep research, and calculations about your spreadsheets always go to the tool agent.

### Platform
- **Optional integrations** (off by default): delegate tasks to **OpenClaw**, Hermes or any OpenAI-compatible agent; let those apps use Reittiä as their model through an OpenAI-compatible `/v1` API; signed webhooks (OpenClaw hooks, n8n, Zapier); Reittiä as an **MCP server** for Claude Desktop, Cursor and other MCP clients. See [docs/integrations.md](docs/integrations.md).
- **Accounts**: a public landing page and a sign-in page; email and password sign-up with email confirmation and password reset. Each user has their own private chats, files, projects and memory, and nobody can open anyone else's. The first account is the admin: it takes over everything made before accounts were switched on, and only it can change the model and connections. On by default in production (`AUTH_ENABLED`), off in development, where everything belongs to one local user as before.
- **Production basics**: optional API-key auth, per-client rate limiting, request IDs in every log line and error, JSON logs, `/health` + `/ready` probes, upload size and type limits, sandboxed file tools, and graceful fallback to in-memory storage when Postgres, Ollama, MCP or a provider is missing in development.
- **Live config reload**: saving `.env` or `config/config.yaml` takes effect on the next request, no restart needed.
- **Home**: a quiet overview of your own work: a greeting with your name from memory, the local time, your recent chats with the route each one took, what Reittiä knows about you, your library and your connections. Suggestions come from your files and sheets.
- **Answers** start with their route's mark and the reason it was chosen, with maths rendered by KaTeX (`\[ … \]`, `\( … \)`, `$$ … $$`; single `$` stays text, so prices are safe).
- **UI**: a calm, Japanese-inspired design with two themes: **Washi** by day (warm paper, sumi ink, a vermilion accent, an ensō logo and a 承 seal on approvals) and **Tsukimi** by night (deep indigo, moonlight and a lantern-amber accent). The theme follows your system or can be fixed to day or night. Zen Kaku Gothic New for text and Shippori Mincho for headings, self-hosted. Slow, quiet motion (no parallax or flashing), keyboard shortcuts (`Ctrl K` new chat, `/` focus, `Esc` stop), responsive down to phone width, and reduced-motion support for every animation.

## How a message flows

```mermaid
flowchart LR
    S([message]) --> recall
    recall --> router
    router -->|Chat| chat
    router -->|Documents| rag
    router -->|Deep research| plan[research_plan]
    plan -->|quick look-up or spreadsheet| agent[tool agent]
    plan -->|research| workers[research_worker × N]
    workers --> review[research_review]
    review -->|gaps| workers
    review --> write[research_write]
    chat & rag & agent & write --> remember & summarize
    remember & summarize --> E([done])
```

`remember` and `summarize` run in parallel after every answer. More detail is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start (local)

Requirements: Python 3.11+, Node 20.11+. Postgres and Ollama are optional.

```bash
# 1. Backend
python -m venv .venv
.venv\Scripts\activate            # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env
#    edit .env: set a provider key (ANTHROPIC_API_KEY, OPENROUTER_API_KEY, ...)
#    or LLM_PROVIDER=demo to try it without a key
python run.py                     # http://localhost:8001  (API docs at /docs)

# 2. Frontend (second terminal)
cd frontend
npm install
npm run dev                       # http://localhost:3000, proxies /api to :8001
```

You can also pick the model in the UI afterwards; the choice is saved to `config/model_selection.json` (git-ignored) and overrides `LLM_PROVIDER` until you change that setting: the last change wins.

Without `DB_URI`, conversations, both memories and documents live in memory and reset on restart. Point `DB_URI` at Postgres with pgvector to keep them:

```bash
docker compose up -d db           # just the database, from docker-compose.yml
# .env: DB_URI=postgresql://chatbot:change-me@localhost:5432/chatbot
```

For the document library you need an embedding model: `ollama pull qwen3-embedding:0.6b` (default), or set `EMBEDDING_PROVIDER=openai`. Changing the embedding model later means re-adding your documents.

### Check that everything works

```bash
python run.py --check          # Docker, Postgres, models, Ollama, reranker, web search… with a fix for each problem
python run.py --check --deep   # also calls each model once
```

The server prints the same table in its terminal a few seconds after it starts.

## Run everything in Docker

```bash
cp .env.example .env              # add your keys
docker compose up -d --build      # Postgres + app; UI and API on http://localhost:8001
```

The image builds the React app and FastAPI serves it, so one container and one port cover both. For Ollama on the host machine, set `OLLAMA_BASE_URL=http://host.docker.internal:11434`.

## Integrations (optional)

Turn any of these on in `.env`. They're configured in `config/integrations.yaml`, and the full setup, including OpenClaw config snippets, is in [docs/integrations.md](docs/integrations.md).

| Want to… | Set |
|---|---|
| Have Reittiä ask your OpenClaw assistant to do things (message people, set reminders) | `OPENCLAW_ENABLED=true`, `OPENCLAW_URL`, `OPENCLAW_GATEWAY_TOKEN` |
| Hand tasks to Hermes Agent | `HERMES_ENABLED=true`, `HERMES_URL`, `HERMES_API_KEY` |
| Use Reittiä as the model inside OpenClaw, Hermes, Open WebUI or any OpenAI SDK | `ENABLE_OPENAI_API=true`, `OPENAI_API_KEYS` |
| Get OpenClaw (or n8n/Zapier) notified about answers and new documents | `OPENCLAW_HOOKS_ENABLED=true` / `WEBHOOK_ENABLED=true` |
| Use Reittiä from Claude Desktop, Cursor or other MCP clients | `ENABLE_MCP_SERVER=true`, `MCP_SERVER_API_KEYS` |

For compatibility with apps already connected, the `X-Junction-*` webhook headers, the `junction` model id of the OpenAI-compatible API and the `junction.*` browser storage keys keep their old names.

## Deploy to Render

`render.yaml` is a Blueprint for one Docker web service on Render's **free** plan (0.1 CPU, 512 MB, sleeps after 15 idle minutes). The data lives outside Render: Postgres + pgvector on **Neon**, uploaded files in a private **Supabase** bucket, email through **Brevo**. Create those first, in the same region as the service (Singapore in the Blueprint; Render's region can't be changed later).

1. In Render choose **New > Blueprint** and select the repo.
2. Fill in the values it asks for: `DB_URI` (Neon's **pooled** connection string), `OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`, `USER_KEYS_SECRET` (generate with `python -c "import secrets; print(secrets.token_urlsafe(48))"` and keep a copy), `SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `BREVO_API_KEY`, `EMAIL_FROM`, `CONTACT_EMAIL`, and optionally `TAVILY_API_KEY`.
3. After the first deploy, set `PUBLIC_URL` and `ALLOWED_ORIGINS` to the service's `onrender.com` address and sign up: the first account becomes the admin.

Render deploys `main` only after the GitHub Actions checks pass (`autoDeployTrigger: checksPass`). `tests/test_render_blueprint.py` checks that every variable in the Blueprint is one the app reads.

## Configuration

Secrets and deployment settings go in `.env` (documented in `.env.example`). Model and pipeline tuning goes in `config/config.yaml`, which can reference env vars as `${VAR}` or `${VAR:-default}`. Both are re-read when saved.

| Setting | Where | Default |
|---|---|---|
| App name | `APP_NAME` | `Reittiä` |
| Model provider and names | `LLM_PROVIDER`, `CLAUDE_MODEL`, `config.yaml > llm`, or the model picker | `claude`, `claude-sonnet-5-5` |
| Router/title/summary model | `ROUTER_PROVIDER`, `CLAUDE_ROUTER_MODEL`, or the model picker | the answer model |
| Web search | `WEB_SEARCH_PROVIDER` (`auto`, `tavily`, `duckduckgo`, `off`) | `auto` |
| Embeddings | `EMBEDDING_PROVIDER`, `OLLAMA_EMBED_MODEL`, `OLLAMA_AUTOSTART` | `ollama`, `qwen3-embedding:0.6b`, on (development only) |
| Retrieval | `config.yaml > rag` (`k`, `fetch_k`, chunking, optional rerank) | k=6, MMR |
| Tool agent | `config.yaml > agent` | 8 iterations, 45 s per tool |
| Deep research | `config.yaml > research` | 4 sub-questions, 2 rounds, 12 report sources |
| Short-term memory | `config.yaml > memory` | 3,000-token window, summarise after 6,000 tokens or 24 messages |
| Long-term memory | `LONG_TERM_MEMORY`, `MEMORY_USER_ID`, `config.yaml > memory` | on, `local`, 200 memories |
| Tracing (LangSmith, one trace per turn, secrets and emails removed) | `TRACING=langsmith`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `TRACE_SAMPLE_RATE`, `TRACE_HIDE_CONTENT` | off, `reittia`, every turn, text sent |
| Uploads | `MAX_UPLOAD_MB` | 25 MB per file |
| MCP servers | `config/mcp_servers.yaml`, `ENABLE_MCP`, or the Connections panel (`config/connections.json`) | filesystem, GitHub (if `GITHUB_TOKEN`) |
| Approvals | `TOOL_APPROVALS` (`ask`, `off`), `config.yaml > approvals`, per tool in the Connections panel | ask before act tools |
| Local servers from the UI | `ALLOW_UI_STDIO` | allowed in development, off in production |

## API

Interactive docs at `/docs` (development) or `/api/docs` (production).

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/chat/stream` | Stream an answer (SSE). Body: `{message, conversation_id?, attachments?, mode?}` (`mode`: `auto` or `deep_research`), or `{conversation_id, regenerate: true}` |
| POST | `/api/chat` | Same, as one JSON response |
| POST | `/api/chat/approve` | Approve or decline a paused answer's actions and stream the rest (SSE). Body: `{conversation_id, message_id, decisions: {call_id: "approve" \| "decline"}, always_allow?: ["server/tool"]}` |
| GET / POST | `/api/connections`, `/api/connections/test` | MCP servers with their tools and settings; try a server without saving |
| POST / PUT / PATCH / DELETE | `/api/connections`, `/api/connections/{name}` | Add, edit, switch on/off, remove a server (servers from `mcp_servers.yaml` can only be switched) |
| POST | `/api/connections/{name}/reconnect` | Connect again |
| PUT | `/api/connections/tools` | `{key: "server/tool", setting: "auto" \| "ask" \| "off" \| null}` |
| GET | `/api/conversations?q=` | List or search conversations |
| GET / PATCH / DELETE | `/api/conversations/{id}` | Open, rename, delete |
| GET | `/api/conversations/{id}/export` | Download as Markdown |
| GET | `/api/conversations/{id}/messages/{message_id}/pdf` | Download one answer (a Deep research report) as a PDF |
| POST / GET | `/api/documents` | Upload files (multipart `files`), list library |
| DELETE | `/api/documents/{id}` | Remove one document, its vectors and its spreadsheet table |
| GET / PUT / DELETE | `/api/models` | List providers and models, save a choice, reset to `.env` |
| GET / POST / DELETE | `/api/memory`, `/api/memory/{id}` | List, add and delete long-term memories (`DELETE /api/memory?confirm=true` forgets all) |
| GET | `/api/meta`, `/health`, `/ready` | Capabilities (model, web search, memory, Deep research), liveness, readiness |
| GET | `/api/integrations?refresh=` | Integration status (re-checks external agents) |
| GET / POST | `/v1/models`, `/v1/chat/completions` | OpenAI-compatible API (when `ENABLE_OPENAI_API=true`) |
| POST | `/mcp` | MCP server, streamable HTTP (when `ENABLE_MCP_SERVER=true`) |

In production, web chat holds model text until the answer checks finish. Progress events still stream. Set `HOLD_ANSWER_DRAFTS=true` to use this behavior in development. Setting it to `false` allows early text for ordinary questions, so users may see a draft that is later replaced. Recognized requests for private instructions or model identity always wait for checks. The OpenAI-compatible API always returns the final text.

`POST /chat` and `/chat/stream` with `thread_id` still work for older scripts. SSE events: `route`, `step` (updated by id, with the `items` a search found), `token`, `draft_reset`, `sources`, `approval_required`, `answer` and `done`; details in [ARCHITECTURE.md](ARCHITECTURE.md#streaming-protocol).

## Project layout

```
backend_api.py                 ASGI entry point (uvicorn backend_api:app)
run.py                         dev/prod launcher
config/                        config.yaml (models, RAG, agent, research, memory), mcp_servers.yaml, integrations.yaml
src/agentic_chatbot/
  api/                         FastAPI app, routes (chat, history, documents, models, memory, connections, system), auth + rate limit
  pipelines/chatbot_pipeline   LangGraph graph + streaming adapter
  nodes/                       router, chat, rag, agent + approval, research (plan/worker/review/write), memory (recall/remember), summarizer
  services/                    chat turns, conversation store, knowledge base, long-term memory, spreadsheets, report PDF,
                               tool policy (read vs act), connections
  integrations/                optional: external agents, OpenAI-compatible API, webhooks, MCP server
  components/                  LLM, embeddings, vector store, checkpointer + store, Ollama autostart, demo model
  tools/                       web search, calculator, date/time, library search, spreadsheet SQL, read_pdf, MCP
  prompts/                     prompt builders (dates and memories injected per request)
  utils/                       document loaders, context window, structured output
frontend/                      React 19 + Vite + Tailwind 4 + Motion
tests/                         pytest suite (runs on the demo model, no keys, no network)
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest                         # 175 tests: SSE protocol, routes, routing, regenerate, RAG, memory, Deep research,
                               # spreadsheets and SQL safety, PDF export, model picker, web search, config reload,
                               # database fallback, auth, limits, integrations (incl. a live MCP client),
                               # approvals (pause, approve, decline, drop, always allow), the connections API,
                               # upload jobs and time limits, query rewriting, reranking and the eval harness
ruff check src tests
cd frontend && npm test && npm run build   # 49 UI tests, type check, production build
```

Tests never go online, start Ollama, or touch your saved model choice. CI (`.github/workflows/ci.yml`) runs all three plus a Docker build.
