<div align="center">

```
██████╗ ███████╗███████╗██████╗ ██████╗ ██████╗ ██╗██████╗  ██████╗ ███████╗
██╔══██╗██╔════╝██╔════╝██╔══██╗██╔══██╗██╔══██╗██║██╔══██╗██╔════╝ ██╔════╝
██║  ██║█████╗  █████╗  ██████╔╝██████╔╝██████╔╝██║██║  ██║██║  ███╗█████╗  
██║  ██║██╔══╝  ██╔══╝  ██╔═══╝ ██╔══██╗██╔══██╗██║██║  ██║██║   ██║██╔══╝  
██████╔╝███████╗███████╗██║     ██████╔╝██║  ██║██║██████╔╝╚██████╔╝███████╗
╚═════╝ ╚══════╝╚══════╝╚═╝     ╚═════╝ ╚═╝  ╚═╝╚═╝╚═════╝  ╚═════╝ ╚══════╝
```

**Use DeepSeek as the model behind Claude Code — no API key.**

[![ci](https://github.com/kenillakhani/deepbridge/actions/workflows/ci.yml/badge.svg)](https://github.com/kenillakhani/deepbridge/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10+-3776AB?logo=python&logoColor=white)
![license](https://img.shields.io/badge/license-MIT-blue)

A local proxy that speaks Claude Code's API and answers it with
[chat.deepseek.com](https://chat.deepseek.com).
Real streaming, real tool calling, session resume.

**Your Claude Code stays exactly as it is** — `claude` keeps using Anthropic, `deepbridge`
uses DeepSeek, and both can run at the same time.

</div>

---

## Quickstart

```bash
curl -fsSL https://deepbridge-releases.s3.ap-south-1.amazonaws.com/install.sh | bash

deepbridge setup      # DeepSeek web login — once, opens a browser
deepbridge start      # start the proxy (~8s, then hands your shell back)
deepbridge            # open Claude Code on DeepSeek
```

That's it. No API key, and no edit to your `~/.claude/settings.json`.

Needs Python 3.10+, macOS or Linux, and a DeepSeek account you own. The installer builds its
own venv in `~/.deepbridge` and links `deepbridge` into `~/.local/bin` — your system Python is
untouched.

## The one thing to understand

Two separate pieces, and mixing them up is the only real source of confusion:

| | What it is | You run it |
|---|---|---|
| `deepbridge start` | the **proxy** — a background service talking to DeepSeek | once, and leave it |
| `deepbridge` | a **launcher** — opens Claude Code pointed at that proxy | every time you want DeepSeek |

So the proxy runs in the background all day, and `deepbridge` is what you type instead of
`claude` when you want that session on DeepSeek.

```
         ┌─ claude ─────────────────────────────▶ Anthropic
you ─────┤
         └─ deepbridge ──▶ proxy (localhost) ───▶ chat.deepseek.com
```

## Using it alongside Claude Code

Nothing global is modified, so the two never fight:

```bash
claude          # -> Anthropic, exactly as before
deepbridge      # -> DeepSeek
```

Open both, at once, in two terminals. Real things this makes easy:

```bash
# Hand the bulk work to DeepSeek, keep Claude on the part that needs it
deepbridge -p "add type hints across src/utils/"
claude       # meanwhile, in another tab, on the tricky refactor

# Free experimentation, no quota spent
deepbridge -p "explain what this regex does"

# Out of Claude quota? Keep working on the same repo, no config change
deepbridge
```

Any `claude` flag passes straight through — `deepbridge` behaves like `claude` in every
respect except which model answers:

```bash
deepbridge -p "fix the failing test"      # one-shot
deepbridge --resume                       # continue a DeepSeek session
deepbridge --effort low                   # cheap/fast turn
deepbridge --model claude-opus-4-8        # the id is ignored; DeepSeek answers
```

> **One caveat worth knowing.** Resume is per provider. `deepbridge --resume` on a session
> that Anthropic answered still works, but it starts a **fresh** DeepSeek chat and replays the
> history into it — DeepSeek never saw those turns. Sessions that started on DeepSeek resume
> into the very same chat, with its server-side context intact.

<details>
<summary>How it avoids touching your config — and the old global switch</summary>

`deepbridge` hands Claude Code a small settings file for that single invocation
(`claude --settings …`), which takes precedence over both your shell environment and
`~/.claude/settings.json`. Nothing on disk changes, so there is nothing to undo and no
restart to remember.

Earlier versions flipped `ANTHROPIC_BASE_URL` in `~/.claude/settings.json`, which switched
*every* session until you flipped it back. That is still available if you prefer it:

```bash
deepbridge start --wire   # point every Claude Code session at DeepSeek
deepbridge off            # put them back on Anthropic
deepbridge status         # says which mode you are in
```

With `--wire` you must restart Claude Code for the change to be picked up — the reason the
per-session launcher is now the default.
</details>

## Everyday commands

```bash
deepbridge                # open Claude Code on DeepSeek (this session only)
deepbridge status         # is the proxy up? which provider does plain `claude` use?
deepbridge config         # show/change settings (arrow keys on a terminal)
deepbridge logs -f        # follow the proxy log
deepbridge restart        # after changing a server setting
deepbridge stop
deepbridge doctor         # diagnose anything broken
deepbridge update         # upgrade, keeping your login and sessions
deepbridge --help         # everything
```

Starting the proxy:

```bash
deepbridge start                # background (default)
deepbridge start --headless     # no browser window (fine after the first login)
deepbridge start --foreground   # stay attached, logs on this terminal
deepbridge start --headful      # show the browser — needed to clear a challenge
```

`start` reports success only once the DeepSeek session is actually logged in — a proxy that
is listening but unauthenticated would accept a request and then fail it. If the port is
busy it takes the next free one.

## Settings

No environment variables to export — `deepbridge config` is the whole surface:

```bash
deepbridge config                              # the list (interactive on a terminal)
deepbridge config set web-search off
deepbridge config set thinking-threshold low
deepbridge config unset web-search             # back to the default
deepbridge config get web-search               # one value, for scripts
```

On a terminal, `deepbridge config` opens an arrow-key screen: `↑↓` to move, `←→` to change a
value, `r` to reset one, `q` to quit. Every change saves as you make it. Piped or redirected
(`deepbridge config | grep web`) it prints a plain table instead, so it works in scripts and CI.

| Setting | Default | |
|---|---|---|
| `thinking-threshold` | `high` | Effort level at which DeepSeek's DeepThink turns on |
| `effort` | auto | Pin the reasoning level, ignoring what Claude Code asks for |
| `effort-default` | `high` | Level assumed when the client sends none |
| `web-search` | `auto` | DeepSeek web search: `on`, `off`, or detect from the turn |
| `port` | `5051` | Port the proxy listens on |
| `host` | `127.0.0.1` | **Loopback by default** — no auth, and it drives your logged-in account |
| `headless` | `off` | Run the browser without a window |
| `debug` | `off` | Dump full prompts to `data/debug/` — includes your source code |

**The first four apply to a running proxy immediately** — no restart. The rest are read once
at startup. Either way `config` tells you exactly what happened, instead of saying "saved" and
leaving you to wonder:

```
$ deepbridge config set web-search off        # proxy running
  OK    web-search = off
        applied to the running proxy — no restart needed

$ deepbridge config set web-search off        # proxy stopped
  OK    web-search = off
        saved — takes effect when the proxy starts

$ deepbridge config set port 6000             # read once at startup
  OK    port = 6000
        restart the proxy to apply:  deepbridge restart
```

For a one-off, override at start time without saving anything:

```bash
deepbridge start --web-search off --thinking-threshold low
```

## Session resume

`deepbridge --resume` continues the **same** DeepSeek chat, with the context DeepSeek has
cached server-side — days later, or after a proxy restart.

```bash
deepbridge sessions list          # what maps to what
deepbridge sessions show <id>     # one mapping in detail
deepbridge sessions forget <id>   # next request starts a fresh DeepSeek chat
deepbridge sessions export        # JSON backup
```

Mappings live in `~/.deepbridge/data/conversations.db` and are kept 30 days.

## Reasoning effort

Claude Code's `--effort` flag drives DeepSeek's DeepThink.

Claude Code sends a reasoning-effort level on every request — `low`, `medium`, `high`,
`xhigh`, or `max`. DeepSeek has no matching scale; it has one switch, DeepThink. So the
level is read as a **threshold**: at or above it DeepThink runs, below it the turn stays
fast.

```bash
deepbridge --effort xhigh    # reasons
deepbridge --effort low      # doesn't
```

Default threshold is `high`, which lines up with Claude Code's own coding default of
`xhigh` — real work reasons, routine turns don't pay for it. Move the line, or ignore the
client entirely:

| Setting | Default | |
|---|---|---|
| `thinking-threshold` | `high` | Lowest level that enables DeepThink. `low` = always, `max` = effectively never |
| `effort` | auto | Pin a level, ignoring the client |
| `effort-default` | `high` | Level assumed when the client sends none |

```bash
deepbridge config set thinking-threshold low   # reason on every turn
```

DeepSeek's own reasoning text is never forwarded to Claude Code — only the answer.

## Web search

`WebSearch` / `WebFetch` are answered by DeepSeek's own search.

When Claude Code offers a web tool **and** the latest turn actually needs the web — a URL,
or search-shaped intent — DeepBridge flips DeepSeek's `search_enabled` for that turn and
appends the sources to the answer:

```
> what's the latest stable Rust release?

Rust 1.8x, released ...

---
**Sources**
- [Rust Blog](https://blog.rust-lang.org/)
```

No client round trip: the answer is already grounded, and the system prompt tells the model
not to also call `WebSearch` for that turn.

Intent is required, not just the tool. Claude Code sends `WebSearch` on nearly every request,
so keying on presence alone would leave search on for the whole session and slow down every
`ls`. Only the newest user turn is examined — otherwise one "search the web" would latch it
on for the rest of the conversation. `search the codebase for foo` is a Grep, not a web query.

| Setting | Default | |
|---|---|---|
| `web-search` | `auto` | `on` = always search, `off` = never (Claude Code's own tool handles it), `auto` = detect from the turn |

```bash
deepbridge config set web-search off
```

**Attachments win.** DeepSeek rejects file refs when search is on, so a turn carrying an
image or PDF never searches — losing your file is worse than not searching.

---

## How it works

Claude Code expects the Anthropic Messages API. DeepSeek's web chat is a browser app with an
anti-bot Proof-of-Work and no API. DeepBridge sits between them and translates in both
directions.

```mermaid
flowchart TB
    CC["Claude Code<br/><sub>POST /v1/messages · Anthropic Messages API</sub>"]

    subgraph P ["DeepBridge · one turn"]
        direction TB
        AUX["Answer housekeeping calls locally<br/><sub>session titles · autocomplete · quota probes</sub>"]
        TOOLS["Teach the tools as XML<br/><sub>tiered by relevance · coerced against each JSON Schema</sub>"]
        SESS["Map to one DeepSeek chat<br/><sub>stable session id → send only the NEW turns</sub>"]
        UP["Upload attachments<br/><sub>images → vision model · PDFs → text extraction</sub>"]
        STREAM["Stream the reply<br/><sub>forward text live · hide XML and thinking · detect tool calls</sub>"]
        AUX --> TOOLS --> SESS --> UP --> STREAM
    end

    subgraph B ["DeepSeek web session"]
        direction TB
        CLIENT["DeepSeekClient<br/><sub>build the payload · parse the p/v SSE stream</sub>"]
        TRANSPORT["Transport<br/><sub>Chrome TLS · pre-solved PoW · auth recovery</sub>"]
        DS[("chat.deepseek.com")]
        CLIENT --> TRANSPORT --> DS
    end

    CC -->|"system · messages · tools"| P
    P -->|"prompt + ref_file_ids"| B
    DS -.->|"streamed text / XML tool call"| P
    P -.->|"SSE text deltas or a native tool_use block"| CC
```

### One turn, step by step

```mermaid
sequenceDiagram
    participant C as Claude Code
    participant D as DeepBridge
    participant S as DeepSeek Web

    C->>D: POST /v1/messages (full history · tools)
    Note over D: a housekeeping call?<br/>answer locally, no round-trip
    Note over D: filter tools · resolve the session · upload attachments
    D->>S: only the NEW turns (+ a pre-solved PoW token)
    S-->>D: SSE stream, token by token
    D-->>C: text deltas, forwarded as they arrive
    Note over D: a complete tool call appears →<br/>stop reading, hide the XML
    D-->>C: native tool_use block
    C->>C: Claude Code runs the tool
    C->>D: POST /v1/messages + tool_result
    D->>S: just the result, same DeepSeek chat
    S-->>D: final answer
    D-->>C: streamed text · turn ends
```

<details>
<summary>What happens at each step</summary>

1. **The request arrives** at `/v1/messages` and is translated into the proxy's internal shape.
   `metadata.user_id` carries Claude Code's stable session id — that is what makes resume work.
2. **Housekeeping short-circuit.** Session titles, autocomplete suggestions and quota probes are
   recognised by their prompt fingerprint and answered locally. Each would otherwise cost a
   DeepSeek chat plus a 2-4s PoW solve.
3. **Tool filtering and teaching.** All core tools are kept, plus any MCP server you actually
   mention. The survivors are rendered as an XML protocol, tiered so the coding tools get the
   prompt budget.
4. **Session mapping.** The session id resolves to one DeepSeek chat, and only the turns it has
   not seen are replayed — DeepSeek caches the rest server-side.
5. **Attachments.** Images are uploaded and forked to the vision model; PDFs use text extraction.
6. **Send.** A pre-solved PoW token is attached and the request goes out over `curl_cffi` with a
   Chrome TLS fingerprint. The reply is an incremental `p`/`v` patch stream.
7. **Stream back.** Visible text is forwarded as DeepSeek writes it. Tool-call XML and
   `<thinking>` blocks are withheld; the moment a complete call parses it becomes a native
   `tool_use` block and the rest of the upstream reply is abandoned.
8. **Loop.** Claude Code executes the tool and calls back. The result is folded into the same
   DeepSeek chat as the next turn, until the task is done.

</details>

Four things carry the weight:

**Real streaming.** Text reaches Claude Code as DeepSeek writes it — token-by-token, not a
finished reply chopped up afterwards. A tool call is detected mid-stream and emitted as a
native `tool_use` block, and the rest of the upstream reply is abandoned: anything after a
complete call can only be the model inventing that tool's result.

**Real tool calling.** DeepSeek-V3 has no native function calling, so it is taught an XML
protocol. Every non-MCP tool Claude Code sends is supported, tiered so the coding tools get
the prompt budget — the raw catalog is ~37KB of a 143KB prompt, enough to stop a mid-tier
model emitting calls at all. Parameters are coerced against each tool's real JSON Schema, so
`TodoWrite`'s array parses as a list while `Edit`'s `old_string` keeps exact bytes.

**Session resume.** Claude Code is stateless and re-sends the full history every turn; DeepSeek
is stateful and caches context server-side. DeepBridge maps one onto the other and replays only
new turns. The mapping is persisted, so a resume — or a proxy restart — continues the same chat.

**Housekeeping short-circuit.** Claude Code fires background requests (title generation,
autocomplete, quota probes) at the same endpoint. Each would otherwise cost a DeepSeek chat
plus a 2-4s PoW solve, so they are recognised by prompt fingerprint and answered locally.

<details>
<summary>Why a browser is involved</summary>

DeepSeek's endpoints are gated on a Proof-of-Work solved by a WASM web worker, and file upload
is multipart. Driving the page's own `fetch` gets both, with the site's real cookies. A
persistent Chromium profile logs in once and stays logged in; completions go over `curl_cffi`
with a Chrome TLS fingerprint. A background pool pre-solves PoW tokens so most requests skip
the 2-4s cost.
</details>

## Advanced configuration

Everything you normally need is `deepbridge config` — see [Settings](#settings). A few
rarely-changed values have no CLI flag and live only in `.env`
(see [`.env.example`](.env.example) for the annotated list):

| Variable | Default | |
|---|---|---|
| `CONVERSATION_TTL_SECONDS` | 30 days | How long a resume mapping is kept |
| `MAX_CONVERSATIONS` | `2000` | Cap on retained conversations |
| `SERVER_THREADS` | `8` | waitress worker threads |
| `MAX_REQUEST_BYTES` | 32 MB | Reject bodies larger than this |
| `BROWSER_START_TIMEOUT` | `300` | Seconds to wait for the browser to log in |
| `DEEPSEEK_TZ_OFFSET_MINUTES` | `0` | Match your login profile's timezone in request headers |

Every `deepbridge config` setting also has an env var behind it (shown in `.env.example`) if
you would rather script it — but the CLI is the supported path: it validates the value and
applies it to an already-running proxy.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `no proxy is running on port …` | Start it: `deepbridge start`. The launcher checks first so you don't discover it on your first message |
| `already inside Claude Code` | You ran `deepbridge` from inside a Claude Code session. Use a normal terminal — repointing a live session mid-conversation would switch its provider |
| `` `claude` was not found on PATH `` | Install Claude Code itself; DeepBridge only supplies the model behind it |
| `deepbridge` opened Anthropic, not DeepSeek | You typed `claude`, not `deepbridge`. `deepbridge status` shows which provider each one uses |
| A setting didn't take effect | Server settings need `deepbridge restart` — `deepbridge config set` tells you which ones. `deepbridge config` shows what is actually in force |
| `/health` returns 503, `"status": "starting"` | Still warming up. It flips to 200 when the session is live |
| `/health` returns 503, `"status": "degraded"` | The browser session died — this will not recover on its own: `deepbridge restart` |
| `[proxy error] … Target page closed` | Same thing, seen from a request. `deepbridge status` confirms it; `deepbridge restart` fixes it |
| Anti-bot challenge on first login | `deepbridge start --headful`, clear it in the window; the profile keeps the session |
| `[DeepSeek rate limit] Messages too frequent` | The free chat throttles rapid requests. Reported as text rather than silence, and not retried — wait a few seconds |
| `[DeepSeek auth error] … run deepbridge setup` | The stored web session expired. `deepbridge setup` logs in again |
| `[DeepSeek session error] … no longer recognizes this conversation` | A resumed chat outlived the message it chained onto, and a fresh session didn't help either. Send again to start clean — rare; the retry normally recovers silently |
| `model may not exist` in Claude Code | Add your model id to `ADVERTISED_MODELS` in `src/deepbridge/api/ops.py` |
| Resume started a new chat | `deepbridge sessions show <id>` — the mapping was pruned or forgotten |
| Reply arrives all at once | Something is buffering. Nothing may re-add `Accept-Encoding: gzip` to the completion request — a compressed stream can't be decoded incrementally |
| `bad interpreter` after moving the dir | A venv can't be relocated: `./scripts/setup.sh --force` |

`deepbridge doctor` checks the install; `deepbridge status` checks the runtime.

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/kenillakhani/deepbridge.git && cd deepbridge
./scripts/setup.sh
PYTHONPATH=. python -m pytest tests/ -q      # fully offline, no browser needed
```

The suite needs no browser, network, or DeepSeek credentials — tests build a real proxy around
a scripted fake client.

<details>
<summary>Layout</summary>

```
bin/deepbridge          CLI entrypoint (resolves its install dir via symlinks)
install.sh              curl-pipeable installer

scripts/
  setup.sh              create/rebuild .venv (a venv cannot be moved)
  proxy_server.py       proxy entrypoint: build service + app, warm up, serve
  build-release.sh      build the release tarball (used by CI)
  uninstall.sh          remove, restoring Claude Code

src/deepbridge/
  cli/                  subcommands, daemon lifecycle, .env + settings handling
  service.py            ProxyService: tracker, lazy DeepSeek client, metrics, health
  app.py                create_app(service) -> Flask
  api/                  /v1/messages · /health · /sessions · /v1/models
  core/turn.py          the translation core (transport-agnostic)

src/proxy/              format translation, no I/O
  anthropic_api.py      Anthropic ⇄ internal · session id · SSE events
  tool_protocol.py      tiered XML tool prompt + schema-aware parser
  conversation.py       stateless requests -> one stateful DeepSeek chat
  store.py              SQLite persistence for the resume mapping

src/api/                DeepSeekClient (chat + chat_stream) · SSE parser
src/network/            transport (threads, auth/PoW recovery) · browser · PoW pool
```

Nothing depends on global state: a `ProxyService` holds the collaborators and
`create_app(service)` wires the HTTP surface, so an app can be built over a temp store with a
fake client. That is how the tests run.
</details>

## Releases

Cutting a release is one command — push a tag:

```bash
git tag v1.0.3 && git push origin v1.0.3
```

[`deploy.yml`](.github/workflows/deploy.yml) then runs the tests, builds the tarball, verifies
it ships no secrets, publishes a GitHub Release, mirrors the assets to the download host, and
fetches the published URL anonymously to prove it is actually installable. Nothing is built or
uploaded by hand, so a release cannot come from an untested commit.

**The tag is the only source of version truth.** There is no `VERSION` file to bump — the
version is derived from the tag and written into the tarball at build time, so it cannot drift.

See [CONTRIBUTING.md](CONTRIBUTING.md#releases) for the full pipeline and the secrets it needs.

---

## Limits

- DeepBridge drives chat.deepseek.com's private endpoints and anti-bot PoW. DeepSeek can change
  the PoW worker or the SSE format at any time, which may require an update here.
- **DeepSeek-V3 via the web is capable but mid-tier.** It will not match Claude on the hardest
  multi-step agentic work. MCP tools surface only when you mention their server.
- **The free web chat rate-limits rapid requests.** A long agentic loop will hit it; DeepBridge
  reports it as text rather than stalling, and the conversation survives.
- **Binds `127.0.0.1` by default.** The endpoint has no authentication and drives your
  logged-in DeepSeek account. Change `host` only with your own auth in front of it.
- Single user, single browser session. It handles Claude Code's concurrent requests, but is not
  built for multi-user serving.
- Use an account you own and respect DeepSeek's Terms of Service.

<div align="center">
<sub>MIT — see <a href="LICENSE">LICENSE</a></sub>
</div>
