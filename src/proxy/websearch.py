"""
Web-search translation: Claude Code's WebSearch/WebFetch tools -> DeepSeek's search toggle.

Claude Code ships two web tools, `WebSearch` and `WebFetch`. Normally the proxy advertises
them like any other tool and the model emits an XML call that Claude Code executes. That
works, but it costs a round trip and DeepSeek's own search is already right there — the web
chat has a `search_enabled` flag that grounds the answer in live results.

So when the client offers a web tool AND the turn actually looks like it needs the web, the
proxy turns DeepSeek's search on for that turn.

Two things make this narrower than it first sounds:

1. **Presence of the tool is necessary but not sufficient.** Claude Code sends its full core
   catalog — WebSearch and WebFetch included — on essentially every request, so gating on
   presence alone would pin search on for the entire session, adding latency to `ls` and
   turning a coding proxy into a search proxy. The trigger is the *latest user turn*: an
   explicit URL, or search-shaped intent.

2. **Only the newest turn is examined.** Scanning conversation history would keep search
   latched on for every later turn once the word "search" appeared anywhere, which is the
   same always-on failure a step removed.

Attachments beat search: DeepSeek rejects file refs when search is on (see
`client._build_payload`), so a turn carrying an image or PDF must not enable it. That
precedence is enforced here, where it can be logged, rather than only silently inside the
client.
"""
import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Claude Code's web tool names. `WebSearch`/`WebFetch` are the client-side tool names; the
# `web_search`/`web_fetch` spellings are the server-tool variants, accepted so a
# non-Claude-Code client using the API-native names is handled too.
WEB_TOOLS = ("websearch", "webfetch", "web_search", "web_fetch")

# Intent markers in the user's latest message. Deliberately about *fetching the world*, not
# about the word "search" alone — "search the codebase for foo" is a Grep, not a web query,
# so bare "search" is not a trigger.
_INTENT = re.compile(
    r"""(?xi)
    \b(
        search \s+ (?:the \s+ )?(?:web|internet|online|google)
      | (?:web|internet|google|online) \s+ search
      | google \s+ (?:for|it)
      | look \s+ (?:it \s+ )? up \s+ online
      | (?:search|look) \s+ online
      | on \s+ the \s+ (?:web|internet)
      | latest \s+ (?:news|release|version|docs?|documentation)
      | current \s+ (?:price|weather|news|version)
      | who \s+ won
      | what'?s \s+ new \s+ in
      | release \s+ notes
      | changelog \s+ for
    )\b
    """
)

# A bare URL or an obvious domain. `WebFetch` exists precisely for these.
_URL = re.compile(
    r"""(?xi)
    (?: https?://\S+ )
    | (?: \bwww\.[a-z0-9-]+\.[a-z]{2,}\b )
    | (?: \b[a-z0-9-]+\.(?:com|org|net|io|dev|ai|co|gov|edu)(?:/\S*)?\b )
    """
)


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    inner = tool.get("function")
    src = inner if isinstance(inner, dict) else tool
    name = src.get("name")
    return name if isinstance(name, str) else ""


def offers_web_tool(tools: Optional[List[Dict[str, Any]]]) -> bool:
    """Whether the client advertised a web search/fetch tool."""
    for t in tools or []:
        if _tool_name(t).lower() in WEB_TOOLS:
            return True
    return False


def latest_user_text(messages: Optional[List[Dict[str, Any]]]) -> str:
    """
    The text of the most recent user turn.

    Tool results arrive with role "tool", so they are skipped — a web page pasted back as a
    tool result must not re-trigger search on the follow-up turn.
    """
    for m in reversed(messages or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                b.get("text", "") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        return ""
    return ""


def wants_web(text: str) -> bool:
    """Whether `text` asks for something that needs the live web."""
    if not text:
        return False
    return bool(_URL.search(text) or _INTENT.search(text))


# DeepSeek's search_results entries are not a documented schema, and the key names have
# varied. Probe several spellings per field rather than committing to one and silently
# rendering blank citations if it changes.
_URL_KEYS = ("url", "link", "href", "source_url")
_TITLE_KEYS = ("title", "name", "site_name", "snippet")


def _first_str(d: Dict[str, Any], keys) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def format_citations(results: Optional[List[Dict[str, Any]]], limit: int = 8) -> str:
    """
    Render DeepSeek's search results as a markdown source list, or "" if there are none.

    DeepSeek grounds its answer in these but does not put the links in the text, so without
    this the user gets web-derived claims with nothing to check them against. Claude Code
    renders markdown, so a plain list needs no protocol support.

    Entries without a URL are skipped — a citation you cannot click is noise — and duplicate
    URLs are collapsed, since DeepSeek often returns the same page more than once.
    """
    if not results:
        return ""

    lines: List[str] = []
    seen = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        url = _first_str(item, _URL_KEYS)
        if not url or url in seen:
            continue
        seen.add(url)
        title = _first_str(item, _TITLE_KEYS) or url
        # Keep titles on one line; some results carry a whole snippet in the title field.
        title = " ".join(title.split())
        if len(title) > 120:
            title = title[:117] + "…"
        lines.append(f"- [{title}]({url})")
        if len(lines) >= limit:
            break

    if not lines:
        return ""
    return "\n".join(["", "---", "**Sources**", *lines])


def _env_flag(name: str) -> Optional[bool]:
    """Tri-state env flag: True, False, or None when unset/unparseable."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return None
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    logger.warning("ignoring %s=%r — expected a boolean", name, raw)
    return None


def plan(messages: Optional[List[Dict[str, Any]]],
         tools: Optional[List[Dict[str, Any]]],
         has_attachments: bool = False) -> Dict[str, Any]:
    """
    Decide whether DeepSeek's search should run for this turn.

    Returns {"search": bool, "reason": str}. `reason` is what gets logged — with three
    inputs and an override, "why was search on?" is otherwise guesswork.
    """
    forced = _env_flag("DEEPBRIDGE_WEB_SEARCH")

    if forced is False:
        return {"search": False, "reason": "disabled by DEEPBRIDGE_WEB_SEARCH"}

    # Attachments win over search, forced or not: DeepSeek drops the file refs otherwise,
    # and losing the user's image is a worse failure than not searching.
    if has_attachments:
        return {"search": False, "reason": "attachments present (DeepSeek rejects both)"}

    if forced is True:
        return {"search": True, "reason": "forced by DEEPBRIDGE_WEB_SEARCH"}

    if not offers_web_tool(tools):
        return {"search": False, "reason": "client offers no web tool"}

    text = latest_user_text(messages)
    if not wants_web(text):
        return {"search": False, "reason": "no web intent in latest turn"}

    return {"search": True, "reason": "web tool offered and latest turn wants the web"}
