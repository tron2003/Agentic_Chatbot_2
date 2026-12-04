# Changelog

## Unreleased: accounts, sign-in page and landing page (2026-12-04)

### Added: accounts (Phase 1 of the production plan)
- **Sign-up and sign-in** with email and password (`/api/auth/signup`, `login`, `logout`, `me`, `config`).
  - New accounts confirm their email before they can sign in (`AUTH_REQUIRE_EMAIL_VERIFICATION`).
  - "Forgot password" sends a reset link. Resetting signs out every other session.
  - Links work once: confirm-email for 24 hours, reset for 1 hour.
- **Sign-up is open to anyone** (`AUTH_SIGNUP_OPEN=false` makes it first-account-only).
- **When it's on:** by default in production, off in development (`AUTH_ENABLED`). With accounts off, everything works as before for one local user.
- **Security:**
  - Passwords are hashed with scrypt (standard library, no new dependency).
  - Sessions are random tokens in an httpOnly, SameSite=Lax cookie, stored only as a SHA-256 hash, and expire after `AUTH_SESSION_DAYS` (30) without use.
  - Sign-in, sign-up and reset are limited to `AUTH_RATE_LIMIT_PER_MINUTE` (10) attempts per IP.
  - A wrong password and an unknown email get the same answer in about the same time, and signing up with a taken address doesn't reveal it.
  - Cookie requests that change something must come from this site.
- **Email:** sent over SMTP when `SMTP_HOST` is set; without it, the links are written to the server log for development. Production refuses sign-ups until email works.
- **Each user's data is private:**
  - Conversations, messages, documents, projects, upload jobs and long-term memories have an owner, and every query filters by it.
  - Another user's conversation, project, document, passage, upload job or memory answers 404. "Delete all" deletes only your own.
  - A new chat can't reuse another user's conversation id.
  - Document search, the router's document list and the knowledge-base cache only see your files.
- **Admin:** the first account is the admin and takes over the chats, files, projects and memories made before accounts were switched on. Only the admin can change the model, MCP connections and service status.
- **API keys** (`API_KEYS`, the OpenAI-compatible API, the MCP server) act as the admin. With accounts on, `/v1` and `/mcp` refuse requests until they have a key, so they can't be used to read the admin's data.
- **Postgres migrations:** an `owner_id` column on conversations, documents and projects (existing rows become `local` until the first account claims them), plus `chatbot_users`, `chatbot_sessions` and `chatbot_auth_tokens`. All added at startup, as before.

### Added: landing page and sign-in page
- `/` for signed-out visitors is the "Ensō" landing page from the design canvas: the three routes, the approval card and the features, in Washi by day and Tsukimi by night.
- `/signin`, `/signup`, `/forgot`, `/verify` and `/reset` are the "Engawa" sign-in page: a moonlit panel with the three routes beside the form. On phones the panel shrinks to a header.
- The sidebar shows who is signed in and a Sign out button. The model picker is admin-only. Home greets new accounts by the name they signed up with.
- A session that ends while you're using the app (expired, or signed out elsewhere) takes you back to sign-in.

### Tests
- `tests/test_accounts.py` (14):
  - Sign-up, confirmation, sign-in, the cookie flags, wrong password vs unknown email, rules, reset, rate limit, closed sign-up, claiming old data, cross-site writes, admin-only settings, API keys.
  - An isolation test: user B tries every one of user A's resources.
  - Passes on the in-memory store and on Postgres 16 (`TEST_PG_URI`).
- pytest 228 passed, vitest 51 passed.

## Unreleased: identity guardrail (2026-12-04)

