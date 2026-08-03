"""
The one list of user-facing settings.

Every surface renders from this: `deepbridge config`, the interactive screen, `status`, the
`--help` text, and the env DeepBridge hands the proxy. Keeping them derived from one list is
the point — a setting added here shows up everywhere at once, and none of those surfaces can
drift out of sync with what the proxy actually reads.

Each setting says whether it can be applied to a RUNNING proxy. That split is not cosmetic:
the reasoning/search settings are re-read on every request (see src/proxy/effort.py and
src/proxy/websearch.py), so pushing them into the server's environment takes effect on the
next turn. Everything in config/settings.py is a class attribute evaluated once at import, so
those genuinely cannot change until a restart. Telling the user "saved" for a value the proxy
will keep ignoring is the failure this distinction exists to prevent.
"""
from dataclasses import dataclass
from typing import List, Optional, Tuple

# Value shown for a setting the user has never set. Deliberately a word rather than a blank,
# so a table row reads as "this has a default" instead of looking broken.
UNSET = "auto"


@dataclass(frozen=True)
class Setting:
    """One user-facing setting."""

    key: str                       # CLI name, e.g. "thinking-threshold"
    env: str                       # the variable the proxy reads
    help: str                      # one line, shown in the table and the screen
    choices: Tuple[str, ...] = ()  # empty = free-form value
    default: str = UNSET           # what applies when unset
    live: bool = False             # can this be pushed to a running proxy?
    section: str = "Reasoning"     # grouping in the interactive screen

    def validate(self, value: str) -> Optional[str]:
        """None if `value` is acceptable, else a message explaining what is wrong."""
        if not self.choices:
            return None if value else "value cannot be empty"
        if value in self.choices:
            return None
        return f"expected one of: {', '.join(self.choices)}"


_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

SETTINGS: List[Setting] = [
    # --- live: read per request, so a running proxy can pick these up ---
    Setting(
        key="thinking-threshold",
        env="DEEPBRIDGE_THINKING_THRESHOLD",
        help="Effort level at which DeepSeek's DeepThink turns on",
        choices=_EFFORT_LEVELS,
        default="high",
        live=True,
    ),
    Setting(
        key="effort",
        env="DEEPBRIDGE_EFFORT",
        help="Pin the reasoning effort, ignoring what Claude Code asks for",
        choices=_EFFORT_LEVELS,
        live=True,
    ),
    Setting(
        key="effort-default",
        env="DEEPBRIDGE_EFFORT_DEFAULT",
        help="Effort to assume when the client sends none",
        choices=_EFFORT_LEVELS,
        default="high",
        live=True,
    ),
    Setting(
        key="web-search",
        env="DEEPBRIDGE_WEB_SEARCH",
        help="DeepSeek web search: on, off, or auto (detect from the turn)",
        choices=("on", "off", "auto"),
        default="auto",
        live=True,
        section="Web",
    ),
    # --- restart-required: frozen at import in config/settings.py ---
    Setting(
        key="port",
        env="PROXY_PORT",
        help="Port the proxy listens on",
        default="5051",
        section="Server",
    ),
    Setting(
        key="host",
        env="PROXY_HOST",
        help="Interface to bind (loopback by default — this endpoint has no auth)",
        default="127.0.0.1",
        section="Server",
    ),
    Setting(
        key="headless",
        env="DEEPSEEK_HEADLESS",
        help="Run the browser without a window",
        choices=("on", "off"),
        default="off",
        section="Server",
    ),
    Setting(
        key="debug",
        env="DEEPSEEK_DEBUG",
        help="Dump full prompts to data/debug/ (includes your source code)",
        choices=("on", "off"),
        default="off",
        section="Server",
    ),
]

BY_KEY = {s.key: s for s in SETTINGS}
BY_ENV = {s.env: s for s in SETTINGS}

# Env values are strings; `on`/`off` is what a person types, `1`/`0` is what the code reads.
_TRUTHY = {"on": "1", "off": "0"}


def to_env_value(setting: Setting, value: str) -> str:
    """The value as the proxy expects it in the environment."""
    if setting.choices == ("on", "off"):
        return _TRUTHY.get(value, value)
    if setting.key == "web-search":
        # websearch.py reads a tri-state: "1"/"0" force it, absent means auto-detect. `auto`
        # is represented by NOT setting the variable, handled by the caller.
        return _TRUTHY.get(value, value)
    return value


def from_env_value(setting: Setting, raw: Optional[str]) -> str:
    """The display value for what is currently in the environment / .env."""
    if raw is None or raw == "":
        return UNSET
    if setting.choices in (("on", "off"), ("on", "off", "auto")):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return "on"
        if low in ("0", "false", "no", "off"):
            return "off"
    return raw


def resolve(key: str) -> Setting:
    """
    Look up a setting, raising a message the CLI can print verbatim.

    ValueError rather than KeyError: `str()` on a KeyError wraps the message in repr quotes,
    so the CLI would print `"unknown setting 'x'. …"` — quotes and all.
    """
    try:
        return BY_KEY[key]
    except KeyError:
        known = ", ".join(sorted(BY_KEY))
        raise ValueError(f"unknown setting '{key}'. Known settings: {known}") from None


def sections() -> List[Tuple[str, List[Setting]]]:
    """Settings grouped for display, in first-appearance order."""
    order: List[str] = []
    for s in SETTINGS:
        if s.section not in order:
            order.append(s.section)
    return [(name, [s for s in SETTINGS if s.section == name]) for name in order]
