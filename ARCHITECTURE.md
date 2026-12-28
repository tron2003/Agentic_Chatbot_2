# Architecture

## Graph

```mermaid
flowchart LR
    U([User message]) --> R{router}
    R -- chat --> C[chat]
    R -- rag --> D[rag]
    R -- agent --> A[agent]
    A <--> T[(tools: web_search, calculator,<br/>current_datetime, search_knowledge_base,<br/>read_pdf, MCP)]
    D <--> V[(pgvector)]
    C & D & A --> S{> threshold?}
    S -- yes --> Z[summarize] --> E([end])
    S -- no --> E
```

- **router** asks the router model (structured output, `Router` schema) for `chat | rag | agent`. The prompt is built per request with today's date, the names of documents in the library and the available tools. `rag` is never chosen when the library is empty. If the model can't produce a structured decision, a keyword heuristic decides.
- **chat** answers with the recent conversation and running summary.
- **rag** runs MMR search (optionally cross-encoder rerank), numbers the passages and asks for inline citations. It emits a retrieval step and a `sources` event.
- **agent** is a ReAct loop. If a turn ends in tool calls, the node emits `draft_reset` and runs the tools in parallel with a timeout. It reports each call as `running`, then `done` or `error`. Planning text appears only when early streaming is enabled for that turn. Web and library tools return structured artifacts, which become sources. After `max_iterations`, the agent answers with what it has.
- **summarize** folds the messages it removes into the running summary, and keeps a window that starts on a user message.

Every node calls the model with a single system message, and the conversation window always starts with a user turn. Anthropic rejects conversations that open with an assistant turn, which plain `messages[-n:]` slicing produced on every other request.

## Request lifecycle

1. `POST /api/chat/stream` validates the body, creates the conversation if needed, stores the user message and returns a `StreamingResponse`.
2. `ChatTurn.events()` runs `ChatbotPipeline.stream()` in a task and forwards events through a queue, sending a heartbeat comment every 15 s so proxies don't drop the connection.
3. For a new conversation, a title is generated in parallel from the first message.
4. When the graph finishes, the assistant message is stored with metadata (route, steps, sources, elapsed time, model, the model a router picked as `served_model`, request ID) and a `done` event is sent.
5. If the client disconnects, the service cancels the graph task. It saves partial text with `stopped: true` unless the turn was replacing a saved answer.

## Streaming protocol

The web API sends one JSON object per `data:` line over `text/event-stream`.

Chat, document Q&A, agent and research nodes use `answer_config()` to decide when to show model text. Ordinary drafts stream by default in every environment. Recognized requests for private instructions or model identity always wait for checks. Setting `HOLD_ANSWER_DRAFTS=true` holds all drafts while progress events continue. If the prompt check raises an exception, only requests classified as asking for private instructions receive the refusal. The identity check still runs for other answers.

| `type` | Payload | Meaning |
|---|---|---|
| `meta` | `conversation_id, message_id, user_message_id, is_new` | First event |
| `route` | `route, label, reason` | Router decision |
| `step` | `step: {id, kind, title, detail, status, tool?, result?}` | Timeline stop. Upsert by `id` (tools go `running` to `done`) |
| `token` | `text` | A text fragment or the entire checked answer |
| `draft_reset` | | Clear provisional text before a tool call or correction |
| `sources` | `items: [{kind: web\|doc, title, url?, page?, snippet}]` | Sources so far (replace) |
| `title` | `conversation_id, title` | Generated title for a new conversation |
| `done` | `message` | The stored assistant message (authoritative final text) |
| `error` | `code, message, request_id` | User-safe error; details are in the server log under `request_id` |

## Persistence

There are three stores, each with its own job:

| Store | Holds | Backend |
|---|---|---|
| LangGraph checkpointer | What the model remembers: messages after trimming, running summary, route | `AsyncPostgresSaver` with `DB_URI`, else in-memory |
| Chat store | What the user sees: full transcript, titles, per-answer metadata, document registry | `chatbot_*` tables with `DB_URI`, else in-memory |
| Vector store | Document chunks with IDs `<doc_id>:<n>` so single documents can be deleted | PGVector with `VECTOR_DB_URI`/`DB_URI`, else in-memory |

Table names are prefixed `chatbot_`, so they can't collide with the `chat_history` table from v1. In v1, two modules created that table with different schemas.

### Regenerate

`regeneration_checkpoints()` finds the latest user input and the current thread head. Streaming from that input runs the graph on a new branch without duplicating the question. If regeneration fails, stops or returns an empty answer, the service restores the previous checkpoint only while the original reply is still last and the graph still belongs to that regeneration attempt.

The chat store keeps the previous assistant message until a replacement answer or approval request is ready. It replaces the message atomically only if its ID still matches the last message. A failed, interrupted or empty generation leaves the saved answer intact. If another message arrived in the meantime, the service returns `STALE_TURN`.

## Security