### Fixed: free models introduced themselves as someone else
- Asked "what llm model are you?", an answer from `openrouter/free` said "I'm Particle-1, a large language model created and trained by Particle AI." No prompt told the model who it was, so it used the identity it was trained with, and `openrouter/free` picks a different free model for every message.
- `services/identity_guard.py`:
  - **Prompt:** the system prompt of every route (chat, documents, tool agent) gets an "About you" section: the assistant's name (`APP_NAME`), the model writing its answers in plain words (for `openrouter/free`: OpenRouter's Free Models Router, which picks a free model at random for each message), and what to say when asked. Optional `ASSISTANT_MADE_BY` answers "who made you?".
  - **Check:** every final answer (chat, documents, tool agent, Deep research) is checked for first-person claims to be another assistant or model ("I'm Particle-1, a language model…", "I am ChatGPT", "My name is Aria"), or to be made by a company that isn't behind the model in use ("I was trained by Particle AI"). That sentence is replaced with the facts and the rest of the answer is kept. "As an AI developed by X," becomes "As Reittiä,". True statements stay ("trained by OpenAI" from gpt-oss, "developed by Anthropic" from Claude).
  - **Left alone:** text in code, quotes and block quotes; stories, poems and role-play the user asked for; names the user brought up themselves ("pretend you're Claude"). The exception is when the user is asking about the assistant itself.
- Questions about the assistant ("what model are you?", "who made you", "are you ChatGPT?") are answered without streaming, so a wrong claim never appears, even briefly. Other answers stream as before. If the check corrects one, the streamed text is replaced (`draft_reset`, then the corrected text).
- The corrected text is what's saved and what later turns see, so a wrong name doesn't carry into the rest of the chat.
- With a router model (`openrouter/free`, `openrouter/auto`), the model that wrote each answer is saved as `served_model`, and the UI shows "10 s with nvidia/nemotron-3.5-lightning:free via openrouter/free".

### Tests
- `tests/test_identity_guard.py` (38): question detection, replacement, what's left alone, the prompt section in every route, and end to end with a streaming model that calls itself Particle-1 (never shown for an identity question; replaced at the end otherwise). pytest 214 passed, vitest 50 passed.

## Unreleased: calm Japanese UI (2026-12-04)

### Changed: new look with a day theme (Washi) and a night theme (Tsukimi)
- Day is **Washi**: warm paper (`#f4efe4`) with a faint fibre texture, sumi ink text, a vermilion accent (`#b5432f`), pill-shaped controls, an ensō logo and brush-stroke route marks. Approval cards carry a red 承 ("approve") seal.
- Night is **Tsukimi**: deep indigo (`#111724`), cream text, a lantern-amber accent (`#e0a458`), soft moonlight in the corner, a faint wave pattern behind the sidebar, crescent route marks and a lantern on approval cards that glows slowly.
- The theme button cycles follows-your-system → day → night. "System" now tracks the OS setting live, and the page paints in the right theme before React loads, so there's no flash. The saved choice keeps its old key (`junction.theme`).
- Route colours per theme: Chat ai-iro blue, Documents kincha gold, Deep research matcha green by day; softer moonlit versions by night.
- Fonts are self-hosted with @fontsource: Zen Kaku Gothic New for text (with Japanese glyphs), Shippori Mincho for day headings and Shippori Mincho B1 for night headings (Latin only; Japanese heading glyphs fall back to the text font). Overpass and Overpass Mono are removed; code uses the system monospace font. The production build is 14 MB, most of it font slices the browser downloads only when a page needs them.
- Calmer motion: the parallax backdrop, glass panels, shimmer text, hazard stripes and pulsing signals are gone. Running steps breathe slowly, panels fade and slide on a gentle curve instead of springs, and live activity types a little slower. Reduced-motion settings still turn all of it off.
- Layout: a 272 px sidebar, a transparent top bar with "Project ／ Chat title", answers headed by their route mark, label and reason (no vertical line), a 17 px reading size with a 1.85 line height, and a footer reminding that answers can be wrong.
- Every feature works as before: chats, projects, the library and uploads, memory, connections, model picker, approvals, deep research, sources, export to PDF, typing speed, keyboard shortcuts and the phone layout.
- Removed `components/Backdrop.tsx` and `hooks/parallax.tsx`; added `components/ui/Marks.tsx` (logo, route mark, approval sign, night sky).

### Tests
- `tsc --noEmit` clean, vitest 49 passed, `vite build` OK. No backend changes.

## Unreleased: Phase 0 (2026-12-03)

