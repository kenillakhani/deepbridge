<div align="center">

```
██████╗ ███████╗███████╗██████╗ ██████╗ ██████╗ ██╗██████╗  ██████╗ ███████╗
██╔══██╗██╔════╝██╔════╝██╔══██╗██╔══██╗██╔══██╗██║██╔══██╗██╔════╝ ██╔════╝
██║  ██║█████╗  █████╗  ██████╔╝██████╔╝██████╔╝██║██║  ██║██║  ███╗█████╗  
██║  ██║██╔══╝  ██╔══╝  ██╔═══╝ ██╔══██╗██╔══██╗██║██║  ██║██║   ██║██╔══╝  
██████╔╝███████╗███████╗██║     ██████╔╝██║  ██║██║██████╔╝╚██████╔╝███████╗
╚═════╝ ╚══════╝╚══════╝╚═╝     ╚═════╝ ╚═╝  ╚═╝╚═╝╚═════╝  ╚═════╝ ╚══════╝
```

### Run **opencode** and **Claude Code** on DeepSeek's free web chat — no API key.

<br/>

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?style=for-the-badge&logo=playwright&logoColor=white)
![curl_cffi](https://img.shields.io/badge/curl__cffi-Chrome_TLS-FF6C37?style=for-the-badge)
![Flask](https://img.shields.io/badge/Flask-waitress-000000?style=for-the-badge&logo=flask&logoColor=white)
![Tests](https://img.shields.io/badge/tests-172_passing-brightgreen?style=for-the-badge)

<br/>

**A local proxy that turns [chat.deepseek.com](https://chat.deepseek.com) into a drop-in model backend**
**for your favorite coding agents — with real tool calling, agentic loops, and vision.**

</div>

---

## Highlights

| | |
|---|---|
| **Real streaming** | Text reaches Claude Code as DeepSeek writes it — token-by-token SSE, not a buffered reply chopped up afterwards |
| **Real tool calling** | Teaches DeepSeek an XML tool protocol, detects calls mid-stream, and emits native `tool_use` / `tool_calls` your agent runs |
| **All Claude Code tools** | Every non-MCP tool the client sends is supported, tiered so the coding tools get the prompt budget |
| **Session resume** | `claude --resume` continues the *same* DeepSeek chat, with its server-side context, across restarts |
| **Context caching** | Reuses one DeepSeek session per conversation and sends only new turns — DeepSeek caches the rest server-side |
| **Vision + PDFs** | Uploads images to DeepSeek's **vision** model (true multimodal), PDFs via text extraction |
| **Low latency** | Background pool pre-solves the anti-bot PoW; agent housekeeping calls are answered locally |
| **One-command switch** | Flip Claude Code between real Claude and DeepSeek with a single command |

---

## Quick start

```bash
curl -fsSL https://<your-bucket>/install.sh | bash

deepbridge setup      # enter your DeepSeek web login (once)
deepbridge start      # run the proxy and point Claude Code at it
```

Restart Claude Code and it's talking to DeepSeek. That's it.

```bash
deepbridge status                # what's running, and which provider Claude Code uses
deepbridge logs -f               # follow the proxy log
deepbridge start --headless      # no browser window (after the first login)
deepbridge start --foreground    # stay attached, logs on this terminal
deepbridge off                   # put Claude Code back on the real Anthropic API
deepbridge stop
deepbridge doctor                # diagnose a broken install
```

`start` daemonises and hands your shell back (~8s), and only reports success once the
DeepSeek session is actually logged in — a proxy that is listening but unauthenticated would
accept a request and fail it. If the port is busy it takes the next free one and wires Claude
Code to that port.

<details>
<summary><b>From a git checkout instead</b></summary>

```bash
git clone <this-repo> && cd deepbridge
./scripts/setup.sh            # creates .venv, installs deps, fetches Chromium
./bin/deepbridge setup
./bin/deepbridge start
```

**Moved or renamed the directory?** Run `./scripts/setup.sh --force`. A Python venv hardcodes
absolute paths, so it cannot be relocated — a moved venv fails with
`bad interpreter: /old/path/.venv/bin/python3`. Rebuilding is the fix, and nothing is lost:
the logged-in browser profile lives in `data/` and Chromium is cached outside the project, so
you do **not** need to log in again.
</details>

<details>
<summary><b>Publishing your own build to S3</b></summary>

```bash
./scripts/release.sh 1.0.0        # builds dist/deepbridge-1.0.0.tar.gz + .sha256

aws s3 cp dist/deepbridge-1.0.0.tar.gz        s3://$BUCKET/ --acl public-read
aws s3 cp dist/deepbridge-1.0.0.tar.gz.sha256 s3://$BUCKET/ --acl public-read
aws s3 cp install.sh                          s3://$BUCKET/ --acl public-read
printf '1.0.0' | aws s3 cp - s3://$BUCKET/VERSION --acl public-read
```

The tarball is source only — it excludes `.venv` (not relocatable), `data/` (your browser
profile and sessions) and `.env` (your credentials); `release.sh` fails the build if any of
those would ship. `install.sh` verifies the checksum, builds a private venv in
`~/.deepbridge`, fetches Chromium, and symlinks `deepbridge` into `~/.local/bin`.

Re-running the installer **upgrades in place**, carrying `.env` and `data/` across, so users
never re-enter credentials or log in again. `deepbridge uninstall` removes it (and restores
Claude Code); `--purge` also deletes saved credentials and sessions.
</details>

`deepbridge start` wires Claude Code for you by editing `env.ANTHROPIC_BASE_URL` in
`~/.claude/settings.json` — atomically, with a timestamped backup, and saving whatever was
there before so `deepbridge off` restores it exactly (including an existing auth proxy).

Two safety behaviours worth knowing:

- It **health-checks the proxy first**, so Claude Code is never pointed at a dead endpoint.
- Run from *inside* a Claude Code session, wiring is **skipped** — repointing the base URL
  would switch the provider for the session running the command, mid-conversation. Do it from
  a normal terminal (or set `DEEPBRIDGE_ALLOW_SELF_WIRE=1` if you really mean it).

Other clients can point at `http://localhost:5051/v1` directly (any dummy key) — the
OpenAI-compatible endpoint is still served.

---

## How it works

Your coding agent thinks it's talking to a normal OpenAI/Anthropic API. Under the hood,
DeepBridge drives the **consumer web chat**: a persistent browser logs in once and solves
DeepSeek's anti-bot Proof-of-Work, while a local proxy translates every request both ways.

```mermaid
flowchart TB
    subgraph Agents [" "]
        direction LR
        OC["opencode<br/><sub>OpenAI /v1/chat/completions</sub>"]
        CC["Claude Code<br/><sub>Anthropic /v1/messages</sub>"]
    end

    subgraph Proxy ["DeepBridge proxy · run_turn"]
        direction TB
        AUX["Short-circuit housekeeping calls<br/><sub>title · autocomplete · quota → answered locally</sub>"]
        FILTER["Filter tools<br/><sub>300–400 tools → the ~40 relevant ones</sub>"]
        MAP["Map to a session<br/><sub>session id → one reused DeepSeek chat, only new turns</sub>"]
        UP["Upload attachments<br/><sub>image → vision model · PDF → text extraction</sub>"]
        PARSE["Translate tool calls<br/><sub>DeepSeek XML/JSON → native tool_calls / tool_use</sub>"]
        AUX --> FILTER --> MAP --> UP --> PARSE
    end

    subgraph Backend ["DeepSeek web session"]
        direction TB
        CLIENT["DeepSeekClient<br/><sub>build payload · parse p/v SSE stream</sub>"]
        SESSION["PersistentSession<br/><sub>curl_cffi Chrome TLS · PoW pool · browser thread</sub>"]
        DS[("chat.deepseek.com<br/><sub>/chat/completion · /file/upload_file</sub>")]
        CLIENT --> SESSION --> DS
    end

    OC --> Proxy
    CC --> Proxy
    Proxy -->|"prompt + ref_file_ids"| Backend
    DS -.->|"text / tool call"| Proxy
    Proxy -.->|"native response"| Agents
```

### The request lifecycle

```mermaid
sequenceDiagram
    participant A as Coding Agent
    participant P as DeepBridge
    participant D as DeepSeek Web

    A->>P: request (messages · tools · images)
    Note over P: housekeeping call?<br/>→ answer locally, done
    Note over P: filter tools · map to session · upload images
    P->>D: only the NEW turn (+ pre-solved PoW)
    D-->>P: SSE stream → text or tool call
    Note over P: XML/JSON tool call → native tool_calls
    P-->>A: native response
    A->>A: execute tool
    A->>P: request + tool result
    P->>D: tool result as next turn (same session)
    D-->>P: final answer
    P-->>A: done
```

<details>
<summary><b>Step by step</b></summary>

1. **Request arrives** at `/v1/chat/completions` (opencode) or `/v1/messages` (Claude Code). Anthropic requests are translated to the internal shape.
2. **Housekeeping short-circuit** — Claude Code's background calls (session titles, next-prompt suggestions, quota probes) are answered locally: no DeepSeek round-trip, no latency, no output pollution.
3. **Tool filtering** — a session with many MCP servers can send 300–400 tools; DeepBridge keeps the core tools plus any whose server you mention, cutting a ~480 KB prompt to ~16 KB.
4. **Session mapping** — using the agent's stable session id, one DeepSeek chat is reused across all turns and only the *new* turns are sent, so the big system prompt isn't re-sent every request.
5. **Attachment upload** — images are uploaded and forked to the vision model (`ref_file_ids` + `model_type: vision`); PDFs/docs use text extraction.
6. **Send to DeepSeek** — a pre-solved PoW token is attached and the request goes out over `curl_cffi` with a Chrome TLS fingerprint; the `p`/`v` SSE stream is parsed back to text.
7. **Translate the reply** — a tool call (XML `<read>…` or JSON `Read({…})`) becomes native `tool_calls` / `tool_use`; if DeepSeek narrated intent without acting, DeepBridge re-prompts once.
8. **Loop** — the agent executes the tool and calls back; the result is folded into the same DeepSeek session as the next turn until the task is done.

</details>

### Why a browser is involved

DeepSeek's web endpoint is guarded by an anti-bot **Proof-of-Work** (a SHA-3 puzzle solved
by an in-page WASM worker) and TLS fingerprinting. DeepBridge keeps a **persistent Chromium
profile** that logs in once and solves PoW with DeepSeek's own worker; the actual chat
requests go out via **`curl_cffi`** impersonating Chrome's TLS stack. The browser is used
only for login, PoW, and file upload — not for every message.

---

## Project structure

Layered so each piece has one job, and nothing depends on global state: a `ProxyService`
holds the collaborators and `create_app(service)` wires the HTTP surface, so an app can be
built over a temp store with a fake DeepSeek client (which is how the tests run — no
browser, no monkey-patching).

```
install.sh             # curl-pipeable installer (downloads, builds venv, links binary)
bin/deepbridge         # the CLI entrypoint (resolves its install dir via symlinks)

scripts/
  setup.sh             # create/rebuild .venv reproducibly (a venv cannot be moved)
  release.sh           # build the release tarball + checksum for S3
  uninstall.sh         # remove, restoring Claude Code; keeps state unless --purge
  proxy_server.py      # proxy entrypoint: build service + app, warm up, serve (110 lines)
  sessions.py          # inspect / export / forget session mappings
  switch_provider.py   # the ~/.claude/settings.json wiring (used by `deepbridge on/off`)

src/deepbridge/
  cli/
    main.py            # subcommands: setup/start/stop/status/logs/on/off/doctor/...
    daemon.py          # process discovery (not a pid file), readiness, port selection
    config.py          # .env read/write, 0600 perms, placeholder detection
  service.py           # ProxyService: tracker, lazy DeepSeek client, metrics, health
  app.py               # create_app(service) → Flask; error handlers; /v1/v1 collapse
  api/
    anthropic.py       # POST /v1/messages (the Claude Code path) · count_tokens
    openai.py          # POST /v1/chat/completions · /v1/models · OpenAI SSE framing
    ops.py             # /health (503 until ready) · GET+DELETE /sessions
  core/
    turn.py            # THE translation core: run_turn / run_turn_stream
    recovery.py        # weak-model recovery: narration-without-a-call, empty stream
    attachments.py     # upload images (vision fork) / PDFs, collect ref_file_ids
    debug.py           # optional prompt dumps, redacted + rotated

src/proxy/             # format translation (no I/O)
  anthropic_api.py     # Anthropic ⇄ internal · session id · image blocks · SSE events
  tool_protocol.py     # tiered XML tool prompt + schema-aware tool-call parser
  conversation.py      # stateless requests → one stateful DeepSeek chat (resume)
  store.py             # SQLite persistence for the resume mapping (+ JSON export)
  render.py            # fold new turns into one DeepSeek prompt
  tool_filter.py       # trim 300–400 tools to the relevant subset
  aux_requests.py      # detect + locally answer Claude Code's background requests

src/api/
  client.py            # DeepSeekClient: chat() and chat_stream() (incremental)
  sse_parser.py        # DeepSeek's p/v/o patch-stream parser (+ rate-limit hints)
  models.py            # response dataclasses

src/network/
  transport.py         # thread ownership (per-call reply queues) + auth/PoW recovery
  browser_session.py   # Playwright: login, auth token, chat sessions, uploads
  pow_pool.py          # pre-solved Proof-of-Work token pool
  pow.py               # PoW solving (browser WASM worker + CDP fallback)
  session.py           # re-export shim for the three modules above
  tls.py               # curl_cffi Chrome TLS session

src/browser/           # persistent Chromium profile + automated login
src/anti_detection/    # fingerprint spoofing + Chrome-shaped headers
config/settings.py     # login, server, resume TTL, timeouts (from .env)
tests/
  helpers.py           # build a real service + app around a scripted fake client
  ...                  # 172 offline tests
```

---

## Session resume

`claude --resume` picks a conversation back up — and DeepBridge continues the **same
DeepSeek chat**, so DeepSeek's cached server-side context is reused instead of re-sending
the history.

It works because Claude Code reuses its session id (`metadata.user_id`) across restarts.
The proxy persists `session id → (deepseek chat, parent_message_id)` in
`data/conversations.db` (SQLite, WAL, atomic writes), loads it on startup, and writes it on
every turn. Killing the proxy mid-conversation and restarting resumes cleanly.

```bash
python scripts/sessions.py list              # what maps to what, newest first
python scripts/sessions.py show <session-id> # one mapping in detail
python scripts/sessions.py forget <id>       # next request starts a FRESH DeepSeek chat
python scripts/sessions.py export [path]     # JSON snapshot (backup / move machines)
python scripts/sessions.py import <path>
python scripts/sessions.py prune --days 30
```

Or over HTTP while the proxy runs:

```bash
curl localhost:5051/sessions                 # includes idle_seconds + turns_sent
curl -X DELETE localhost:5051/sessions/<id>
```

Mappings are kept for **30 days** by default (`CONVERSATION_TTL_SECONDS`) — long enough to
resume days later. Use `forget` if a DeepSeek chat ever goes bad and you want a clean slate
for that conversation only.

---

## Testing

Offline, no browser or network needed (the DeepSeek client is mocked):

```bash
PYTHONPATH=. python -m pytest tests/ -q
```

Covers the incremental streaming path, SSE parsing, tool-call parsing/translation, schema
coercion, the tiered tool prompt, session mapping and resume (including across a simulated
restart), browser-thread dispatch under concurrency, the full proxy flow, the Anthropic
endpoint, tool filtering, housekeeping-request handling, the PoW pool, and image/PDF
handling.

---

## Troubleshooting

Run with `DEEPSEEK_DEBUG=1` to dump each request's prompt, DeepSeek reply, parsed tool
calls, and upload results to `data/debug/`:

```bash
PYTHONPATH=. DEEPSEEK_DEBUG=1 python scripts/proxy_server.py
```

| Symptom | Cause / fix |
|---|---|
| `bad interpreter: /old/path/.venv/bin/python3` | The venv was created under a different directory name and cannot be relocated. Run `./scripts/setup.sh --force` — you will not need to log in again |
| `model may not exist` in Claude Code | The proxy advertises the `claude-*` ids Claude Code probes; add yours to `ADVERTISED_MODELS` in `src/deepbridge/api/openai.py` if different |
| PoW rejected / a slow request | A stale pooled token is re-solved fresh automatically — transient |
| Auth error after a long session | The token is refreshed from the live browser on a 401 and retried |
| `/health` returns 503 | Still warming up (browser login). It flips to 200 when the DeepSeek session is live — useful in a `wait-for` script |
| `[DeepSeek rate limit] Messages too frequent` | DeepSeek throttles rapid back-to-back requests. The reason is reported as assistant text instead of silence, and is deliberately **not** retried (that would hit the same limit). Wait a few seconds — the conversation is preserved, so just send again |
| Empty reply, then a retry in the log | The stream closed with no content and no stated reason; the turn is retried once automatically |
| Resume started a new chat instead of continuing | Check `scripts/sessions.py show <id>`. If the mapping is gone it was pruned (`CONVERSATION_TTL_SECONDS`) or explicitly forgotten |
| Reply arrives all at once, not streamed | Something is buffering: check nothing re-adds `Accept-Encoding: gzip` to the completion request — a compressed stream can't be decoded incrementally |

---

## Notes

- DeepBridge drives chat.deepseek.com's private endpoints and anti-bot PoW — DeepSeek can
  change the PoW worker or SSE format at any time, which may require an update here.
- DeepSeek-V3 via the web is capable but mid-tier; it won't match Claude on the hardest
  multi-step agentic work, and MCP tools surface only when you mention their server.
- **The free web chat rate-limits rapid requests** ("Messages too frequent"). A long agentic
  loop fires many turns in quick succession, so expect occasional throttling; DeepBridge
  reports it as text rather than stalling, and the conversation survives — you just resend.
- **Binds `127.0.0.1` by default.** The endpoint has no authentication and drives your
  logged-in DeepSeek account, so exposing it on `0.0.0.0` hands that account to anything on
  your network. Override `PROXY_HOST` only with your own auth in front.
- Single user / single browser session — one Chromium profile, serialized PoW. It handles
  Claude Code's concurrent requests, but it is not built for multi-user serving.
- Debug dumps (`DEEPSEEK_DEBUG=1`) contain full prompts — your source, `CLAUDE.md`, tool
  output. They rotate at `DEBUG_KEEP_FILES`, but treat `data/debug/` as sensitive.
- Use an account you own and respect DeepSeek's Terms of Service.

---

<div align="center">
<sub>MIT License · built for developers who want DeepSeek in their agent of choice</sub>
</div>
