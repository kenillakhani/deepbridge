"""
Turn orchestration: run one client request against DeepSeek.

This is the translation core, and it is deliberately transport-agnostic — it knows nothing
about Flask, SSE framing, or which wire format the caller speaks. Routes hand it internal
(OpenAI-shaped) messages and consume either a buffered result or a stream of events.

Two entry points, sharing all setup via `prepare_turn`:

  run_turn         -> (text, calls)          buffered; used for non-streaming requests
  run_turn_stream  -> yields turn events     the real path for Claude Code

`run_turn_stream` is what makes output feel live. The buffered path could only decide
"text or tool call" after DeepSeek's ENTIRE reply arrived, so nothing reached the user until
the model finished and a mid-reply tool call could not be acted on. The streaming path
forwards visible text as it is written, converts a tool call into a native tool_use block the
moment it parses, and abandons the rest of the upstream read (anything after a complete call
can only be the model inventing that tool's result).
"""
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from src.proxy.render import render_turns
from src.proxy.tool_filter import filter_tools, summarize_filter
from src.proxy.tool_protocol import (
    ToolCall,
    build_tool_system_prompt,
    parse_tool_calls,
    strip_thinking,
    visible_prefix,
)
from src.proxy import aux_requests
from src.deepbridge.core import recovery
from src.deepbridge.core.attachments import upload_attachments

logger = logging.getLogger(__name__)

# Event kinds yielded by run_turn_stream.
TEXT = "text"      # visible assistant text, safe to show now
CALLS = "calls"    # parsed tool calls; terminal for this turn
END = "end"        # turn finished as plain text; payload is the full visible text


@dataclass
class TurnContext:
    """Everything needed to talk to DeepSeek for one turn."""
    client: Any
    tools: Optional[List[Dict[str, Any]]]
    plan: Any
    prompt: str
    session_id: str
    parent_id: Optional[Any]
    ref_file_ids: List[str] = field(default_factory=list)
    model_type: str = "default"
    extra_headers: Dict[str, str] = field(default_factory=dict)
    messages: List[Dict[str, Any]] = field(default_factory=list)

    def chat_kwargs(self) -> Dict[str, Any]:
        """The keyword arguments common to every chat call for this turn."""
        return {
            "chat_session_id": self.session_id,
            "parent_message_id": self.parent_id,
            "thinking_enabled": False,
            "search_enabled": False,
            "ref_file_ids": self.ref_file_ids or None,
            "model_type": self.model_type,
            "extra_headers": self.extra_headers or None,
        }


def prepare_turn(service, messages, tools, conversation_id=None, model="") -> Tuple[str, Any]:
    """
    Shared setup for both turn paths.

    Returns ("aux", text) when the request was a Claude Code housekeeping call answered
    locally, otherwise ("go", TurnContext).
    """
    # Short-circuit auxiliary requests (title generation, autocomplete, quota probes) BEFORE
    # any DeepSeek work: each would otherwise cost a chat plus a 2-4s PoW solve.
    upstream_system = " ".join(
        (m.get("content") if isinstance(m.get("content"), str) else "")
        for m in messages if m.get("role") == "system"
    )
    aux = aux_requests.classify_and_answer(messages, upstream_system, model=model)
    if aux is not None:
        logger.info("aux request short-circuited (%d chars)", len(aux))
        service.count("aux_short_circuited")
        return "aux", aux

    # A client with many MCP servers sends 300-400 tools. DeepSeek cannot pick from that many
    # and the catalog drowns the task, so keep the core tools plus any MCP server mentioned.
    if tools:
        convo_text = " ".join(
            (m.get("content") if isinstance(m.get("content"), str) else "")
            for m in messages
        )
        original = tools
        tools = filter_tools(tools, convo_text)
        if len(tools) != len(original):
            logger.info(summarize_filter(original, tools))

    system_prompt = build_tool_system_prompt(tools) if tools else ""
    plan = service.tracker.plan_turn(messages, system_prompt,
                                     conversation_id=conversation_id)

    prompt = render_turns(plan.new_turns, plan.is_new_session, plan.system_prompt)
    if not prompt.strip():
        return "aux", ""

    client = service.get_client()

    # Resolve the DeepSeek session: resume the tracked one, or open a fresh chat.
    if plan.is_new_session or not plan.prior_session_id:
        session_id = client.create_session()
        parent_id = None
    else:
        session_id = plan.prior_session_id
        parent_id = plan.prior_parent_id

    ref_file_ids, model_type, extra_headers = upload_attachments(client, plan.new_turns)

    service.count("deepseek_turns")
    service.count("new_deepseek_sessions" if plan.is_new_session
                  else "resumed_deepseek_sessions")

    return "go", TurnContext(
        client=client, tools=tools, plan=plan, prompt=prompt,
        session_id=session_id, parent_id=parent_id,
        ref_file_ids=ref_file_ids, model_type=model_type,
        extra_headers=extra_headers, messages=messages,
    )