### Fixed: questions about names in your documents went to chat
- The baseline eval found it: "What is the maximum Kestrel message size?" was routed to Chat and answered about ASP.NET's Kestrel web server, although `kestrel-handbook.md` was in the library. The router only saw file names.
- `services/doc_keywords.py`: when a file is indexed, up to 20 distinctive terms are kept with it: names capitalised in the middle of sentences more often than written in lowercase and not common English words (Kestrel, Ledgerline, Bayes, Redis; words with inner capitals like MuRAG and NoSQL always count), acronyms that aren't generic or common words in capitals (GATE, REALM; not PDF, API, GET, POST, PRIVATE), codes (KQ-429), and file-name words that appear as names in the text. "Common" comes from `data/common_words_en.txt`: 14,823 English words with a Zipf frequency of 3.5 or more, generated once from wordfreq (`scripts/build_common_words.py`; no new runtime dependency). Tried on your real library: the application form no longer gets "City, Name, Year, Form…", the system-design primer no longer gets "Learn, Fix, Review, GET, POST".
- The router prompt lists them next to each file ("kestrel-handbook.md (mentions Kestrel, KQ-413…)") with a rule and an example. After the model decides, `apply_document_intent` moves a *chat* decision to *documents* when the question names one of the terms (never overrides *agent*). The keyword fallback used when the router model is unavailable checks them too.
- New columns `chatbot_documents.keywords` and `keywords_version` (added on startup). Documents indexed earlier, or under older rules, get their keywords again in the background at startup, from their stored passages (`KnowledgeBase.backfill_keywords`). `GET /api/documents` returns them.
- Eval dataset: two routing cases, "What is Ledgerline?" (documents) and "What is the capital of France?" (chat).

### Fixed: chat history silently in memory when not using --reload on Windows
- Found during the live check: `python run.py --env staging` (or `production`) on Windows logged "Psycopg cannot use the 'ProactorEventLoop'", and the chat store, conversation memory and long-term memory fell back to in-memory storage. uvicorn only picks the selector event loop when it runs a reload subprocess; `run.py` now asks for `asyncio:SelectorEventLoop` on Windows. Linux (Docker, Kubernetes) was never affected.
- The health check's API-server line now fails when `DB_URI` is set but the running server reports chats in memory.

### Tests
- `tests/test_doc_routing.py` (6), one more health-check test. pytest 175 passed.

## Unreleased (2026-12-03)

### Fixed: uploads stuck on "uploading"
- Every embedding call now has a time limit (`components/embedding_runtime.py`): `embeddings.timeout_seconds` (60) per batch or search once the model is loaded, `load_timeout_seconds` (180) while Ollama may still be loading it. A timeout ends in a clear error ("didn't answer within 60 s… close a few apps") instead of an endless spinner. The Ollama HTTP client has a matching timeout, so stuck requests don't hold a thread.
- Passages are embedded in batches (`embeddings.batch_size`, 16). If a batch fails, the passages already added are removed again, so a failed upload leaves nothing half-indexed.
- `embeddings.ollama.keep_alive` (`30m`, `OLLAMA_KEEP_ALIVE`) keeps the embedding model loaded between calls instead of Ollama's 5 minutes, and `warmup` (on) loads it in the background at startup, so the first upload or question no longer waits ~80 s.
- New `POST /api/documents/jobs`: files are saved, the request answers at once with one job per file, and indexing runs in the background (one file at a time). `GET /api/documents/jobs?ids=…` reports `status` (queued, parsing, embedding, saving, done, error), `done`/`total` passages and `percent`. `POST /api/documents` still indexes before answering, for scripts.
- The composer's file chips show the stage and percentage with a progress bar; the library panel shows "2 of 5 files · 40%". The browser gives up on sending after 60 s + 15 s per MB, on a job with no progress for 5 minutes, and on jobs the server forgot after a restart, each with a message saying why.

### Added: query rewriting for follow-ups
- `services/query_rewriter.py`: before searching, the routing model rewrites a follow-up ("how long is it kept there?") into a standalone query using the recent conversation. The first message of a chat skips it; a failure or timeout (`rag.rewrite_timeout_seconds`, 15) uses the question as typed. `rag.rewrite_query` / `RAG_REWRITE_QUERY` switches it off.
- Both the rewritten and the original question are searched and their candidates merged, so a rewrite that drifts can't lose the passages the original would have found. The timeline shows "Searched for: …".

