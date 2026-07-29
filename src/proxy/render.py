"""
Render opencode message turns into the single `prompt` string DeepSeek expects per call.

DeepSeek's web `chat()` takes one prompt at a time and keeps prior context server-side
(via parent_message_id). So for a continuation we only render the NEW turns, and we do
NOT replay the assistant's own previous tool_call — DeepSeek already produced that text
(it is the parent message). What DeepSeek needs to see next is the tool RESULT.
"""
import json
from typing import Any, Dict, List

from src.proxy.tool_protocol import format_tool_result

Message = Dict[str, Any]

# Repeated as the final line of every prompt so the tool format is the freshest thing the
# model sees, even after a huge CLAUDE.md / system-reminder in the user turn.
#
# NB: this deliberately PERMITS a short sentence before a tool call. The proxy streams that
# prose to the client live and hides the XML, so narration is useful context rather than a
# wasted turn. (The old footer banned any text before the tags — a workaround for the
# buffered era, when nothing reached the user until the whole reply landed. It had the side
# effect of suppressing explanations the user explicitly asked for.) What must still be
# avoided is narrating INSTEAD of acting, and inventing a tool's result.
_PROTOCOL_FOOTER = (
    "[REMINDER] To use a tool, emit the XML call exactly as specified — e.g. "
    "<Read><file_path>/abs/path</file_path></Read> or <Bash><command>ls</command></Bash>. "
    "Tool names are case-sensitive. You may write at most ONE short sentence before the "
    "call to say what you are doing; put nothing after the closing tag. Never describe an "
    "action without also emitting its tool call — the environment acts only on the call. "
    "Never write a tool's result yourself; stop after the call and wait for it. Do NOT use "
    "JSON/function-call syntax like Read({...}). Answer in plain text only when NO tool is "
    "needed."
)

# Used INSTEAD of the footer above when the turn ends with a tool result. Verified against
# the live endpoint: given only the tool-calling reminder, DeepSeek would frequently re-issue
# the SAME call it had just received the result for, because nothing in the prompt framed the
# result as something to consume. Leading with "you already have the result" fixes that.
_RESULT_FOOTER = (
    "[REMINDER] The tool result above is REAL and is already yours — do not run that tool "
    "again for the same information. Use the result to answer. If the task is now complete, "
    "reply in plain text with the answer and NO tool call. Only call another tool if you "
    "still need genuinely different information, and never repeat a call you already made."
)


def _render_tool_call_as_xml(tool_calls: List[Dict[str, Any]]) -> str:
    """Render assistant tool_calls back into the XML the model would have emitted.

    Needed when replaying history to a FRESH DeepSeek session: the model has no memory
    of making the call, so the transcript must show the call before its result or the
    model re-issues it.
    """
    blocks = []
    for tc in tool_calls:
        fn = tc.get("function", {})
        name = fn.get("name", "")
        if not name:
            continue
        try:
            args = json.loads(fn.get("arguments", "") or "{}")
        except (json.JSONDecodeError, TypeError):
            args = {}
        inner = "".join(
            f"<{k}>{v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}</{k}>"
            for k, v in args.items()
        )
        blocks.append(f"<{name}>{inner}</{name}>")
    return "\n".join(blocks)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p.get("text", "") for p in content
            if isinstance(p, dict) and (p.get("type") == "text" or "text" in p)
        )
    return "" if content is None else str(content)


def _arg_hint(arguments: str) -> str:
    """Best-effort short label for a tool result header (first string arg value)."""
    try:
        obj = json.loads(arguments) if isinstance(arguments, str) else (arguments or {})
    except (json.JSONDecodeError, TypeError):
        return ""
    for v in obj.values():
        if isinstance(v, str) and v:
            return v if len(v) <= 80 else v[:80]
    return ""


def render_turns(new_turns: List[Message], is_new_session: bool, system_prompt: str) -> str:
    """
    Fold the new turns into one prompt string.

    On a NEW session we prepend the system prompt (tool teaching + upstream system text)
    once — DeepSeek web has no separate system role, so it rides in the first prompt.
    """
    # Map assistant tool_call id -> (name, arg_hint) so we can label tool results.
    call_meta: Dict[str, tuple] = {}
    for m in new_turns:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                call_meta[tc.get("id", "")] = (fn.get("name", "tool"), _arg_hint(fn.get("arguments", "")))

    parts: List[str] = []
    for m in new_turns:
        role = m.get("role")
        if role == "user":
            t = _text(m.get("content"))
            if t:
                parts.append(t)
        elif role == "tool":
            cid = m.get("tool_call_id", "")
            name, hint = call_meta.get(cid, (m.get("name", "tool"), ""))
            parts.append(format_tool_result(name, hint, _text(m.get("content"))))
        elif role == "assistant":
            t = _text(m.get("content"))
            if t:
                parts.append(t)
            # Replay the assistant's tool call as XML ONLY on a fresh session, so the
            # replayed transcript shows the call before its result. On a true
            # continuation DeepSeek already emitted this call (it is the parent
            # message); re-sending it as a user turn would look like the user issuing
            # tool calls, so we send only the result and let session state carry the call.
            if is_new_session and m.get("tool_calls"):
                xml = _render_tool_call_as_xml(m["tool_calls"])
                if xml:
                    parts.append(xml)
        # system messages are handled via system_prompt, not here.

    body = "\n\n".join(p for p in parts if p)

    # Pick the footer by what this turn actually delivers. A turn whose LAST content is a
    # tool result needs to be told to consume it; anything else needs the call-format rules.
    last_role = next((m.get("role") for m in reversed(new_turns)
                      if m.get("role") in ("user", "tool", "assistant")), None)
    footer = _RESULT_FOOTER if last_role == "tool" else _PROTOCOL_FOOTER

    if is_new_session and system_prompt:
        head = f"{system_prompt}\n\n---\n\n{body}" if body else system_prompt
        # The user turn can carry a huge CLAUDE.md / system-reminder that buries the tool
        # protocol stated above it. Repeat a compact, authoritative reminder as the LAST
        # thing the model reads, so recency reinforces the format rather than fighting it.
        return f"{head}\n\n{footer}"
    # Continuation turns: DeepSeek already has the protocol in session context, but a
    # one-line reminder keeps it on-format across long tool loops.
    return f"{body}\n\n{footer}" if body else body
