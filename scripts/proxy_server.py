"""
DeepBridge — run Claude Code against DeepSeek's free web chat.

Claude Code does NATIVE tool calling: it sends Anthropic-format `tools`, runs its own
agentic loop, and executes every tool itself. DeepSeek's web endpoint only takes text and
returns text. So this proxy is a TRANSLATOR, never an agent:

  Claude Code --(POST /v1/messages: system + messages + tools)-->  proxy
  proxy       --(XML tool-teaching prompt + only the NEW turns)-->  DeepSeek web session
  DeepSeek    --(streamed text, possibly an XML tool call)------->  proxy
  proxy       --(SSE text deltas, or a native tool_use block)---->  Claude Code
  Claude Code executes the tool, appends the result, calls the proxy again...

The proxy NEVER executes tools. Three things make that work in practice:

STREAMING (see run_turn_stream)
  Text is forwarded to Claude Code as DeepSeek writes it. A tool call is detected mid-stream,
  emitted as a native `tool_use` block, and the rest of the upstream reply is abandoned —
  anything after a call can only be the model inventing the tool's result. The XML itself and
  any <thinking> block are withheld from the visible text.

SESSION MAPPING / RESUME (see conversation.py, store.py)
  Claude Code is stateless: it re-sends the FULL history every turn. DeepSeek web is
  stateful: create a chat, then send only the new turn with `parent_message_id`, and the
  server keeps and caches the accumulated context. The tracker maps Claude Code's stable
  `metadata.user_id` session id onto one DeepSeek chat and replays only unseen turns. That
  mapping is persisted, so `claude --resume` (and a proxy restart) continues the SAME
  DeepSeek chat with its cached context rather than starting over.

AUX SHORT-CIRCUIT (see aux_requests.py)
  Claude Code fires background requests (title generation, autocomplete, quota probes) at the
  same endpoint. Each would otherwise cost a DeepSeek chat plus a 2-4s PoW solve, so they are
  recognised by prompt fingerprint and answered locally.

Endpoints: POST /v1/messages (Anthropic, the Claude Code path), POST /v1/chat/completions
(OpenAI-compatible), GET /v1/models, POST /v1/messages/count_tokens, GET /health,
GET /sessions, DELETE /sessions/<id>.
"""
import atexit
import collections
import json
import re
import signal
import time
import uuid
import logging
import threading

from flask import Flask, request, jsonify, Response

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.proxy.tool_protocol import (
    build_tool_system_prompt,
    parse_tool_calls,
    to_openai_tool_call,
    strip_thinking,
    visible_prefix,
)
from src.proxy.conversation import ConversationTracker
from src.proxy.store import ConversationStore
from src.proxy.render import render_turns
from src.proxy.tool_filter import filter_tools, summarize_filter
from src.proxy import anthropic_api
from src.proxy import aux_requests

app = Flask(__name__)
logger = logging.getLogger(__name__)

MODEL_ID = "deepseek-chat"

_STARTED_AT = time.time()
# Lightweight in-process counters surfaced by /health. Deliberately not a metrics library:
# this is a single-process local proxy, and a plain Counter under the GIL is enough to answer
# "is it serving, and how much of it is aux traffic vs real turns".
_metrics = collections.Counter()

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
# Persist conversation -> DeepSeek-session mappings so a proxy restart resumes existing
# chats instead of minting new ones. Stored in data/conversations.db (git-ignored).
_DB_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "conversations.db"
)
from config.settings import settings

_tracker = ConversationTracker(
    ttl=settings.CONVERSATION_TTL_SECONDS,
    max_conversations=settings.MAX_CONVERSATIONS,
    store=ConversationStore(_DB_PATH),
)
_client = None
_client_lock = threading.Lock()


def get_client():
    global _client
    with _client_lock:
        if _client is None:
            from src.api.client import DeepSeekClient
            _client = DeepSeekClient()
            logger.info("DeepSeek client initialized")
        return _client


# ---------------------------------------------------------------------------
# Core translation: run one opencode request against DeepSeek
# ---------------------------------------------------------------------------