### Added: reranker that runs on the CPU
- `components/reranker.py` gains a FlashRank backend (`rag.rerank_backend: flashrank`, the default): ONNX, no PyTorch. `ms-marco-MiniLM-L-12-v2` (~34 MB) by default, `ms-marco-TinyBERT-L-2-v2` (~4 MB) for the fastest option. The model downloads once into `workspace/models/flashrank`. `cross-encoder` keeps the sentence-transformers option.
- Reranking is on by default (`RAG_RERANK`): vector search returns `rag.rerank_candidates` (20), the reranker keeps the best `k`. If FlashRank isn't installed or the model can't load, it's skipped with one warning; a rerank error keeps the vector order.
- `/api/meta` reports the embedding model's state, the reranker and whether rewriting is on.

### Added: eval harness with an LLM judge (`evals/`, see evals/README.md)
- `python evals/run_eval.py` runs a dataset against the running server inside its own "Eval: <name>" project.
- Retrieval: Hit@k, Recall@k, MRR and nDCG@k against gold quotes, for baseline, +rewrite, +rerank and both, split into follow-up and standalone questions.
- Answers: route accuracy, required facts, citation validity and precision, declining unanswerable questions; plus an LLM judge for faithfulness (claim by claim), correctness against a reference answer, relevance and abstention, with `--judge-runs` to measure the judge's stability.
- `python evals/agreement.py` writes a blind labelling sheet and scores the judge against your labels (agreement, Cohen's kappa, disagreements).
- Sample dataset: 22 questions over two made-up service handbooks (follow-ups, distractors, a cross-document question, unanswerable questions).
- New endpoints used by the harness: `POST /api/documents/search` (the document-Q&A retrieval, with `rewrite`/`rerank` switches) and `GET /api/documents/{doc_id}/passages/{chunk}`. Document sources now carry `doc_id` and `chunk`.

### Added: health check in the terminal
- `python run.py --check` checks every service the backend needs and prints a table with a fix for each problem: Docker and the Postgres container, Postgres (version, pgvector, chat count), the answer and routing models (key, server, installed model), Ollama and the embedding model (installed, loaded), the reranker (installed, model downloaded), web search, the workspace folder, MCP servers, external agents and the API server. Each check has its own time limit; the exit code is 1 when a required service is down.
- `--deep` also calls each model once (one-word LLM reply, one embedding, one rerank) and reports the time.
- The server prints the quick check in its terminal shortly after starting (`HEALTHCHECK_ON_START=false` turns it off). `GET /api/health/services` (`?deep=true`) returns it as JSON, with 503 when a required service is down.
- Plain-ASCII marks in consoles that can't print ✓/✗, no colours when output isn't a terminal or `NO_COLOR` is set.

### Fixed
- `embeddings.ollama.keep_alive: 30m` made the Ollama embedding client fail to build (it takes whole seconds); the value is now converted ("30m" → 1800, "-1" → keep loaded). Found by `run.py --check --deep`.

### Tests
- `tests/test_healthcheck.py` (7), `tests/test_retrieval_quality.py` (16) and `tests/test_evals.py` (11); frontend `uploads.test.ts` (5). pytest 168 passed, vitest 49, tsc, ruff and the build clean.

## 2.6.0 (branch feature/connector-hub, 2026-11-27)

### Added: Projects
- A project is a workspace with its own chats, files and instructions (`chatbot_projects` table; `project_id` added to conversations and documents, existing rows stay outside projects).
- `core/scope.py`: each chat turn sets its project scope once in a context variable. The router, document search (a `doc_id` filter on PGVector or the in-memory store), the agent's knowledge-base tool, spreadsheet SQL and every prompt read it, so a project chat sees only that project's files and follows its instructions, and chats outside projects never see a project's files. Long-term memory stays shared.
- API: `/api/projects` (list with chat and file counts, create, get, rename or change instructions, delete with `?confirm=true`, which removes the project's chats, their threads and its documents). `project_id` on `POST /api/chat/stream` starts a chat in a project (a conversation never changes project); `project_id` form field on uploads; `?project=<id>|none` filters on `/api/conversations` and `/api/documents`.
- UI: Projects in the sidebar (project chats live on their project's page), a project page with editable name, instructions, files and chats, a breadcrumb back to the project from its chats, project tags on the home board, and the library and attachments scoped to the current project.

### Fixed
- `config/connections.json` could be read back stale right after a save on Windows (two writes in the same file-time tick); a save now clears the cache.

### Tests
- `tests/test_projects.py` (6): counts and renaming, chats and documents kept apart, an empty project not routing to documents, instructions in prompts, spreadsheets scoped to the project, unknown project and cascading delete. pytest 134 passed (also on the Windows dev machine), vitest 44, tsc, ruff and the build clean.

## 2.5.0 (branch feature/connector-hub, 2026-11-27)

### Added: approval before actions
- `services/tool_policy.py` sorts every tool into **read** (look-ups) or **act** (send, create, delete, write, `ask_<agent>`). MCP tools use the server's `readOnlyHint` / `destructiveHint`; otherwise the name decides, and anything unclear counts as an action.
- When the agent asks for an act tool, read tools from the same turn still run, the agent saves its loop in state (`agent_scratch`, `agent_round`, `agent_sources`, `pending_actions`), and the graph pauses in a new `approval` node with `interrupt()`. The pause lives in its own small node because LangGraph re-runs the interrupted node on resume, which would have repeated the model call and the finished tools.
- New SSE event `approval_required`; the paused answer is stored with `metadata.pending_approval`. `POST /api/chat/approve` resumes with `Command(resume=…)` and streams the rest into the same message; `metadata.approvals` records each decision. "Don't ask again" saves the tool as Always allow.
- A new message on a paused chat declines the action (the stored message is marked "Not approved"), and the new turn clears the saved loop.
- Runs with nobody to approve (OpenAI-compatible API, MCP server `ask`) decline act tools with a note to approve them in the app. `TOOL_APPROVALS=off` / `approvals.mode: off` runs everything.
- The router now sends any message that names one of the agent's tools ("use write_file to …") to the agent.

### Added: Connections panel
- `mcp_manager` keeps tools per server and can connect, reload and remove one server while the app runs; each tool is tagged with its server.
- `config/connections.json` (git-ignored, `CONNECTIONS_PATH`) holds servers added in the app, on/off for servers from `mcp_servers.yaml`, and per-tool settings (`auto`, `ask`, `off`; tools set to Off are hidden from the agent).
- `/api/connections`: list, test, add, edit, switch, remove, reconnect, and `PUT /api/connections/tools`. Header and env values are masked in responses and kept when sent back masked. Local (stdio) servers can be added from the app only in development or with `ALLOW_UI_STDIO=true`; commands with shell characters are refused.
- MCP servers appear in the sidebar's Connections list and `/api/meta`.

### Changed: the UI
- **Home** is now a departures board of your own work: greeting with your name (from long-term memory) and the local time, the composer with suggestions from your files and sheets, recent chats with the route each one took (`last_route` added to the conversation list), and a side column with what Reittiä knows about you, your library and your connections.
- **Answers** hang off their route's line (a station ring and a coloured rail), with larger, higher-contrast text; your messages are solid bubbles. Action buttons are visible without hovering.
- **Approval card** with a hazard-striped edge in a new signal colour used only for approvals; timeline stops gain waiting and declined states; the live line says "Waiting for your approval…".
- **Connections panel** slides over the chat: servers as lines coloured by status, tools with Reads/Acts badges and Always allow / Ask first / Off, an add/edit form with Test connection.
- Maths renders with KaTeX: `\[ … \]` and `\( … \)` are rewritten to `$$ … $$`; single `$` stays text so prices aren't mangled. New dependencies: katex, remark-math, rehype-katex.
- The backdrop's transit lines are gone and its glows dimmed, so nothing runs through the text.

### Tests
- `tests/test_approvals_and_connections.py` (26) plus updated integration and routing tests: pytest 128 passed. Frontend: 44 passed (approval mapping, names from memory, maths, waiting activity). tsc, ruff and the build are clean.
- Live check (liquid/lfm-3-1.7b:free): "Use the write_file tool to create hello.txt…" paused at the approval card; Approve wrote `workspace/hello.txt` and the answer continued in the same message.

## 2.1.0

### Added: optional integrations (all off by default, `config/integrations.yaml`)
- **External agents**: each configured OpenAI-compatible agent becomes an `ask_<name>` tool for the Research route, with ready presets for **OpenClaw** (gateway `/v1/chat/completions`, one OpenClaw session per Junction conversation) and **Hermes Agent**. The router and timeline know about them, and failures show as a red timeline stop instead of breaking the answer.
- **OpenAI-compatible API** (`/v1/models`, `/v1/chat/completions`, JSON and streaming) so OpenClaw, Hermes, Open WebUI, LibreChat or any OpenAI SDK can use Junction as their model. Stateless by default; with `user`, conversations are kept and appear in the sidebar. Separate API keys.
- **Webhooks**: `conversation.created`, `answer.completed`, `document.ingested`, `document.deleted`. Signed JSON (HMAC-SHA256) for n8n/Zapier/Make, plus an OpenClaw `/hooks/agent` format, delivered in the background with retries.
- **MCP server** at `/mcp` (stateless streamable HTTP, key auth) with `ask`, `search_documents` and `list_documents` tools.
- Sidebar "Connections" status, `GET /api/integrations`, startup reachability probes, and an invalid integrations file reported without taking the app down.
- 12 integration tests, including the official MCP client against a live server and the OpenAI SDK format.

### Changed
- Turn preparation moved into `services/chat_service.prepare_turn`, shared by the web UI, the OpenAI-compatible API and the MCP server.

## 2.0.0

### Fixed
- **Conflicting `chat_history` schemas.** `routes/chat_history.py` and `utils/chat_persistence.py` each created a `chat_history` table with a different primary key, so whichever ran second failed: either the sidebar broke or messages silently weren't saved. There is now one store (`chatbot_*` tables).
- **`/chat/stream` didn't stream.** It ran the whole graph, then replayed the steps. It now streams tokens and steps live from LangGraph (`messages` + `custom` + `updates` stream modes).
- **Router prompt vs. schema mismatch.** The prompt told the model to answer `tool`, but the `Router` schema only accepts `agent`, so structured output failed on research questions.
- **Python 3.11+ crash.** `asyncio.coroutine` (removed in 3.11) was used in the agent and tool nodes whenever the model requested an unknown tool.
- **Summariser lost history.** It summarised the most recent messages and deleted the older ones, which were never summarised.
- **Conversation windows started with an assistant turn** (`messages[-6:]`), which Anthropic rejects.
- **Stale dates.** The web-search prompt baked `date.today()` in at import, so a long-running server used its start date. Dates are now injected per request.
- **Path traversal on upload.** `UPLOAD_DIR / file.filename` let a crafted name write outside the upload folder.
- **`read_pdf` could read any file on the server.** It's now confined to `workspace/`.
- **Startup was fragile.** LLMs, the vector store (Ollama + Postgres) and MCP servers were all created at import time, so one missing piece stopped the API from booting. Everything is now lazy, and failures are reported by `/ready` instead.
- **"Clear knowledge base" didn't delete vectors**, only a JSON tracker. Documents can now be removed one at a time, along with their vectors.
- **Deployment files.** The Dockerfile copied files that don't exist and never served the UI. `requirements.txt` was missing about 10 packages and listed the PyPI `asyncio` package, which breaks modern Python. `render.yaml` used syntax Render doesn't support. `init.sql` created tables that clashed with the app's.
- Router and summariser used blocking `invoke` inside the async graph.
- Correlation IDs were regenerated on every call, so they never matched across log lines.

### Added
- Modern parallax UI with a live routing map, reasoning timeline, sources, Markdown with code highlighting, stop/regenerate/copy/export, search/rename/delete history, a document library panel, themes and keyboard shortcuts
- Regenerate via LangGraph checkpoint forking
- Auto-generated conversation titles
- Calculator, date/time and library-search tools for the agent. Web results become clickable sources
- `demo` provider for running without an API key
- API-key auth, rate limiting, request IDs, JSON logs, `/ready`, structured errors
- pytest suite (30 tests), ruff, GitHub Actions CI, multi-stage Docker image serving UI + API
