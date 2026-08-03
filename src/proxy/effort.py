"""
Reasoning-effort translation: Claude Code's `output_config.effort` -> DeepSeek's DeepThink.

Claude Code sends a reasoning-effort level on every request under the GA `effort` feature
(`output_config.effort`, one of low/medium/high/xhigh/max — the `--effort` flag and the
`effort` setting both land here). DeepSeek's web chat has no equivalent scale: it exposes a
single boolean, `thinking_enabled`, which toggles DeepThink (R1-style reasoning).

So the mapping is a threshold, not a scale. Levels at or above the threshold turn DeepThink
on; levels below it leave it off. `high` is the default threshold because Claude Code's own
coding default is `xhigh` — anchoring lower would put every routine turn through a reasoning
pass DeepSeek charges real latency for, and anchoring at `max` would mean DeepThink
effectively never ran.

The proxy is transport-agnostic about where the level came from: `level_from_request` reads
the wire field, and DEEPBRIDGE_EFFORT can pin a level when the client sends none (or
override the client entirely).
"""
import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Ordered weakest -> strongest. The index IS the comparison, so order is load-bearing.
LEVELS = ("low", "medium", "high", "xhigh", "max")

# Claude Code accepts `med` as shorthand for `medium`; normalize it rather than
# silently failing the lookup and falling back to the default.
_ALIASES = {"med": "medium"}

DEFAULT_LEVEL = "high"      # assumed when the client sends no effort at all
DEFAULT_THRESHOLD = "high"  # lowest level that enables DeepThink


def normalize(level: Any) -> Optional[str]:
    """Canonical level name for `level`, or None if it isn't one."""
    if not isinstance(level, str):
        return None
    key = level.strip().lower()
    key = _ALIASES.get(key, key)
    return key if key in LEVELS else None


def rank(level: str) -> int:
    """Position of `level` in LEVELS (higher means more effort)."""
    return LEVELS.index(level)


def level_from_request(data: Dict[str, Any]) -> Optional[str]:
    """
    The effort level carried by an Anthropic request body, or None if absent.

    Claude Code puts it in `output_config.effort`. A bare top-level `effort` is also
    accepted because it costs nothing and spares a confusing no-op if a client sends it.
    """
    if not isinstance(data, dict):
        return None
    oc = data.get("output_config")
    if isinstance(oc, dict):
        found = normalize(oc.get("effort"))
        if found:
            return found
    return normalize(data.get("effort"))


def _env_level(name: str) -> Optional[str]:
    raw = os.getenv(name)
    if not raw:
        return None
    found = normalize(raw)
    if not found:
        logger.warning("ignoring %s=%r — expected one of %s", name, raw, ", ".join(LEVELS))
    return found


def resolve_level(data: Dict[str, Any]) -> str:
    """
    The effort level to apply for this request.

    DEEPBRIDGE_EFFORT wins outright — it is the escape hatch for pinning behaviour when the
    client's level is wrong for your workload, so it must beat the request rather than only
    filling in for it.
    """
    forced = _env_level("DEEPBRIDGE_EFFORT")
    if forced:
        return forced
    return level_from_request(data) or _env_level("DEEPBRIDGE_EFFORT_DEFAULT") or DEFAULT_LEVEL


def threshold() -> str:
    """Lowest level at which DeepThink is enabled."""
    return _env_level("DEEPBRIDGE_THINKING_THRESHOLD") or DEFAULT_THRESHOLD


def thinking_for_level(level: str) -> bool:
    """Whether DeepThink should run at `level`."""
    return rank(level) >= rank(threshold())


def plan(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolve the reasoning plan for one request.

    Returns {"level": str, "thinking": bool, "from_client": bool} — `from_client` records
    whether the level was actually on the wire, which is the difference between "the client
    asked for this" and "we assumed a default" when reading logs.
    """
    level = resolve_level(data)
    return {
        "level": level,
        "thinking": thinking_for_level(level),
        "from_client": level_from_request(data) is not None,
    }