def _prepare_turn(messages, tools, conversation_id=None, model=""):
    """
    Shared setup for both the buffered and streaming turn paths.

    Returns either ("aux", text) for a short-circuited auxiliary request, or
    ("go", ctx) where ctx carries everything needed to talk to DeepSeek.
    """
    # Short-circuit Claude Code's auxiliary requests (title-gen, autocomplete, quota)
    # BEFORE any DeepSeek work — no chat, no PoW, no latency, no output pollution.
    upstream_system = " ".join(
        (m.get("content") if isinstance(m.get("content"), str) else "")
        for m in messages if m.get("role") == "system"
    )
    aux = aux_requests.classify_and_answer(messages, upstream_system, model=model)
    if aux is not None:
        logger.info("aux request short-circuited (%d chars)", len(aux))
        _metrics["aux_short_circuited"] += 1
        return "aux", aux

    # Claude Code with many MCP servers can send 300-400 tools; DeepSeek can't pick from
    # that many and the catalog drowns the task. Filter to tools relevant to THIS
    # conversation (all core tools + MCP tools whose server is mentioned).
    if tools:
        convo_text = " ".join(
            (m.get("content") if isinstance(m.get("content"), str) else "")
            for m in messages
        )
        original_tools = tools
        tools = filter_tools(tools, convo_text)
        if len(tools) != len(original_tools):
            logger.info(summarize_filter(original_tools, tools))

    system_prompt = build_tool_system_prompt(tools) if tools else ""
    plan = _tracker.plan_turn(messages, system_prompt, conversation_id=conversation_id)

    prompt = render_turns(plan.new_turns, plan.is_new_session, plan.system_prompt)
    if not prompt.strip():
        return "aux", ""

    client = get_client()

    # Resolve the DeepSeek session for this conversation.
    if plan.is_new_session or not plan.prior_session_id:
        session_id = client.create_session()
        parent_id = None
    else:
        session_id = plan.prior_session_id
        parent_id = plan.prior_parent_id

    # Upload any image/PDF attachments on the new turns and collect ref_file_ids.
    # Images fork to the vision model; PDFs/docs use OCR text extraction.
    ref_file_ids, model_type, extra_headers = _handle_attachments(client, plan.new_turns)

    _metrics["deepseek_turns"] += 1
    if plan.is_new_session:
        _metrics["new_deepseek_sessions"] += 1
    else:
        _metrics["resumed_deepseek_sessions"] += 1

    return "go", {
        "client": client, "tools": tools, "plan": plan, "prompt": prompt,
        "session_id": session_id, "parent_id": parent_id,
        "ref_file_ids": ref_file_ids, "model_type": model_type,
        "extra_headers": extra_headers, "messages": messages,
    }


