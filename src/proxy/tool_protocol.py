"""
Prompt-based tool-calling protocol for DeepSeek-V3 (which has no native function calling).

Claude Code does NATIVE tool calling: it sends `tools`, expects `tool_use` blocks back, and
runs the agentic loop itself. DeepSeek's web endpoint only takes text and returns text, so
this module bridges the two:

  1. Turn Claude Code's tool schemas into an XML tool-teaching prompt  -> build_tool_system_prompt()
  2. Parse XML tool calls out of DeepSeek's text reply                 -> parse_tool_calls()
  3. Format an executed tool's result as a DeepSeek user turn          -> format_tool_result()
  4. Decide how much of a partial stream is safe to show the user      -> visible_prefix()

XML tags (Cline/Roo-Code style) are used rather than JSON because they degrade far more
gracefully for a mid-tier model: each parameter is independently delimited, file content
between <content>...</content> needs no escaping, and partial or prose-wrapped output can be
located rather than requiring byte-perfect JSON.
"""
import re
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    name: str
    arguments: Dict[str, Any]


# ---------------------------------------------------------------------------
# 1. System prompt generation
# ---------------------------------------------------------------------------

_PREAMBLE = """\
You are a coding agent operating through a tool-use protocol. You act by emitting tool
calls as XML; the environment runs each tool and returns its result in the next message.

# Tool-call format
Emit a tool call as XML. The tool name is the outer tag; each parameter is its own inner
tag. Emit EXACTLY ONE tool call per message and write nothing after the closing tag. Do
NOT predict, invent, or write a tool's result yourself — wait for it in the next message.
Tool and parameter names are CASE-SENSITIVE — copy them exactly as written below.

Example:
<Read><file_path>/abs/path/src/main.py</file_path></Read>

Rules that matter most:
- Put the value directly between the tags. Never wrap it in quotes or a ``` fence.
- A value may span multiple lines and may contain code, `<`, `>`, or XML — send it VERBATIM
  and do NOT escape anything (no &lt; / &amp;).
- For a parameter whose type is array or object, put JSON inside the tag:
  <TodoWrite><todos>[{"content": "Fix bug", "status": "pending"}]</todos></TodoWrite>
- Paths should be absolute.

# Available tools
"""

_GUIDELINES = """\

# Guidelines
1. Think first in a <thinking>...</thinking> block: pick the single best tool and confirm
   you have every REQUIRED parameter. If a required parameter is missing and cannot be
   inferred, ask the user for it in plain text instead of calling the tool.
2. Use exactly one tool per message. Never assume a tool's outcome — each step must be
   based on the actual result of the previous step.
3. You may write ONE short sentence before the tool call explaining what you are about to
   do — the user sees it. Then emit the call and stop; write nothing after the closing tag.
   Never describe an action without also emitting its call, and never write the result
   yourself: wait for it in the next message.
4. When the task is fully complete, reply with a normal text message (no tool call)
   summarizing what you did. A plain text reply with no tool call ends your turn.
"""

# Appended only when DeepSeek's own web search ran for this turn.
_SEARCH_ACTIVE = """\

# Web results are already available
Live web search results for this request are already in your context. Answer from them
directly.

Do NOT call WebSearch or WebFetch for this request — the search has already happened, and
calling it would repeat work you can already see. Cite the URLs from the results you were
given. Other tools are unaffected: if the task also needs to read or edit a file, call that
tool as normal.
"""


def _describe_params(schema: Dict[str, Any]) -> List[str]:
    """Render a JSON-Schema parameter object into human-readable lines."""
    props = (schema or {}).get("properties", {}) or {}
    required = set((schema or {}).get("required", []) or [])
    lines: List[str] = []
    for pname, pdef in props.items():
        pdef = pdef or {}
        ptype = pdef.get("type", "any")
        req = "required" if pname in required else "optional"
        desc = (pdef.get("description") or "").strip().replace("\n", " ")
        if len(desc) > 200:
            desc = desc[:200] + "…"
        suffix = f" — {desc}" if desc else ""
        lines.append(f"  - {pname} ({ptype}, {req}){suffix}")
    return lines


