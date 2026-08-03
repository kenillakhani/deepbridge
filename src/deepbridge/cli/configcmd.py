"""
`deepbridge config` — read and change settings without touching a file or an env var.

Three surfaces over one registry (settings_spec):

  deepbridge config                 a table, or an arrow-key screen on a terminal
  deepbridge config get <key>       one value, for scripts
  deepbridge config set <key> <v>   persist it, and push it to a running proxy
  deepbridge config unset <key>     back to the default

Writes go to the project `.env` via cli.config.write_env, which is atomic, chmod 0600, and
comment-preserving — the same path `deepbridge setup` uses for credentials.

The interesting part is `set`. Persisting alone would be a lie for a running proxy: the child
process's environment was fixed when it spawned, so the new value would sit in `.env` while
the proxy kept using the old one until the next restart. For the settings that are re-read per
request, the value is therefore also POSTed to the proxy's /config endpoint. For the ones
frozen at import, the output says "restart required" instead of implying it took effect.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

from src.deepbridge.cli import config as cfg
from src.deepbridge.cli import settings_spec as spec


# ---------------------------------------------------------------------------
# reading current values
# ---------------------------------------------------------------------------

def effective(env_path: str) -> Dict[str, str]:
    """
    Display value for every setting: `.env` first, then the ambient environment.

    `.env` is checked first because it is what DeepBridge itself manages; an ambient variable
    is honoured second so an existing export still shows up rather than reading as unset.
    """
    saved = cfg.read_env(env_path)
    out: Dict[str, str] = {}
    for s in spec.SETTINGS:
        raw = saved.get(s.env)
        if raw is None or raw == "":
            raw = os.environ.get(s.env)
        out[s.key] = spec.from_env_value(s, raw)
    return out


def _shown(setting: spec.Setting, value: str) -> str:
    """A value with its default made explicit, so `auto` never looks like a missing value."""
    if value == spec.UNSET and setting.default != spec.UNSET:
        return f"{setting.default} (default)"
    return value


# ---------------------------------------------------------------------------
# non-interactive output
# ---------------------------------------------------------------------------

def render_table(env_path: str) -> str:
    """The settings as plain aligned text — used when stdout is not a terminal."""
    values = effective(env_path)
    width = max(len(s.key) for s in spec.SETTINGS)
    lines: List[str] = []
    for name, group in spec.sections():
        lines.append(f"{name}:")
        for s in group:
            lines.append(f"  {s.key.ljust(width)}  {_shown(s, values[s.key])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# pushing a live change to the running proxy
# ---------------------------------------------------------------------------

def push_live(port: int, key: str, value: Optional[str],
              timeout: float = 2.0) -> Tuple[bool, str]:
    """
    Apply one setting to the running proxy.

    Returns (applied, detail). `applied=False` with an empty detail means "no proxy running",
    which is a normal outcome rather than an error — the value is already saved and will be
    used at next start.
    """
    body = json.dumps({key: value}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/config", data=body, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            json.loads(r.read().decode() or "{}")
        return True, ""
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = (json.loads(e.read().decode() or "{}") or {}).get("error", "")
        except (ValueError, OSError):
            pass
        return False, detail or f"proxy returned {e.code}"
    except (urllib.error.URLError, OSError, ValueError):
        return False, ""          # not running


# ---------------------------------------------------------------------------
# interactive screen
# ---------------------------------------------------------------------------

def _cycle(setting: spec.Setting, current: str, step: int) -> str:
    """
    The next value for `setting`, moving `step` places through its choices.

    UNSET participates in the cycle so a value can always be cleared back to the default
    without a separate keystroke to learn.
    """
    if not setting.choices:
        return current
    options = list(setting.choices)
    if spec.UNSET not in options:
        options.append(spec.UNSET)
    try:
        i = options.index(current)
    except ValueError:
        i = len(options) - 1
    return options[(i + step) % len(options)]


def run_screen(env_path: str, port: int) -> int:
    """
    The arrow-key settings screen. Returns 0, or 1 when curses is unusable.

    Every change is applied immediately on keypress (saved, and pushed live when the setting
    supports it) rather than collected and written on exit — so quitting with Esc or Ctrl-C
    can never lose work, and there is no "did that save?" ambiguity.
    """
    try:
        import curses
    except ImportError:
        return 1

    # stdout being a terminal does not mean stdin is readable — `deepbridge config < /dev/null`
    # and some CI shells give a tty-looking stdout with no keyboard, where getch() would block
    # forever. Checked here rather than at the call site so every caller is protected.
    if not sys.stdin.isatty():
        return 1

    rows: List[spec.Setting] = list(spec.SETTINGS)

    def draw(stdscr, cursor: int, values: Dict[str, str], note: str) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        stdscr.addnstr(0, 0, "DeepBridge config", w - 1, curses.A_BOLD)

        keyw = max(len(s.key) for s in rows)
        line = 2
        last_section = None
        for i, s in enumerate(rows):
            if line >= h - 3:
                break
            if s.section != last_section:
                stdscr.addnstr(line, 0, s.section, w - 1, curses.A_DIM)
                line += 1
                last_section = s.section
            selected = i == cursor
            marker = ">" if selected else " "
            shown = _shown(s, values[s.key])
            text = f" {marker} {s.key.ljust(keyw)}   {shown}"
            stdscr.addnstr(line, 0, text, w - 1,
                           curses.A_REVERSE if selected else curses.A_NORMAL)
            line += 1

        cur = rows[cursor]
        hint = cur.help + ("" if cur.live else "  (restart required)")
        stdscr.addnstr(h - 2, 0, hint[:w - 1], w - 1, curses.A_DIM)
        footer = note or "up/down move · left/right change · r reset · q quit"
        stdscr.addnstr(h - 1, 0, footer[:w - 1], w - 1, curses.A_DIM)
        stdscr.refresh()

    def loop(stdscr) -> None:
        curses.curs_set(0)
        cursor = 0
        note = ""
        values = effective(env_path)
        while True:
            draw(stdscr, cursor, values, note)
            note = ""
            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                return
            if ch in (ord("q"), 27):                      # q / Esc
                return
            if ch in (curses.KEY_DOWN, ord("j")):
                cursor = (cursor + 1) % len(rows)
                continue
            if ch in (curses.KEY_UP, ord("k")):
                cursor = (cursor - 1) % len(rows)
                continue

            setting = rows[cursor]
            if ch in (curses.KEY_RIGHT, ord("l"), ord(" "), 10, 13):
                new = _cycle(setting, values[setting.key], 1)
            elif ch in (curses.KEY_LEFT, ord("h")):
                new = _cycle(setting, values[setting.key], -1)
            elif ch == ord("r"):
                new = spec.UNSET
            else:
                continue

            if not setting.choices and new == values[setting.key]:
                note = "this setting takes a value — use: deepbridge config set " + setting.key
                continue

            applied, detail = apply_value(env_path, port, setting.key,
                                          None if new == spec.UNSET else new)
            values[setting.key] = new
            if not setting.live:
                note = "saved — restart the proxy to apply"
            elif applied:
                note = "saved and applied"
            else:
                note = f"saved — {detail}" if detail else "saved (proxy not running)"

    try:
        curses.wrapper(loop)
    except Exception:
        # A dumb terminal, no TTY, or a resize race. The plain table is always available, so
        # degrade to it rather than leaving the terminal in a half-configured state.
        return 1
    return 0


# ---------------------------------------------------------------------------
# the write path shared by the screen and `config set`
# ---------------------------------------------------------------------------

def apply_value(env_path: str, port: int, key: str,
                value: Optional[str]) -> Tuple[bool, str]:
    """
    Persist one setting and, when it can be, apply it to the running proxy.

    `value=None` clears it. Returns (applied_live, detail) — the caller decides how to phrase
    the outcome, since the screen and the command word it differently.
    """
    setting = spec.resolve(key)

    if value is None:
        cfg.write_env(env_path, {setting.env: None})
    else:
        # `web-search=auto` means "no override", which the proxy expresses by the variable
        # being absent — so store it as a removal rather than the literal string "auto".
        if setting.key == "web-search" and value == "auto":
            cfg.write_env(env_path, {setting.env: None})
            value = None
        else:
            cfg.write_env(env_path, {setting.env: spec.to_env_value(setting, value)})

    if not setting.live:
        return False, "restart required"
    env_value = None if value is None else spec.to_env_value(setting, value)
    return push_live(port, key, env_value)
