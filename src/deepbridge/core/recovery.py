"""
Weak-model recovery heuristics.

DeepSeek-V3 via the web is mid-tier, and two failure modes are common enough that the proxy
has to handle them or turns are silently wasted:

  1. NARRATION INSTEAD OF ACTION — the model replies "Let me check that…" and emits no tool
     call, so the environment has nothing to run and the turn ends having done nothing.
  2. AN EMPTY STREAM — DeepSeek occasionally closes the connection having produced no
     content at all (observed under rapid back-to-back requests), which the agent sees as an
     empty assistant turn and stalls on.

Both are recovered by re-prompting on the SAME DeepSeek session, so the server-side context
is preserved. These live here rather than inline in the turn loop because they are policy,
not plumbing, and they are the parts most likely to need tuning as the model changes.
"""
import re

from src.proxy.tool_protocol import strip_thinking

# A reply that announces intent without acting. Deliberately anchored to the START of the
# reply: a "let me" in the middle of a real answer is prose, not a missed tool call.
_INTENT_RE = re.compile(
    r"^\s*(?:sure[,!. ]|okay[,!. ]|ok[,!. ]|alright[,!. ]|"
    r"i'?ll\b|i will\b|let me\b|let's\b|lets\b|i'?m going to\b|i am going to\b|"
    r"i can\b|i'?d\b|first[,. ]|now[,. ]|to (?:do|answer|find|check|count)\b)",
    re.IGNORECASE,
)

# Sent when the model narrated an action but emitted no call.
REPROMPT = (
    "[system] You described an action but did not emit a tool call, so nothing happened. "
    "If a tool is needed, reply with ONLY the XML tool call now (e.g. "
    "<Bash><command>...</command></Bash>) and nothing else. If no tool is actually needed, "
    "give the complete final answer directly."
)


def looks_like_tool_intent(text: str) -> bool:
    """
    True if `text` reads as an announcement of an action rather than an answer.

    Only consulted when NO tool call was parsed — narration followed by a real call is fine
    (and is now explicitly allowed, since the proxy streams that prose to the user).
    """
    t = strip_thinking(text or "").strip()
    if not t:
        return False
    if _INTENT_RE.search(t):
        return True
    # A short reply ending in a colon ("Here are the steps:") promises output that never came.
    if t.rstrip().endswith(":") and len(t) < 400:
        return True
    return False