# Tools that do the actual coding work. These get a full entry (description, every
# parameter, a usage skeleton) and, where the shape is easy to get wrong, a worked example.
# Matched by exact name — Claude Code's core tool names are stable across versions.
#
# Everything NOT listed here is still fully supported and callable; it just renders as a
# one-line entry so ~40 tools' worth of prose doesn't bury the protocol. Measured on real
# captures the full catalog is ~37KB of a 143KB prompt, which is why a mid-tier model
# stopped emitting tool calls at all. Keeping this list role-based (not a hardcoded
# allow-list) means a tool absent from our captures — Glob, Grep, TodoWrite — still gets
# tier-1 treatment the moment the client sends it.
_PRIMARY_TOOLS = {
    "Read", "Write", "Edit", "MultiEdit", "NotebookEdit",
    "Bash", "BashOutput", "KillShell",
    "Glob", "Grep", "LS",
    "TodoWrite", "Task", "Agent",
    "WebFetch", "WebSearch",
}

# Worked examples for the tools whose parameter shape a weak model reliably gets wrong.
# Only emitted when the client actually sent that tool.
_TOOL_EXAMPLES = {
    "Edit": (
        "<Edit><file_path>/abs/path/app.py</file_path>"
        "<old_string>def old_name(a, b):</old_string>"
        "<new_string>def new_name(a, b):</new_string></Edit>\n"
        "  old_string must match the file EXACTLY — same indentation, same line breaks —\n"
        "  and must appear exactly once. Include surrounding lines to make it unique.\n"
        "  Do not escape characters and do not add quotes around the value."
    ),
    "Write": (
        "<Write><file_path>/abs/path/new.py</file_path><content>import sys\n\n"
        "def main():\n    print(\"hi\")\n</content></Write>\n"
        "  content is the COMPLETE file text, verbatim, between the tags."
    ),
    "Bash": (
        "<Bash><command>ls -la /abs/path</command></Bash>\n"
        "  One shell command. Do not wrap it in quotes or a ``` fence."
    ),
    "Grep": (
        "<Grep><pattern>def run_turn</pattern><path>/abs/path</path></Grep>"
    ),
    "Glob": (
        "<Glob><pattern>**/*.py</pattern></Glob>"
    ),
    "TodoWrite": (
        "<TodoWrite><todos>[{\"content\": \"Read the config\", \"status\": \"in_progress\", "
        "\"activeForm\": \"Reading the config\"}, {\"content\": \"Fix the bug\", "
        "\"status\": \"pending\", \"activeForm\": \"Fixing the bug\"}]</todos></TodoWrite>\n"
        "  todos is a JSON array — emit real JSON inside the tag."
    ),
}


def _short(text: str, limit: int) -> str:
    """Collapse to one line and hard-cap at `limit` chars on a word boundary."""
    t = (text or "").strip().replace("\n", " ")
    t = re.sub(r"\s+", " ", t)
    if len(t) <= limit:
        return t
    return t[:limit].rsplit(" ", 1)[0] + "…"


def _render_primary(name: str, fn: Dict[str, Any]) -> List[str]:
    """Full entry: description, all parameters, usage skeleton, optional worked example."""
    out = [f"## {name}"]
    desc = _short(fn.get("description"), 300)
    if desc:
        out.append(desc)
    params = fn.get("parameters", {}) or {}
    param_lines = _describe_params(params)
    if param_lines:
        out.append("Parameters:")
        out.extend(param_lines)
    props = params.get("properties", {}) or {}
    required = list((params.get("required") or []))
    # Skeleton shows required params first so the model copies the minimal valid shape.
    ordered = required + [p for p in props if p not in required]
    inner = "".join(f"<{p}>...</{p}>" for p in ordered)
    out.append(f"Usage: <{name}>{inner}</{name}>")
    ex = _TOOL_EXAMPLES.get(name)
    if ex:
        out.append("Example:")
        out.append(ex)
    out.append("")
    return out


def _render_secondary(name: str, fn: Dict[str, Any]) -> str:
    """One-line entry: name, required params, and a very short purpose."""
    params = fn.get("parameters", {}) or {}
    props = params.get("properties", {}) or {}
    required = [p for p in (params.get("required") or []) if p in props]
    shown = required or list(props)[:3]
    sig = "".join(f"<{p}>...</{p}>" for p in shown)
    desc = _short(fn.get("description"), 100)
    line = f"- <{name}>{sig}</{name}>"
    if desc:
        line += f"  — {desc}"
    return line