class _Emitter:
    """
    Tracks how much of the visible text has already been sent to the client.

    `visible_prefix` withholds tool-call XML, <thinking> blocks (closed or not) and trailing
    partial tags, and REMOVES interior thinking blocks — so progress must be tracked by the
    length of visible text produced, not by an offset into the raw buffer.
    """

    def __init__(self, tools):
        self._tools = tools or []
        self._sent = 0
        self._started = False

    @property
    def sent(self) -> int:
        return self._sent

    def next_chunk(self, raw: str) -> Optional[str]:
        """The not-yet-sent visible text for `raw`, or None if there is nothing new."""
        vis = visible_prefix(raw, self._tools)
        if len(vis) <= self._sent:
            return None
        chunk = vis[self._sent:]
        self._sent = len(vis)
        if self._started:
            return chunk
        # Suppress leading whitespace-only output (left where a <thinking> block was
        # stripped) so the client's first delta is real content.
        if not chunk.strip():
            return None
        self._started = True
        return chunk.lstrip()

    def remaining(self, full_visible: str) -> Optional[str]:
        """Any visible text still unsent once the turn is complete."""
        if len(full_visible) <= self._sent:
            return None
        return full_visible[self._sent:]


def run_turn_stream(service, messages, tools, conversation_id=None,
                    model="") -> Iterator[Tuple[str, Any]]:
    """
    Stream one turn, yielding (TEXT, delta) / (CALLS, calls) / (END, full_text).

    The session mapping is committed in a `finally`, because the client can disconnect
    mid-stream (pressing Esc closes this generator with GeneratorExit) and the DeepSeek
    parent_message_id learned during the turn must not be lost — otherwise the next turn
    cannot chain onto the cached server-side context and silently starts over.
    """
    kind, payload = prepare_turn(service, messages, tools, conversation_id, model)
    if kind == "aux":
        yield (END, payload)
        return

    ctx: TurnContext = payload
    tools = ctx.tools
    client = ctx.client
    emitter = _Emitter(tools)
    raw = ""
    calls: List[ToolCall] = []
    parent = ctx.parent_id
    found: Dict[str, Any] = {"calls": []}

    def should_stop(text_so_far: str) -> bool:
        """Stop reading upstream as soon as a complete tool call exists."""
        if not tools:
            return False
        parsed = parse_tool_calls(text_so_far, tools)
        if parsed:
            found["calls"] = parsed
            return True
        return False

    refusal = None      # a stated DeepSeek refusal (e.g. rate limit) to report verbatim

    try:
        for ev, val in client.chat_stream(
            ctx.prompt, should_stop=(should_stop if tools else None), **ctx.chat_kwargs()
        ):
            if ev == "delta":
                raw += val
                chunk = emitter.next_chunk(raw)
                if chunk:
                    yield (TEXT, chunk)
            elif val is not None:
                if val.id == "error":
                    # DeepSeek stated why it produced nothing (rate limit, etc.). Report it
                    # rather than retrying into the same condition or returning silence.
                    refusal = val.choices[0].message.content or ""
                elif val.message_id:
                    parent = val.message_id

        if refusal:
            logger.warning("DeepSeek refused the request: %s", refusal[:120])
            service.count("deepseek_refusals")
            yield (TEXT, refusal)
            yield (END, refusal)
            return

        # Closed having produced nothing, with no stated reason: retry once, since this is
        # usually transient.
        if not raw.strip():
            logger.warning("empty DeepSeek reply — retrying once")
            time.sleep(1.5)
            retry_raw = ""
            for ev, val in client.chat_stream(
                ctx.prompt, should_stop=(should_stop if tools else None), **ctx.chat_kwargs()
            ):
                if ev == "delta":
                    retry_raw += val
                    chunk = emitter.next_chunk(retry_raw)
                    if chunk:
                        yield (TEXT, chunk)
                elif val is not None:
                    if val.id == "error":
                        refusal = val.choices[0].message.content or ""
                    elif val.message_id:
                        parent = val.message_id
            raw = retry_raw
            if refusal and not raw.strip():
                logger.warning("DeepSeek refused on retry: %s", refusal[:120])
                service.count("deepseek_refusals")
                yield (TEXT, refusal)
                yield (END, refusal)
                return

        calls = found["calls"] or (parse_tool_calls(raw, tools) if tools else [])

        # The model narrated an action but emitted no call: re-prompt once on the same
        # session, demanding the call.
        if tools and not calls and recovery.looks_like_tool_intent(raw):
            logger.info("no tool call but intent narrated — re-prompting")
            follow_raw = ""
            for ev, val in client.chat_stream(
                recovery.REPROMPT, chat_session_id=ctx.session_id,
                parent_message_id=parent, thinking_enabled=False, search_enabled=False,
                should_stop=lambda t: bool(parse_tool_calls(t, tools)),
            ):
                if ev == "delta":
                    follow_raw += val
                elif val is not None and val.message_id:
                    parent = val.message_id
            retry_calls = parse_tool_calls(follow_raw, tools)
            if retry_calls:
                calls = retry_calls          # supersedes the narration already streamed
            elif follow_raw and not strip_thinking(raw).strip():
                # Nothing visible was shown yet — surface the retry's text instead.
                extra = strip_thinking(follow_raw).strip()
                if extra:
                    yield (TEXT, extra)
                    raw = follow_raw

        service.debug.dump_turn(ctx.messages, tools, ctx.plan, ctx.prompt, raw, calls)

        if calls:
            yield (CALLS, calls)
            return

        full_visible = strip_thinking(raw).strip()
        tail = emitter.remaining(full_visible)
        if tail:
            yield (TEXT, tail)
        yield (END, full_visible)
    finally:
        # Runs on normal completion AND on client disconnect, so a partially completed turn
        # still records the DeepSeek session and parent it reached.
        try:
            service.tracker.commit(ctx.plan, ctx.session_id, parent)
        except Exception as e:
            logger.warning("commit failed: %s", e)


