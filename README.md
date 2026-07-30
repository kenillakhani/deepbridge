<div align="center">

```
██████╗ ███████╗███████╗██████╗ ██████╗ ██████╗ ██╗██████╗  ██████╗ ███████╗
██╔══██╗██╔════╝██╔════╝██╔══██╗██╔══██╗██╔══██╗██║██╔══██╗██╔════╝ ██╔════╝
██║  ██║█████╗  █████╗  ██████╔╝██████╔╝██████╔╝██║██║  ██║██║  ███╗█████╗  
██║  ██║██╔══╝  ██╔══╝  ██╔═══╝ ██╔══██╗██╔══██╗██║██║  ██║██║   ██║██╔══╝  
██████╔╝███████╗███████╗██║     ██████╔╝██║  ██║██║██████╔╝╚██████╔╝███████╗
╚═════╝ ╚══════╝╚══════╝╚═╝     ╚═════╝ ╚═╝  ╚═╝╚═╝╚═════╝  ╚═════╝ ╚══════╝
```

### Use **DeepSeek** as the model behind **Claude Code** — no API key.

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)
![Tests](https://img.shields.io/badge/tests-175_passing-brightgreen?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-blue?style=flat-square)

A local proxy that speaks Claude Code's API and answers it with
[chat.deepseek.com](https://chat.deepseek.com) — real streaming, real tool calling,
and session resume.

</div>

---

## Install

```bash
curl -fsSL https://github.com/kenillakhani/deepbridge/releases/latest/download/install.sh | bash

deepbridge setup      # your DeepSeek web login (once)
deepbridge start      # run the proxy and point Claude Code at it
```

Restart Claude Code. It's now talking to DeepSeek.

> Requires Python 3.10+, macOS or Linux, and a DeepSeek account you own.
> The installer builds its own venv in `~/.deepbridge` and links `deepbridge`
> into `~/.local/bin` — it does not touch your system Python.

## Use

```bash
deepbridge status                # what's running, and which provider Claude Code uses
deepbridge logs -f               # follow the proxy log
deepbridge stop
deepbridge off                   # put Claude Code back on the real Anthropic API

deepbridge start --headless      # no browser window (after the first login)
deepbridge start --foreground    # stay attached, logs on this terminal
deepbridge doctor                # diagnose a broken install
deepbridge update                # upgrade, keeping your login and sessions
```

`start` runs in the background and hands your shell back (~8s). It only reports success once
the DeepSeek session is actually logged in — a proxy that's listening but unauthenticated
would accept a request and fail it. If the port is busy it takes the next free one and points
Claude Code at that port.

---

## What it does

Claude Code expects the Anthropic Messages API. DeepSeek's web chat is a browser app with an
anti-bot Proof-of-Work and no API. DeepBridge sits between them:

```mermaid
flowchart LR
    CC["Claude Code<br/><sub>POST /v1/messages</sub>"]
    subgraph P ["DeepBridge"]
        direction TB
        AUX["answer housekeeping calls locally<br/><sub>titles · autocomplete · quota</sub>"]
        TOOLS["teach tools as XML<br/><sub>tiered, schema-aware</sub>"]
        SESS["map to one DeepSeek chat<br/><sub>send only new turns</sub>"]
        STREAM["stream text · detect tool calls<br/><sub>hide XML and thinking</sub>"]
        AUX --> TOOLS --> SESS --> STREAM
    end
    DS[("chat.deepseek.com<br/><sub>browser · PoW · SSE</sub>")]
    CC <--> P <--> DS
```

Four things make it work:

**Real streaming.** Text reaches Claude Code as DeepSeek writes it — token-by-token SSE, not
a finished reply chopped up afterwards. A tool call is detected mid-stream and emitted as a
native `tool_use` block; the rest of the upstream reply is abandoned, because anything after a
complete call can only be the model inventing that tool's result.

**Real tool calling.** DeepSeek-V3 has no native function calling, so it's taught an XML
protocol. Every non-MCP tool Claude Code sends is supported, tiered so the coding tools get
the prompt budget (the raw catalog is ~37KB of a 143KB prompt, which is enough to stop a
mid-tier model emitting calls at all). Parameters are coerced against each tool's real JSON
Schema, so `TodoWrite`'s array parses as a list while `Edit`'s `old_string` keeps exact bytes.

**Session resume.** Claude Code is stateless and re-sends the full history every turn;
DeepSeek's web chat is stateful and caches context server-side. DeepBridge maps one to the
other and replays only new turns. That mapping is persisted, so `claude --resume` — and a
proxy restart — continues the *same* DeepSeek chat with its cached context.

**Housekeeping short-circuit.** Claude Code fires background requests (title generation,
autocomplete, quota probes) at the same endpoint. Each would otherwise cost a DeepSeek chat
plus a 2-4s PoW solve, so they're recognised by prompt fingerprint and answered locally.

<details>
<summary><b>Why a browser is involved</b></summary>

DeepSeek's web endpoints are gated on a Proof-of-Work solved by a WASM web worker, and file
upload is multipart. Driving the page's own `fetch` gets both for free, with the site's real
cookies and headers. A persistent Chromium profile logs in once and stays logged in;
completions themselves go over `curl_cffi` with a Chrome TLS fingerprint.

A background pool pre-solves PoW tokens so most requests don't pay the 2-4s cost.
</details>

---

## Session resume

```bash
deepbridge sessions list              # what maps to what, newest first
deepbridge sessions show <id>         # one mapping in detail
deepbridge sessions forget <id>       # next request starts a FRESH DeepSeek chat
deepbridge sessions export [path]     # JSON snapshot (backup / move machines)
deepbridge sessions prune --days 30
```

Mappings live in `~/.deepbridge/data/conversations.db` (SQLite, WAL, atomic writes) and are
kept for 30 days by default. Use `forget` if a DeepSeek chat goes bad and you want a clean
slate for that conversation only.

## Configuration

Everything is optional — see [`.env.example`](.env.example) for the full list. The ones that
matter:

| Variable | Default | |
|---|---|---|
| `PROXY_PORT` | `5051` | Port to serve on |
| `PROXY_HOST` | `127.0.0.1` | **Loopback by default** — the endpoint has no auth and drives your logged-in account |
| `DEEPSEEK_HEADLESS` | `0` | Run the browser headless (headful first, so you can clear an anti-bot challenge) |
| `CONVERSATION_TTL_SECONDS` | 30 days | How long a resume mapping is kept |
| `DEEPSEEK_DEBUG` | off | Dump full prompts to `data/debug/` — contains your source code |

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/health` returns 503 | Still warming up (browser login). It flips to 200 when the session is live |
| Anti-bot challenge on first login | Run `deepbridge start --headful` and clear it in the window; the profile then keeps the session |
| `[DeepSeek rate limit] Messages too frequent` | The free web chat throttles rapid requests. Reported as text rather than silence, and deliberately not retried — wait a few seconds and send again |
| `model may not exist` in Claude Code | Add your model id to `ADVERTISED_MODELS` in `src/deepbridge/api/ops.py` |
| Resume started a new chat | `deepbridge sessions show <id>` — the mapping was pruned or forgotten |
| Reply arrives all at once | Something is buffering. Check nothing re-adds `Accept-Encoding: gzip` to the completion request — a compressed stream can't be decoded incrementally |
| `bad interpreter` after moving the directory | A venv can't be relocated. `./scripts/setup.sh --force` |

`deepbridge doctor` checks all of the above. `deepbridge logs -f` shows what the proxy is
actually doing.

---

## Contributing

Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/kenillakhani/deepbridge.git && cd deepbridge
./scripts/setup.sh
PYTHONPATH=. python -m pytest tests/ -q      # 175 tests, fully offline
```

The whole suite runs without a browser, a network, or DeepSeek credentials — tests build a
real proxy around a scripted fake client. If a change needs a live check, say so in the PR and
describe what you ran.

<details>
<summary><b>Layout</b></summary>

```
bin/deepbridge          the CLI entrypoint (resolves its install dir via symlinks)
install.sh              curl-pipeable installer

scripts/
  setup.sh              create/rebuild .venv reproducibly (a venv cannot be moved)
  proxy_server.py       proxy entrypoint: build service + app, warm up, serve
  build-release.sh      build the release tarball (used by CI)
  uninstall.sh          remove, restoring Claude Code

src/deepbridge/
  cli/                  subcommands, daemon lifecycle, .env + settings handling
  service.py            ProxyService: tracker, lazy DeepSeek client, metrics, health
  app.py                create_app(service) -> Flask
  api/                  /v1/messages · /health · /sessions · /v1/models
  core/turn.py          THE translation core (transport-agnostic)
  core/recovery.py      weak-model recovery: narration-without-a-call, empty stream

src/proxy/              format translation, no I/O
  anthropic_api.py      Anthropic ⇄ internal · session id · SSE events
  tool_protocol.py      tiered XML tool prompt + schema-aware parser
  conversation.py       stateless requests → one stateful DeepSeek chat (resume)
  store.py              SQLite persistence for the resume mapping

src/api/                DeepSeekClient (chat + chat_stream) · SSE parser
src/network/            transport (threads, auth/PoW recovery) · browser · PoW pool
```

Nothing depends on global state: a `ProxyService` holds the collaborators and
`create_app(service)` wires the HTTP surface, so an app can be built over a temp store with a
fake client. That's how the tests run.
</details>

<details>
<summary><b>Releases</b></summary>

Push a tag; GitHub Actions does the rest.

```bash
git tag v1.0.1 && git push origin v1.0.1
```

`.github/workflows/deploy.yml` runs the tests, builds the tarball, verifies it ships no
secrets, and publishes a GitHub Release with the tarball, checksum and `install.sh` attached.
Nothing is built or uploaded by hand.
</details>

---

## Notes and limits

- DeepBridge drives chat.deepseek.com's private endpoints and anti-bot PoW. DeepSeek can
  change the PoW worker or the SSE format at any time, which may require an update here.
- **DeepSeek-V3 via the web is capable but mid-tier.** It won't match Claude on the hardest
  multi-step agentic work. MCP tools surface only when you mention their server.
- **The free web chat rate-limits rapid requests.** A long agentic loop will hit it;
  DeepBridge reports it as text rather than stalling, and the conversation survives.
- **Binds `127.0.0.1` by default.** The endpoint has no authentication and drives your
  logged-in DeepSeek account. Override `PROXY_HOST` only with your own auth in front.
- Single user, single browser session — it handles Claude Code's concurrent requests, but
  it is not built for multi-user serving.
- Use an account you own and respect DeepSeek's Terms of Service.

<div align="center">
<sub>MIT — see <a href="LICENSE">LICENSE</a></sub>
</div>