def build_tool_system_prompt(tools: List[Dict[str, Any]],
                             search_active: bool = False) -> str:
    """
    Build the XML tool-teaching system prompt from OpenAI-format tool defs.

    Tools are rendered in two tiers (see _PRIMARY_TOOLS). Every tool the client sent is
    listed and callable; the tiering only controls how much prompt budget each one gets.

    `search_active` means DeepSeek's own web search is running for this turn, so the model
    already has live results in front of it. Without being told, it still sees WebSearch in
    the catalog and calls it — which sends the client off to search for something already
    answered, costing a round trip and often contradicting the results it just read.
    """
    if not tools:
        return ""

    primary: List[Dict[str, Any]] = []
    secondary: List[Dict[str, Any]] = []
    mcp: List[Dict[str, Any]] = []
    for t in tools:
        fn = t.get("function", t) if isinstance(t, dict) else {}
        name = fn.get("name", "")
        if not name:
            continue
        if name.startswith("mcp__"):
            mcp.append(fn)
        elif name in _PRIMARY_TOOLS:
            primary.append(fn)
        else:
            secondary.append(fn)

    blocks = [_PREAMBLE]

    for fn in primary:
        blocks.extend(_render_primary(fn["name"], fn))

    if secondary:
        blocks.append("## Other available tools")
        blocks.append("Call these with the same XML format when the task needs them:")
        blocks.extend(_render_secondary(fn["name"], fn) for fn in secondary)
        blocks.append("")

    if mcp:
        blocks.append("## Connected integration tools (MCP)")
        blocks.extend(_render_secondary(fn["name"], fn) for fn in mcp)
        blocks.append("")

    blocks.append(_GUIDELINES)
    if search_active:
        blocks.append(_SEARCH_ACTIVE)
    return "\n".join(blocks)


# ---------------------------------------------------------------------------
# 2. Parsing DeepSeek's XML tool calls
# ---------------------------------------------------------------------------

_THINKING_RE = re.compile(r"<thinking>.*?</thinking>", re.DOTALL | re.IGNORECASE)


def strip_thinking(text: str) -> str:
    """Remove <thinking>...</thinking> blocks (internal reasoning, never shown to the user)."""
    return _THINKING_RE.sub("", text or "")


def _param_straddles(text: str, start: int, close_at: int) -> bool:
    """
    True if a `<param>…</param>` pair opens before `close_at` but closes after it.

    That means the candidate tool-close tag at `close_at` sits INSIDE a parameter value
    (e.g. `<old_string>s='</Edit>'</old_string>`), so it is literal text and the tool block
    actually extends further. Scanning starts at `start` (just past the tool's open tag).
    """
    for pm in re.finditer(r"<\s*([a-zA-Z_][\w\-]*)\s*>", text[start:close_at]):
        pname = pm.group(1)
        abs_open_end = start + pm.end()
        cm = re.compile(rf"</\s*{re.escape(pname)}\s*>", re.IGNORECASE).search(text, abs_open_end)
        if cm and cm.start() > close_at:
            return True
    return False