def run_turn(service, messages, tools, conversation_id=None,
             model="") -> Tuple[str, List[ToolCall]]:
    """
    Buffered variant: returns (text, calls) where exactly one is meaningful.

    Retained for non-streaming requests. Claude Code streams, so this is the secondary path.
    """
    kind, payload = prepare_turn(service, messages, tools, conversation_id, model)
    if kind == "aux":
        return payload, []

    ctx: TurnContext = payload
    tools = ctx.tools
    client = ctx.client

    resp = client.chat(ctx.prompt, **ctx.chat_kwargs())
    raw = resp.choices[0].message.content or ""
    parent = resp.message_id if resp.id != "error" else None
    if resp.id == "error":
        # A stated refusal (rate limit, upstream error): report it and do not chain onto it.
        service.tracker.commit(ctx.plan, ctx.session_id, parent)
        service.count("deepseek_refusals")
        return raw, []
    calls = parse_tool_calls(raw, tools) if tools else []

    if tools and not calls and recovery.looks_like_tool_intent(raw):
        logger.info("no tool call but intent narrated — re-prompting")
        followup = client.chat(
            recovery.REPROMPT, chat_session_id=ctx.session_id,
            parent_message_id=parent, thinking_enabled=False, search_enabled=False,
        )
        raw2 = followup.choices[0].message.content or ""
        calls2 = parse_tool_calls(raw2, tools)
        if calls2:
            raw, calls = raw2, calls2
        else:
            raw = raw2 or raw
        parent = followup.message_id or parent

    service.tracker.commit(ctx.plan, ctx.session_id, parent)
    service.debug.dump_turn(ctx.messages, tools, ctx.plan, ctx.prompt, raw, calls)

    if calls:
        return "", calls
    return strip_thinking(raw).strip(), []