- Accounts (`AUTH_ENABLED`; `services/auth.py`, `api/auth.py`, `api/routes/auth.py`):
  - Passwords are hashed with scrypt.
  - A session is a random token in an httpOnly, SameSite=Lax cookie; only its SHA-256 is stored, so sessions can be revoked.
  - Confirm-email and reset links carry one-time tokens, also stored hashed.
  - Sign-in attempts are rate limited per IP. Sign-in and "forgot password" answer alike whether or not the email has an account.
  - Cookie requests that change something must come from this site (Origin check).
- Tenancy (`core/tenancy.py`):
  - The auth dependency sets the current user in a context variable, which LangGraph tasks, upload jobs and worker threads inherit.
  - The chat store filters every conversation, message, document and project query by owner, and refuses a new conversation whose id belongs to someone else.
  - The knowledge base limits search and document lists to the user's files. Long-term memory uses the user's namespace, and upload jobs are visible only to their owner.
  - `tests/test_accounts.py` checks that user B gets 404 or an empty list for each of user A's resources. Run it against Postgres with `TEST_PG_URI`.
- Optional bearer/`X-API-Key` auth on all `/api` routes (`API_KEYS`), constant-time comparison; with accounts on, a key acts as the first admin. Probes (`/health`, `/ready`) stay open.
- Sliding-window rate limit per key or IP on chat and upload endpoints. It's in-process, so add a shared limiter at the proxy for strict global limits.
- Upload names are sanitised (no path traversal), types are allow-listed, size is enforced while streaming to disk, and temp files are always removed.
- `read_pdf` only reads inside `workspace/`. The calculator evaluates an AST allow-list, never `eval`.
- Identity guardrail (`services/identity_guard.py`, `nodes/answer_guard.py`): every route's prompt says who the assistant is and which model writes its answers; every final answer is checked for first-person claims to be another assistant, model or maker, and the sentence is replaced with the facts. Questions like "what model are you?" are answered without streaming, so a wrong claim is never shown. Code, quotes, creative writing and names the user brought up are left alone.
- Errors return a stable code, a user-safe message and the request ID. Internal messages (SQL, provider errors, stack traces) only go to logs.
- Security headers on every response. The CORS allow-list comes from `ALLOWED_ORIGINS`.
- The Docker image runs as a non-root user under `tini`.

## Integrations

`src/agentic_chatbot/integrations/`, configured by `config/integrations.yaml`. Everything is off by default. See [docs/integrations.md](docs/integrations.md).

```mermaid
flowchart LR
    subgraph In[Other apps call Junction]
      OC1[OpenClaw / Hermes / Open WebUI] -- /v1/chat/completions --> API
      MC[Claude Desktop / Cursor / MCP clients] -- /mcp --> API
    end
    API[Junction pipeline] -- ask_openclaw / ask_hermes tools --> OC2[OpenClaw / Hermes gateways]
    API -- webhooks --> WH[OpenClaw /hooks/agent, n8n, Zapier]
```

- `agent_bridge.py` turns each enabled agent into a LangChain tool. The tool reads the current `thread_id` from the injected `RunnableConfig` and sends it as the OpenAI `user`, so the external agent keeps a session per conversation.
- `openai_compat.py` forwards heartbeats and waits for the final answer on every route. OpenAI clients cannot retract a content delta, so the adapter sends the checked answer once and appends sources separately when enabled.
- `mcp_server.py` builds a stateless FastMCP server. Its route is added to FastAPI behind a bearer-key wrapper, and its session manager runs inside the app lifespan.
- `webhooks.py` delivers events from background tasks, drained on shutdown.
- `prepare_turn()` and `ChatTurn` are shared by the web UI, the OpenAI-compatible API and MCP, so every entry point gets the same persistence, titles, events and errors.

## Frontend

React 19, Vite, Tailwind 4, Motion.

- `lib/chat-store.tsx` holds app state and the streaming reducer. Tokens are batched per animation frame.
- `lib/api.ts` is a typed client with an SSE parser over `fetch`, since `EventSource` can't POST. Aborting the fetch is how Stop works.
- Theming: `index.css` defines every colour, radius and the heading font as CSS variables for two themes, Washi (day, `data-theme="light"`) and Tsukimi (night, `data-theme="dark"`), mapped into Tailwind with `@theme`. `hooks/useTheme.ts` resolves the user's choice (system, light or dark) to one of the two, always sets `data-theme`, and follows OS changes while on system; a small script in `index.html` does the same before first paint.
- `components/ui/Marks.tsx` holds the brand marks that differ per theme (ensō or crescent logo, brush-stroke or crescent route mark, 承 seal or lantern on approvals, the night-only moonlight). Each renders both versions and CSS shows the right one (`dark:hidden` / `hidden dark:block`), so switching themes needs no re-render.
- Motion stays slow and quiet: breathing dots and text for running steps, settle-in for list rows, tweens instead of springs for panels. Reduced motion turns all of it off.