def _find_tool_blocks(text: str, tool_names: List[str]) -> List[tuple]:
    """
    Locate top-level <tool>...</tool> blocks for known tool names, scanning THROUGH prose
    and markdown fences. Whitespace/case tolerant on the tag name. Returns
    [(start_index, name, inner_text), ...] in document order, non-overlapping.

    Matching uses DEPTH COUNTING, not "first open / last close". A tool's parameter value
    can legitimately contain the tool's own tag name (Edit's old_string may hold literal
    `</Edit>` when editing this very protocol), and a reply may contain two calls to the
    SAME tool. Taking the last close tag in the document merged those two calls into one
    corrupted call whose first param swallowed the intervening markup; taking the first
    close truncates a value containing a nested tag. Depth counting is correct for both:
    scan forward tracking nested <name>/</name> pairs and close at depth 0.

    After a block is accepted, scanning resumes AFTER its close tag, so blocks never
    overlap and an inner same-name tag is never re-read as a new call.
    """
    blocks = []
    for name in tool_names:
        open_re = re.compile(rf"<\s*{re.escape(name)}\s*>", re.IGNORECASE)
        close_re = re.compile(rf"</\s*{re.escape(name)}\s*>", re.IGNORECASE)
        pos = 0
        while True:
            m = open_re.search(text, pos)
            if not m:
                break
            candidates = list(close_re.finditer(text, m.end()))
            if not candidates:
                break  # unterminated — incomplete (still streaming); leave it
            # Choose the close tag that ends this call. A value may contain a bare
            # `</Edit>` (editing this protocol's own source), which would close the block
            # early and silently drop every later param. Params delimit the real extent, so
            # prefer the FIRST close that lies after the last well-formed <param>…</param>
            # pair; fall back to the first close when no params are present.
            # Walk candidate closes in order, extending only while a well-formed param pair
            # still STRADDLES the chosen close — that means the close sits inside a value
            # (case: `<old_string>s='</Edit>'</old_string>`) and the block continues.
            # Bounding each probe by the candidate itself (not the last one) keeps two
            # sequential calls to the same tool separate.
            end_of_block = candidates[0]
            for c in candidates:
                end_of_block = c
                straddling = _param_straddles(text, m.end(), c.start())
                if not straddling:
                    break
            blocks.append((m.start(), name, text[m.end():end_of_block.start()],
                           end_of_block.end()))
            pos = end_of_block.end()
    blocks.sort(key=lambda b: b[0])

    # Drop any block that starts inside a previously accepted block's span. Two DIFFERENT
    # tool names can nest (a value containing `<Read>...</Read>`); only the outer is a call.
    pruned = []
    covered_until = -1
    for start, name, inner, end in blocks:
        if start < covered_until:
            continue
        pruned.append((start, name, inner))
        covered_until = end
    return pruned


def _strip_code_fence(s: str) -> str:
    """Unwrap a ```lang ...``` fence the model sometimes puts around a JSON param value."""
    t = s.strip()
    if not t.startswith("```"):
        return s
    body = t[3:]
    nl = body.find("\n")
    if nl == -1:
        return s
    body = body[nl + 1:]
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body


def _coerce_value(raw: str, schema_type: Optional[str] = None) -> Any:
    """
    Turn a param string into the type its JSON Schema declares.

    `schema_type` comes from the tool's real `parameters.properties[name].type`. It is the
    authority, because guessing from the text alone is wrong in both directions for the
    tools that matter most:
      - Edit's `old_string`/`new_string` are STRINGS whose exact bytes must survive. A value
        of "123" or "true" or "[1]" is code, not an int/bool/array — never coerce it.
      - TodoWrite's `todos` is an ARRAY of objects. The model may emit it fenced or with
        single quotes; we must parse it into a real list or the client rejects the call.
    Only when the schema is unknown do we fall back to sniffing the text.
    """
    # Declared string: preserve the value verbatim (no strip, no JSON parse). This is what
    # makes exact-match Edit work.
    if schema_type == "string":
        return raw

    s = raw.strip()
    if s == "":
        return "" if schema_type in (None, "string") else None

    if schema_type in ("array", "object"):
        candidate = _strip_code_fence(s).strip()
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            parsed = None
        if parsed is None:
            # Tolerate Python-ish literals (single quotes, True/False/None) — a weak model
            # emits these often, and dropping the param loses the whole call.
            try:
                import ast
                parsed = ast.literal_eval(candidate)
            except (ValueError, SyntaxError):
                return raw  # keep raw; better a rejected param than a silently empty one
        if schema_type == "array" and not isinstance(parsed, list):
            return [parsed]
        return parsed

    if schema_type == "boolean":
        return s.lower() not in ("false", "0", "no", "")

    if schema_type == "integer":
        try:
            return int(s)
        except ValueError:
            return s

    if schema_type == "number":
        try:
            return float(s)
        except ValueError:
            return s

    # ---- Unknown schema: sniff (legacy behaviour) ----
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if (s[0] == "{" and s[-1] == "}") or (s[0] == "[" and s[-1] == "]"):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return raw
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            return s
    if re.fullmatch(r"-?\d*\.\d+", s):
        try:
            return float(s)
        except ValueError:
            return s
    return raw  # preserve original text (do not strip meaningful leading/trailing ws)