def run_turn_stream(messages, tools, conversation_id=None, model=""):
    """
    Streaming variant of `run_turn`, yielding events as DeepSeek produces output:

        ("text", delta)   — visible assistant text, safe to show the user now
        ("calls", calls)  — parsed tool calls; terminal for this turn
        ("end", text)     — turn finished with plain text; `text` is the full visible text

    Why this exists: the buffered path could only decide "text or tool call" after the
    ENTIRE DeepSeek reply arrived, so nothing reached the user until the model was done and
    a mid-reply tool call could not be acted on. Here, text is forwarded as it is written,
    while `safe_emit_len` holds back anything that might turn out to be a tool call, and the
    upstream read is abandoned as soon as a complete call is parsed.
    """
    kind, payload = _prepare_turn(messages, tools, conversation_id, model)
    if kind == "aux":
        yield ("end", payload)
        return

    ctx = payload
    client, tools, plan = ctx["client"], ctx["tools"], ctx["plan"]
    session_id = ctx["session_id"]

    # `parent` tracks the best-known DeepSeek parent_message_id so the finally-block commit
    # records real progress even when the client disconnects mid-turn.
    state = {"raw": "", "emitted": 0, "calls": [], "shown": False,
             "parent": ctx["parent_id"]}

    def safe_visible(raw, tls):
        """Visible text for `raw`, with tool XML / thinking / partial tags withheld."""
        return visible_prefix(raw, tls or [])

    def emit(raw):
        """Yield the not-yet-sent portion of `raw`'s visible text, or None if nothing new.

        Leading whitespace-only output (left where a <thinking> block was stripped) is held
        back so the client's first delta is real content.
        """
        vis = safe_visible(raw, tools)
        if len(vis) <= state["emitted"]:
            return None
        chunk = vis[state["emitted"]:]
        state["emitted"] = len(vis)
        if state["shown"]:
            return chunk
        if not chunk.strip():
            return None
        state["shown"] = True
        return chunk.lstrip()

    def _should_stop(full_text):
        """Stop reading upstream once a complete tool call exists."""
        if not tools:
            return False
        calls = parse_tool_calls(full_text, tools)
        if calls:
            state["calls"] = calls
            return True
        return False

    stream = client.chat_stream(
        ctx["prompt"],
        chat_session_id=session_id,
        parent_message_id=ctx["parent_id"],
        thinking_enabled=False,
        search_enabled=False,
        ref_file_ids=ctx["ref_file_ids"] or None,
        model_type=ctx["model_type"],
        extra_headers=ctx["extra_headers"] or None,
        should_stop=_should_stop if tools else None,
    )

    # The commit MUST happen even if the client disconnects mid-stream (the user pressing
    # Esc closes this generator with GeneratorExit). Without it the DeepSeek
    # parent_message_id learned during the turn was thrown away, so the next turn could not
    # chain onto the server-side context and silently diverged. `state["parent"]` therefore
    # holds the best-known parent id at all times and the commit runs in a finally block.
    try:
        final_resp = None
        for ev, val in stream:
            if ev == "delta":
                state["raw"] += val
                # Emit only what is safe to show: no tool-call XML, no <thinking>, no partial
                # tag. `visible_prefix` REMOVES interior thinking blocks, so progress is
                # tracked by the length of visible text produced rather than a raw offset.
                chunk = emit(state["raw"])
                if chunk:
                    yield ("text", chunk)
            else:
                final_resp = val
                if val is not None and val.id != "error" and val.message_id:
                    state["parent"] = val.message_id

        raw = state["raw"]

        # DeepSeek sometimes closes a stream having produced nothing (transient throttling when
        # requests arrive back-to-back). An empty assistant turn stalls the agent, so retry once
        # on the same session after a short pause rather than returning silence.
        if not raw.strip() and not (final_resp and final_resp.id == "error"):
            logger.warning("empty DeepSeek reply — retrying once")
            time.sleep(1.5)
            retry_raw = ""
            for ev, val in client.chat_stream(
                    ctx["prompt"], chat_session_id=session_id,
                    parent_message_id=ctx["parent_id"], thinking_enabled=False,
                    search_enabled=False,
                    ref_file_ids=ctx["ref_file_ids"] or None,
                    model_type=ctx["model_type"],
                    extra_headers=ctx["extra_headers"] or None,
                    should_stop=_should_stop if tools else None):
                if ev == "delta":
                    retry_raw += val
                    chunk = emit(retry_raw)
                    if chunk:
                        yield ("text", chunk)
                elif val is not None:
                    state["parent"] = val.message_id or state["parent"]
            raw = retry_raw

        calls = state["calls"] or (parse_tool_calls(raw, tools) if tools else [])

        # Weak-model recovery: the model narrated an action instead of calling a tool.
        if tools and not calls and _looks_like_tool_intent(raw):
            logger.info("no tool call but intent narrated — re-prompting (stream)")
            follow_raw, follow_parent = "", state["parent"]
            for ev, val in client.chat_stream(
                _REPROMPT, chat_session_id=session_id, parent_message_id=state["parent"],
                thinking_enabled=False, search_enabled=False,
                should_stop=lambda t: bool(parse_tool_calls(t, tools)),
            ):
                if ev == "delta":
                    follow_raw += val
                elif val is not None:
                    follow_parent = val.message_id or state["parent"]
            calls2 = parse_tool_calls(follow_raw, tools)
            if calls2:
                calls = calls2
                state["parent"] = follow_parent
                # The narration already streamed to the client; the tool call supersedes it.
            else:
                state["parent"] = follow_parent
                if follow_raw and not strip_thinking(raw).strip():
                    # Nothing visible was shown yet — surface the retry's text instead.
                    extra = strip_thinking(follow_raw).strip()
                    if extra:
                        yield ("text", extra)
                        state["emitted"] = len(extra)
                        raw = follow_raw

        if os.getenv("DEEPSEEK_DEBUG"):
            _debug_dump(ctx["messages"], tools, plan, ctx["prompt"], raw, calls)

        if calls:
            yield ("calls", calls)
            return

        # The stream ended as plain text. Anything still held back was a false alarm (a partial
        # tag that never became a tool call), so flush the remaining visible text now.
        full_visible = strip_thinking(raw).strip()
        if len(full_visible) > state["emitted"]:
            yield ("text", full_visible[state["emitted"]:])
        yield ("end", full_visible)

    finally:
        # Runs on normal completion AND on client disconnect (GeneratorExit), so a partially
        # completed turn still records the DeepSeek session + parent it reached.
        try:
            _tracker.commit(plan, session_id, state["parent"])
        except Exception as e:
            logger.warning("commit failed: %s", e)


