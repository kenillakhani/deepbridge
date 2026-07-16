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
![Tests](https://img.shields.io/badge/tests-83_passing-brightgreen?style=for-the-badge)

<br/>

**A local proxy that turns [chat.deepseek.com](https://chat.deepseek.com) into a drop-in model backend**
**for your favorite coding agents — with real tool calling, agentic loops, and vision.**

</div>

---

## Highlights

| | |
|---|---|
| **Two APIs, one backend** | Speaks **OpenAI** (`/v1/chat/completions`) for opencode *and* **Anthropic** (`/v1/messages`) for Claude Code |
| **Real tool calling** | Teaches DeepSeek a tool protocol, parses its calls, and emits native `tool_calls` / `tool_use` your agent runs |
| **Context caching** | Reuses one DeepSeek session per conversation and sends only new turns — DeepSeek caches the rest server-side |
| **Vision + PDFs** | Uploads images to DeepSeek's **vision** model (true multimodal), PDFs via text extraction |
| **Low latency** | Background pool pre-solves the anti-bot PoW; agent housekeeping calls are answered locally |
| **One-command switch** | Flip Claude Code between real Claude and DeepSeek with a single command |

---

## Quick start

```bash
git clone <this-repo> && cd deepseek_cffi_bypass

python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env          # add your DeepSeek web login (DEEPSEEK_EMAIL / PASSWORD)

PYTHONPATH=. python scripts/proxy_server.py     # → http://localhost:5051
```

```bash
curl -s localhost:5051/health
# {"status":"ok","client_ready":true,"pow_pool_ready":3,"tracked_conversations":0}
```

**opencode** → point a provider at base URL `http://localhost:5051/v1` (any dummy key).

**Claude Code** →

```bash
python scripts/switch_provider.py deepseek   # switch to DeepSeek  (restart Claude Code)
python scripts/switch_provider.py claude      # switch back
python scripts/switch_provider.py status      # show active provider
```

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

```
scripts/
  proxy_server.py      # the proxy: routes, run_turn, aux/attachment handling, SSE
  switch_provider.py   # toggle Claude Code between Claude and DeepBridge

src/proxy/
  anthropic_api.py     # Anthropic ⇄ internal translation · session id · image blocks
  aux_requests.py      # detect + locally answer Claude Code's background requests
  tool_filter.py       # trim 300–400 tools to the relevant subset
  tool_protocol.py     # XML tool-teaching prompt + tool-call parser (XML & JSON)
  conversation.py      # map stateless requests → one stateful DeepSeek session
  render.py            # fold new turns into one DeepSeek prompt
src/api/
  client.py            # DeepSeekClient — build completion payload, parse SSE
  sse_parser.py        # DeepSeek web p/v/o SSE patch-stream parser
  models.py            # response dataclasses
src/network/
  session.py           # PersistentSession · PoW pool · image upload · auth recovery
  pow.py               # PoW solving (browser WASM worker + CDP fallback)
  tls.py               # curl_cffi Chrome TLS session
src/browser/           # persistent Chromium profile + automated login
src/anti_detection/    # fingerprint spoofing + Chrome-shaped headers
config/settings.py     # login + timeouts (from .env)
tests/                 # 83 offline tests
```

---

## Testing

Offline, no browser or network needed (the DeepSeek client is mocked):

```bash
for t in tests/test_*.py; do python "$t"; done
```

Covers SSE parsing, tool-call parsing/translation, session mapping, the full proxy flow,
the Anthropic endpoint, tool filtering, housekeeping-request handling, the PoW pool, and
image/PDF handling.

---

## Troubleshooting

Run with `DEEPSEEK_DEBUG=1` to dump each request's prompt, DeepSeek reply, parsed tool
calls, and upload results to `data/debug/`:

```bash
PYTHONPATH=. DEEPSEEK_DEBUG=1 python scripts/proxy_server.py
```

| Symptom | Cause / fix |
|---|---|
| `model may not exist` in Claude Code | The proxy advertises the `claude-*` ids Claude Code probes; add yours to `_ADVERTISED_MODELS` if different |
| PoW rejected / a slow request | A stale pooled token is re-solved fresh automatically — transient |
| Auth error after a long session | The token is refreshed from the live browser on a 401 and retried |

---

## Notes

- DeepBridge drives chat.deepseek.com's private endpoints and anti-bot PoW — DeepSeek can
  change the PoW worker or SSE format at any time, which may require an update here.
- DeepSeek-V3 via the web is capable but mid-tier; it won't match Claude on the hardest
  multi-step agentic work, and MCP tools surface only when you mention their server.
- Single user / single session — not built for concurrent multi-user serving.
- Use an account you own and respect DeepSeek's Terms of Service.

---

<div align="center">
<sub>MIT License · built for developers who want DeepSeek in their agent of choice</sub>
</div>