def _param_types(tool_schema: Dict[str, Any]) -> Dict[str, str]:
    """Map param name -> declared JSON Schema type for one tool's parameter object."""
    props = (tool_schema or {}).get("properties", {}) or {}
    out: Dict[str, str] = {}
    for pname, pdef in props.items():
        if not isinstance(pdef, dict):
            continue
        t = pdef.get("type")
        if isinstance(t, list):          # e.g. ["string","null"] — take the first concrete
            t = next((x for x in t if x != "null"), None)
        if isinstance(t, str):
            out[pname] = t
    return out


def _parse_params(inner: str, types: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """
    Extract <param>value</param> pairs from a tool block's inner text.

    Uses the same depth-counting scan as _find_tool_blocks so a value containing its own
    tag name survives, and a repeated param yields separate reads rather than one value
    swallowing everything between the first open and the last close. Last occurrence wins.
    Values are coerced against `types` (the tool's real JSON Schema) when available.
    """
    params: Dict[str, Any] = {}
    types = types or {}
    seen_spans: List[tuple] = []

    for pm in re.finditer(r"<\s*([a-zA-Z_][\w\-]*)\s*>", inner):
        pname = pm.group(1)
        # Skip a tag that sits inside an already-consumed param value.
        if any(a <= pm.start() < b for a, b in seen_spans):
            continue
        open_re = re.compile(rf"<\s*{re.escape(pname)}\s*>", re.IGNORECASE)
        close_re = re.compile(rf"</\s*{re.escape(pname)}\s*>", re.IGNORECASE)
        closes = list(close_re.finditer(inner, pm.end()))
        if not closes:
            continue
        # Depth-count only over the SAME param tag, so a genuinely nested <content><content>
        # resolves correctly. Unlike the tool-level scan, a param's own name appearing inside
        # its value is rare, and the first balanced close is the right answer.
        depth = 1
        cursor = pm.end()
        end_close = None
        while depth > 0:
            nxt_open = open_re.search(inner, cursor)
            nxt_close = close_re.search(inner, cursor)
            if not nxt_close:
                break
            if nxt_open and nxt_open.start() < nxt_close.start():
                depth += 1
                cursor = nxt_open.end()
                continue
            depth -= 1
            cursor = nxt_close.end()
            if depth == 0:
                end_close = nxt_close
        if end_close is None:
            continue
        value = inner[pm.end():end_close.start()]
        params[pname] = _coerce_value(value, types.get(pname))
        seen_spans.append((pm.start(), end_close.end()))
    return params


def _schema_index(tools: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """Map tool name -> {param: declared type} for schema-aware coercion."""
    idx: Dict[str, Dict[str, str]] = {}
    for t in tools or []:
        fn = t.get("function", t) if isinstance(t, dict) else {}
        name = fn.get("name")
        if not name:
            continue
        idx[name] = _param_types(fn.get("parameters", {}) or {})
    return idx


def parse_tool_calls(text: str, tools: List[Dict[str, Any]]) -> List[ToolCall]:
    """
    Parse tool calls out of DeepSeek's raw reply. Only tags matching a declared tool name
    are considered (so prose mentioning `<thing>` never becomes a spurious call).
    """
    tool_names = [
        (t.get("function", t) or {}).get("name")
        for t in (tools or [])
    ]
    tool_names = [n for n in tool_names if n]
    if not tool_names:
        return []

    schemas = _schema_index(tools)
    cleaned = strip_thinking(text)
    calls: List[ToolCall] = []
    for _start, name, inner in _find_tool_blocks(cleaned, tool_names):
        calls.append(ToolCall(name=name, arguments=_parse_params(inner, schemas.get(name))))
    if calls:
        return calls

    # Fallback: DeepSeek (primed by Claude Code's own prompt) sometimes ignores the XML
    # format and emits a native function-call syntax like `Read({"file_path": "..."})` or
    # `bash({"command":"ls"})`. Accept that too rather than dropping the call.
    return _parse_json_calls(cleaned, tool_names)


def first_tool_open_index(text: str, tools: List[Dict[str, Any]]) -> int:
    """
    Index of the earliest position where a declared tool's opening tag begins, or -1.

    Streaming uses this to decide how much of the growing buffer is safe to emit as user-
    visible text: everything BEFORE a tool call is prose the user should see; the call
    itself must never be shown (Claude Code renders it as a tool_use block instead).
    """
    names = [(t.get("function", t) or {}).get("name") for t in (tools or [])]
    best = -1
    for name in [n for n in names if n]:
        m = re.search(rf"<\s*{re.escape(name)}\s*>", text, re.IGNORECASE)
        if m and (best == -1 or m.start() < best):
            best = m.start()
    return best


# A run of text that could still grow into a tool's opening tag (`<`, `<Re`, `<Read`...).
# While the buffer ends with one of these we must HOLD it back rather than stream it, or
# the user sees a stray `<Rea` flicker before it resolves into a tool call.
_PARTIAL_TAG_RE = re.compile(r"<[a-zA-Z_][\w\-]*$|<$")


def visible_prefix(buffer: str, tools: List[Dict[str, Any]]) -> str:
    """
    The portion of a growing stream buffer that is safe to SHOW the user right now.

    Returns the text with <thinking> blocks removed. Callers stream the part of this that
    they have not sent yet. Three things are withheld:
      - a <thinking>…</thinking> block, closed or not (internal reasoning; Claude Code
        renders it as the assistant's answer otherwise — observed leaking verbatim against
        the live endpoint before this existed),
      - everything from a tool call's opening tag onward (it becomes a tool_use block),
      - a trailing partial `<tag` that could still become either of the above.
    """
    tl = buffer.lower()

    # Cut at an unterminated <thinking> — everything after it is internal.
    t_open = tl.rfind("<thinking>")
    if t_open != -1 and tl.find("</thinking>", t_open) == -1:
        buffer = buffer[:t_open]
    else:
        # Hold a partial "<thinki" tail that may still open a thinking block.
        for i in range(len("<thinking>") - 1, 0, -1):
            if tl.endswith("<thinking>"[:i]):
                buffer = buffer[:len(buffer) - i]
                break

    # Cut at a tool call's opening tag.
    idx = first_tool_open_index(buffer, tools)
    if idx != -1:
        buffer = buffer[:idx]
    else:
        m = _PARTIAL_TAG_RE.search(buffer)
        if m:
            buffer = buffer[:m.start()]

    # Drop any COMPLETE thinking blocks that remain inside the safe region.
    return strip_thinking(buffer)


def safe_emit_len(buffer: str, tools: List[Dict[str, Any]]) -> int:
    """Length of the safe-to-emit prefix. Retained for callers that only need the offset."""
    return len(visible_prefix(buffer, tools))


def _parse_json_calls(text: str, tool_names: List[str]) -> List[ToolCall]:
    """Parse `ToolName({...json...})` or `ToolName(...json...)` style calls."""
    name_set = {n.lower(): n for n in tool_names}
    calls: List[ToolCall] = []
    # Match a known tool name followed by ( ... ) — capture the balanced-ish JSON inside.
    for m in re.finditer(r"\b([A-Za-z_][\w-]*)\s*\(\s*(\{.*?\})\s*\)", text, re.DOTALL):
        fn_name = m.group(1)
        canonical = name_set.get(fn_name.lower())
        if not canonical:
            continue
        try:
            args = json.loads(m.group(2))
        except json.JSONDecodeError:
            continue
        if isinstance(args, dict):
            calls.append(ToolCall(name=canonical, arguments=args))
    return calls


# ---------------------------------------------------------------------------
# 3 & 4. OpenAI translation + result formatting
# ---------------------------------------------------------------------------

def format_tool_result(tool_name: str, arg_hint: str, result: str) -> str:
    """
    Format an executed tool result as the DeepSeek user turn, using Cline's
    `[tool for 'arg'] Result:` convention which reads clearly to the model.
    """
    hint = f" for '{arg_hint}'" if arg_hint else ""
    return f"[{tool_name}{hint}] Result:\n{result}"


NO_TOOL_REMINDER = (
    "[system] Your previous message did not contain a valid tool call and the task is not "
    "yet complete. Reply with exactly one tool call in the required XML format, or, if the "
    "task is finished, a plain text summary with no tool call."
)