def run_turn(messages, tools, conversation_id=None, model=""):
    """
    Execute one client request against DeepSeek and return
    (assistant_text, tool_calls) where exactly one is meaningful:
      - tool_calls non-empty  -> the client should execute them
      - else assistant_text   -> final text for this turn
    `conversation_id` (Claude Code's stable session id) keys the session mapping.
    """
    kind, payload = _prepare_turn(messages, tools, conversation_id, model)
    if kind == "aux":
        return payload, []

    ctx = payload
    client, tools, plan = ctx["client"], ctx["tools"], ctx["plan"]
    session_id, parent_id = ctx["session_id"], ctx["parent_id"]
    prompt = ctx["prompt"]
    ref_file_ids, model_type, extra_headers = (
        ctx["ref_file_ids"], ctx["model_type"], ctx["extra_headers"])

    resp = client.chat(
        prompt,
        chat_session_id=session_id,
        parent_message_id=parent_id,
        thinking_enabled=False,
        search_enabled=False,
        ref_file_ids=ref_file_ids or None,
        model_type=model_type,
        extra_headers=extra_headers or None,
    )
    raw = resp.choices[0].message.content or ""
    new_parent = resp.message_id if resp.id != "error" else None
    calls = parse_tool_calls(raw, tools) if tools else []

    # Weak-model recovery: if the model NARRATED an action ("I'll…", "Let me check…")
    # instead of emitting a tool call, the turn would end doing nothing. Re-prompt once
    # on the same DeepSeek session demanding the tool call.
    if tools and not calls and _looks_like_tool_intent(raw):
        logger.info("no tool call but intent narrated — re-prompting for the tool call")
        followup = client.chat(
            _REPROMPT,
            chat_session_id=session_id,
            parent_message_id=new_parent,
            thinking_enabled=False, search_enabled=False,
        )
        raw2 = followup.choices[0].message.content or ""
        calls2 = parse_tool_calls(raw2, tools)
        if calls2:
            raw, calls, new_parent = raw2, calls2, (followup.message_id or new_parent)
        else:
            # Still no call — keep whichever reply has real content.
            raw = raw2 or raw
            new_parent = followup.message_id or new_parent

    # Record outcome so the next request continues this DeepSeek session.
    _tracker.commit(plan, session_id, new_parent)

    if os.getenv("DEEPSEEK_DEBUG"):
        _debug_dump(messages, tools, plan, prompt, raw, calls)

    if calls:
        return "", calls
    return strip_thinking(raw).strip(), []


# A reply that announces intent without acting. If the model says any of these AND emits
# no tool call, it almost certainly meant to call a tool.
_INTENT_RE = re.compile(
    r"^\s*(?:sure[,!. ]|okay[,!. ]|ok[,!. ]|alright[,!. ]|"
    r"i'?ll\b|i will\b|let me\b|let's\b|lets\b|i'?m going to\b|i am going to\b|"
    r"i can\b|i'?d\b|first[,. ]|now[,. ]|to (?:do|answer|find|check|count)\b)",
    re.IGNORECASE,
)


def _looks_like_tool_intent(text: str) -> bool:
    t = strip_thinking(text or "").strip()
    if not t:
        return False
    # Narration is usually short and ends with a colon or an action promise.
    if _INTENT_RE.search(t):
        return True
    if t.rstrip().endswith(":") and len(t) < 400:
        return True
    return False


_REPROMPT = (
    "[system] You described an action but did not emit a tool call, so nothing happened. "
    "If a tool is needed, reply with ONLY the XML tool call now (e.g. "
    "<bash><command>...</command></bash>) and nothing else. If no tool is actually needed, "
    "give the complete final answer directly."
)


def _handle_attachments(client, new_turns):
    """
    Upload any image/document attachments on the new turns to DeepSeek and return
    (ref_file_ids, model_type, extra_headers). Images fork to the vision model (model_type
    'vision' + HIF headers); documents use OCR text extraction (normal model_type).
    Upload failures are logged and skipped — the turn still proceeds text-only.
    """
    attachments = []
    for m in new_turns:
        for att in (m.get("attachments") or []):
            attachments.append(att)
    if not attachments:
        return [], "default", {}

    ref_ids, any_vision = [], False
    for att in attachments:
        is_image = att.get("kind") == "image"
        try:
            result = client.session.upload_image(
                att["data"], media_type=att.get("media_type", "image/png"),
                filename=att.get("filename", "upload.bin"), vision=is_image,
            )
        except Exception as e:
            logger.warning("attachment upload raised: %s", e)
            continue
        if not isinstance(result, dict) or result.get("error"):
            logger.warning("attachment upload failed: %s", (result or {}).get("error"))
            continue
        ref_ids.append(result["file_id"])
        if result.get("vision"):
            any_vision = True
        logger.info("attachment uploaded: %s (vision=%s)", result["file_id"], result.get("vision"))

    if not ref_ids:
        return [], "default", {}

    model_type = "vision" if any_vision else "default"
    extra_headers = {}
    if any_vision:
        try:
            extra_headers = client.session.get_hif_headers() or {}
        except Exception as e:
            logger.warning("HIF header fetch failed: %s", e)
    return ref_ids, model_type, extra_headers


_DEBUG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "debug")
_debug_seq = 0


def _rotate_debug(prefix: str) -> None:
    """
    Keep only the newest `DEBUG_KEEP_FILES` dumps for one prefix.

    Dumps hold complete prompts (source code, CLAUDE.md, tool output), so they are both bulky
    and sensitive. Previously they accumulated without limit for as long as DEEPSEEK_DEBUG
    stayed on.
    """
    try:
        keep = settings.DEBUG_KEEP_FILES
        names = sorted(n for n in os.listdir(_DEBUG_DIR) if n.startswith(prefix))
        for stale in names[:-keep] if len(names) > keep else []:
            try:
                os.remove(os.path.join(_DEBUG_DIR, stale))
            except OSError:
                pass
    except OSError:
        pass


_meta_seq = 0


def _debug_request_meta(data, headers, query):
    """Dump request headers + metadata + model so we can see Claude Code's session identity."""
    global _meta_seq
    try:
        os.makedirs(_DEBUG_DIR, exist_ok=True)
        _meta_seq += 1
        # Redact the auth header; keep everything else.
        safe_headers = {k: ("<redacted>" if k.lower() in ("authorization", "x-api-key") else v)
                        for k, v in headers.items()}
        # Detect image content blocks so we can see exactly how Claude Code encodes them.
        image_blocks = []
        for m in data.get("messages", []):
            c = m.get("content")
            if isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get("type") == "image":
                        src = b.get("source", {}) or {}
                        image_blocks.append({
                            "source_type": src.get("type"),           # base64 | url | file
                            "media_type": src.get("media_type"),
                            "data_len": len(src.get("data", "")) if src.get("data") else 0,
                            "url": src.get("url"),
                            "file_id": src.get("file_id"),
                        })
        info = {
            "model": data.get("model"),
            "metadata": data.get("metadata"),
            "query": query,
            "headers": safe_headers,
            "n_messages": len(data.get("messages", [])),
            "system_type": type(data.get("system")).__name__,
            "image_blocks": image_blocks,
        }
        if image_blocks:
            logger.info("IMAGE request: %d image block(s) %s",
                        len(image_blocks), [(b["source_type"], b["media_type"]) for b in image_blocks])
        path = os.path.join(_DEBUG_DIR, f"meta_{_meta_seq:03d}.json")
        with open(path, "w") as f:
            json.dump(info, f, indent=2)
        logger.info("DEBUG meta -> %s (model=%s metadata=%s)",
                    path, data.get("model"), data.get("metadata"))
        _rotate_debug("meta_")
    except Exception as e:
        logger.warning("debug meta failed: %s", e)


def _debug_dump(messages, tools, plan, prompt, raw, calls):
    global _debug_seq
    try:
        os.makedirs(_DEBUG_DIR, exist_ok=True)
        _debug_seq += 1
        tool_names = [(t.get("function", t) or {}).get("name") for t in (tools or [])]
        path = os.path.join(_DEBUG_DIR, f"turn_{_debug_seq:03d}.txt")
        with open(path, "w") as f:
            f.write(f"=== is_new_session={plan.is_new_session} tools={tool_names}\n")
            f.write(f"=== incoming messages roles: {[m.get('role') for m in messages]}\n")
            f.write(f"=== parsed tool calls: {[(c.name, c.arguments) for c in calls]}\n")
            f.write(f"\n===== PROMPT SENT TO DEEPSEEK ({len(prompt)} chars) =====\n")
            f.write(prompt)
            f.write(f"\n\n===== RAW DEEPSEEK REPLY ({len(raw)} chars) =====\n")
            f.write(raw)
        logger.info("DEBUG dump -> %s (prompt=%d raw=%d calls=%d)",
                    path, len(prompt), len(raw), len(calls))
        _rotate_debug("turn_")
    except Exception as e:
        logger.warning("debug dump failed: %s", e)


# ---------------------------------------------------------------------------
# OpenAI SSE helpers
# ---------------------------------------------------------------------------

def _sse(chat_id, created, delta, finish_reason=None):
    chunk = {
        "id": chat_id, "object": "chat.completion.chunk", "created": created,
        "model": MODEL_ID,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


def stream_openai_turn(chat_id, created, events):
    """Live OpenAI-format SSE from the proxy's turn events (mirrors the Anthropic path)."""
    yield _sse(chat_id, created, {"role": "assistant", "content": ""})
    calls = []
    for kind, val in events:
        if kind == "text":
            if val:
                yield _sse(chat_id, created, {"content": val})
        elif kind == "calls":
            calls = val or []
            break
        elif kind == "end":
            break

    if calls:
        openai_calls = [to_openai_tool_call(c, f"call_{uuid.uuid4().hex[:12]}") for c in calls]
        for idx, oc in enumerate(openai_calls):
            yield _sse(chat_id, created, {"tool_calls": [{
                "index": idx, "id": oc["id"], "type": "function",
                "function": {"name": oc["function"]["name"], "arguments": ""},
            }]})
            args = oc["function"]["arguments"]
            for i in range(0, len(args), 128):
                yield _sse(chat_id, created, {"tool_calls": [{
                    "index": idx, "function": {"arguments": args[i:i + 128]},
                }]})
        yield _sse(chat_id, created, {}, finish_reason="tool_calls")
    else:
        yield _sse(chat_id, created, {}, finish_reason="stop")
    yield "data: [DONE]\n\n"


# NB: no "Connection" / "Keep-Alive" here — those are hop-by-hop headers a WSGI app must
# not set (PEP 3333); waitress rejects them with an AssertionError. The server manages the
# connection. X-Accel-Buffering:no disables proxy buffering so SSE streams promptly.
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class _CollapseDoubledV1:
    """
    WSGI middleware that collapses a doubled `/v1/v1/` path prefix to `/v1/`.

    Tolerates a base URL written with a trailing /v1: clients (Claude Code, some OpenAI
    SDKs) append their own /v1/... path, so a base of http://host:5051/v1 produces
    /v1/v1/messages. This runs BEFORE Flask routing (a before_request hook is too late —
    Flask matches the route first), so the rewritten path is what gets matched.
    """

    def __init__(self, wsgi_app):
        self._app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        while path.startswith("/v1/v1/"):
            path = path[len("/v1"):]
        environ["PATH_INFO"] = path
        return self._app(environ, start_response)


app.wsgi_app = _CollapseDoubledV1(app.wsgi_app)

# Cap buffered request bodies. The whole body is read into memory to translate it, so an
# unbounded size was a memory-exhaustion path; Flask returns 413 past this limit.
app.config["MAX_CONTENT_LENGTH"] = settings.MAX_REQUEST_BYTES


@app.errorhandler(413)
def _too_large(_e):
    # Read the live config rather than settings, so the message matches the limit actually
    # in force (tests and embedders may override it).
    limit = app.config.get("MAX_CONTENT_LENGTH", settings.MAX_REQUEST_BYTES)
    return jsonify({"type": "error", "error": {
        "type": "invalid_request_error",
        "message": f"request body exceeds {limit} bytes",
    }}), 413


@app.errorhandler(Exception)
def _unhandled(e):
    """
    Convert any unhandled exception into the Anthropic error shape.

    Flask's default HTML 500 page is unparseable to Claude Code, which surfaces it as an
    opaque failure. A JSON error at least tells the user what happened.
    """
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    logger.exception("unhandled error on %s", request.path)
    return jsonify({"type": "error", "error": {
        "type": "api_error", "message": f"proxy error: {e}",
    }}), 500


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

# Claude Code probes /v1/models for the exact model id it's configured with and refuses
# to start if it's absent. The proxy ignores the model field entirely (everything routes
# to DeepSeek), so we advertise the common Claude ids alongside deepseek-chat. Add more
# here if Claude Code is pointed at a different model string.
_ADVERTISED_MODELS = [
    MODEL_ID,
    "claude-opus-4-8", "claude-opus-4-8[1m]",
    "claude-opus-4-7", "claude-sonnet-5", "claude-haiku-4-5",
    "claude-3-5-haiku-20241022",  # Claude Code's small/background model
]


@app.route("/v1/models", methods=["GET"])
def list_models():
    return jsonify({"object": "list", "data": [
        {"id": m, "object": "model", "created": 1686935002, "owned_by": "deepseek-proxy"}
        for m in _ADVERTISED_MODELS
    ]})


@app.route("/v1/models/<path:model_id>", methods=["GET"])
def get_model(model_id):
    # Claude Code may GET a specific model to confirm it exists — always affirm.
    return jsonify({"id": model_id, "object": "model", "created": 1686935002,
                    "owned_by": "deepseek-proxy"})


@app.route("/v1/messages/count_tokens", methods=["POST"])
def count_tokens():
    # The web endpoint has no token accounting; Claude Code only needs a number back.
    data = request.get_json(force=True, silent=True) or {}
    approx = len(json.dumps(data.get("messages", []))) // 4
    return jsonify({"input_tokens": max(approx, 1)})


@app.route("/v1/chat/completions", methods=["POST"])
def chat_completions():
    data = request.get_json(force=True, silent=True) or {}
    messages = data.get("messages", [])
    tools = data.get("tools")
    stream = data.get("stream", False)
    req_model = data.get("model", "")

    if not messages:
        return jsonify({"error": {"message": "no messages provided"}}), 400

    chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    if stream:
        def _events():
            try:
                for ev in run_turn_stream(messages, tools, model=req_model):
                    yield ev
            except Exception as e:
                logger.exception("run_turn_stream failed")
                yield ("text", f"[proxy error] {e}")
                yield ("end", "")

        return Response(stream_openai_turn(chat_id, created, _events()),
                        content_type="text/event-stream", headers=SSE_HEADERS)

    # Non-streaming from here (the streaming path returned above).
    try:
        text, calls = run_turn(messages, tools, model=req_model)
    except Exception as e:
        logger.exception("run_turn failed")
        return jsonify(_completion_body(chat_id, created, f"[proxy error] {e}", None)), 200

    if calls:
        return jsonify(_completion_body(chat_id, created, None, calls)), 200
    return jsonify(_completion_body(chat_id, created, text, None)), 200


def _completion_body(chat_id, created, text, calls):
    if calls:
        openai_calls = [to_openai_tool_call(c, f"call_{uuid.uuid4().hex[:12]}") for c in calls]
        message = {"role": "assistant", "content": None, "tool_calls": openai_calls}
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": text or ""}
        finish = "stop"
    return {
        "id": chat_id, "object": "chat.completion", "created": created, "model": MODEL_ID,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.route("/v1/messages", methods=["POST"])
def anthropic_messages():
    """Anthropic Messages API endpoint — lets Claude Code use DeepSeek as its provider."""
    data = request.get_json(force=True, silent=True) or {}
    model = data.get("model", MODEL_ID)
    stream = data.get("stream", False)

    # One-shot capture of what Claude Code actually sends (headers + metadata + model),
    # to design a stable conversation key. Enable with DEEPSEEK_DEBUG=1.
    if os.getenv("DEEPSEEK_DEBUG"):
        _debug_request_meta(data, dict(request.headers), request.args.to_dict())

    messages, tools = anthropic_api.anthropic_to_internal(data)
    if not messages:
        return jsonify({"type": "error",
                        "error": {"type": "invalid_request_error", "message": "no messages"}}), 400

    conversation_id = anthropic_api.conversation_id_from_metadata(data)

    if stream:
        # Real incremental streaming: text reaches Claude Code as DeepSeek writes it, and a
        # tool call is emitted as soon as it is parsed. Errors raised mid-generation are
        # converted to a text delta so the client always sees a well-formed SSE sequence
        # (an exception escaping the generator would truncate the stream instead).
        def _events():
            try:
                for ev in run_turn_stream(messages, tools,
                                          conversation_id=conversation_id, model=model):
                    yield ev
            except Exception as e:
                logger.exception("run_turn_stream failed (anthropic)")
                yield ("text", f"[proxy error] {e}")
                yield ("end", "")

        return Response(anthropic_api.stream_anthropic_turn(model, _events()),
                        content_type="text/event-stream", headers=SSE_HEADERS)

    try:
        text, calls = run_turn(messages, tools, conversation_id=conversation_id, model=model)
    except Exception as e:
        logger.exception("run_turn failed (anthropic)")
        text, calls = f"[proxy error] {e}", []

    return jsonify(anthropic_api.build_anthropic_message(model, text, calls)), 200


@app.route("/health", methods=["GET"])
def health():
    """
    Liveness/readiness probe.

    Returns 503 while the browser session is still warming up so a supervisor or `wait-for`
    script can tell "starting" from "ready" — a flat 200 made a not-yet-logged-in proxy look
    healthy, and the first real request then paid the whole login cost or failed outright.
    """
    ready = _client is not None
    info = {
        "status": "ok" if ready else "starting",
        "client_ready": ready,
        "uptime_seconds": round(time.time() - _STARTED_AT, 1),
        "requests": dict(_metrics),
    }
    try:
        if ready:
            pool = getattr(_client.session, "_pow_pool", None)
            if pool is not None:
                info["pow_pool_ready"] = pool._count_valid()
        info["tracked_conversations"] = len(_tracker._convs)
    except Exception as e:
        logger.debug("health detail failed: %s", e)
    return jsonify(info), (200 if ready else 503)


@app.route("/sessions", methods=["GET"])
def list_sessions():
    """
    The resume mapping, inspectable: which Claude Code session maps to which DeepSeek chat.

    `claude --resume` works because Claude Code reuses its `metadata.user_id` session id
    across restarts, and the proxy persists that key -> DeepSeek session binding. This
    endpoint makes that state visible instead of only inferable from logs.
    """
    convs = _tracker.list_conversations()
    return jsonify({
        "count": len(convs),
        "ttl_seconds": settings.CONVERSATION_TTL_SECONDS,
        "sessions": convs,
    })


@app.route("/sessions/<path:key>", methods=["DELETE"])
def forget_session(key):
    """Drop one mapping so the next request for it starts a fresh DeepSeek chat."""
    # Accept either the raw session id or the stored `cid:` form.
    candidates = [key, f"cid:{key}"] if not key.startswith("cid:") else [key]
    removed = [k for k in candidates if _tracker.forget(k)]
    if not removed:
        return jsonify({"error": "no such session", "key": key}), 404
    logger.info("forgot conversation mapping(s): %s", removed)
    return jsonify({"forgotten": removed})


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def shutdown(signum=None, _frame=None):
    """
    Release the browser and PoW threads before exiting.

    Without this, SIGTERM/SIGINT killed the Python process and left the Playwright Chromium
    running: each restart orphaned another browser holding memory and a lock on the shared
    persistent profile (verified — 7 stray Chromium processes accumulated during testing).
    Registered for both signals and atexit, and guarded so it only runs once.
    """
    global _client
    if _SHUTDOWN.is_set():
        return
    _SHUTDOWN.set()
    if signum:
        logger.info("received signal %s — shutting down", signum)
    client, _client = _client, None
    if client is not None:
        try:
            client.session.close()
            logger.info("browser session closed")
        except Exception as e:
            logger.warning("error closing browser session: %s", e)
    try:
        _tracker.close()
    except Exception:
        pass
    if signum:
        # Exit non-zero-free: a signal-initiated stop is a normal shutdown.
        os._exit(0)


_SHUTDOWN = threading.Event()


if __name__ == "__main__":
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    port = settings.PROXY_PORT
    host = settings.PROXY_HOST

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    atexit.register(shutdown)

    print(f"\n  DeepBridge proxy → http://{host}:{port}")
    if host not in ("127.0.0.1", "localhost"):
        print("  WARNING: bound to a non-loopback interface. This endpoint has NO auth and\n"
              "           drives your logged-in DeepSeek account — put auth in front of it.")
    print("\n  Warming up browser session (login may open a window)...")

    def _warmup():
        try:
            get_client()
            print("  [ready] DeepSeek session active\n")
        except Exception as e:
            # Do not die: /health reports 503 until a later request succeeds in warming up,
            # which is recoverable (e.g. the user solves a CAPTCHA and retries).
            print(f"  [error] warmup failed: {e}\n")
            logger.error("warmup failed: %s", e)

    threading.Thread(target=_warmup, daemon=True).start()

    # Prefer a production WSGI server (waitress: pure-Python, real concurrency) over
    # Flask's single-threaded dev server. Fall back to app.run if waitress isn't installed.
    try:
        from waitress import serve
        print(f"  Serving via waitress (threads={settings.SERVER_THREADS})\n")
        serve(app, host=host, port=port, threads=settings.SERVER_THREADS,
              channel_timeout=300)
    except ImportError:
        print("  waitress not installed — using Flask dev server (pip install waitress)\n")
        app.run(host=host, port=port, debug=False, threaded=True)
