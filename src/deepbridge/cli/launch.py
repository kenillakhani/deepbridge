"""
Launch Claude Code in DeepSeek mode, for one session only.

`deepbridge on` rewrites `env.ANTHROPIC_BASE_URL` in ~/.claude/settings.json, which is global:
every Claude Code session goes to DeepSeek until you flip it back, and flipping needs a
restart. That makes "run this task on DeepSeek, keep the rest on Anthropic" impossible.

Claude Code's `--settings <file>` flag takes precedence over both the shell environment and
the global settings file (verified in both directions against local probe servers). So writing
a tiny settings file and passing it per invocation routes exactly one session, touches nothing
global, and lets a DeepSeek session and an Anthropic session run side by side in two terminals.

The file is written fresh on each launch rather than cached, because the port can change
between runs and a stale file would silently point a session at a dead proxy.
"""
import json
import os
import shutil
from typing import List, Optional

# A placeholder API key must be present, not just the base URL.
#
# `--settings` REPLACES the env block rather than merging with the global settings file, so a
# session launched with only ANTHROPIC_BASE_URL has no credential and Claude Code stops at
# "Not logged in · Please run /login" before sending anything. The value is irrelevant — the
# proxy never authenticates it, and DeepSeek is reached through the browser session instead —
# it only has to exist so the client considers itself configured.
#
# Deliberately named so it is obvious in a process list or a bug report that this is not a
# real credential.
_PLACEHOLDER_KEY = "sk-deepbridge-local-proxy"


def _key_id(key: str) -> str:
    """
    How Claude Code identifies a key in `customApiKeyResponses` — its last 20 characters.

    Matches the client's own `key.trim().slice(-20)`. Derived rather than hardcoded so
    changing _PLACEHOLDER_KEY cannot silently un-approve it.
    """
    return key.strip()[-20:]


def _settings(port: int) -> dict:
    """
    The settings Claude Code is launched with.

    `customApiKeyResponses.approved` pre-approves our own placeholder. Without it, Claude Code
    sees an unrecognised ANTHROPIC_API_KEY and interrupts startup with "Detected a custom API
    key in your environment · Do you want to use this API key?" — where the *recommended*
    answer is No, which leaves the session unable to talk to the proxy.

    That prompt is a good default when a stray key really is in someone's environment. Here
    the key is one DeepBridge just wrote itself, three lines above, so asking the user to
    vouch for it is noise that makes the wrong answer look right.
    """
    return {
        "env": {
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
            "ANTHROPIC_API_KEY": _PLACEHOLDER_KEY,
        },
        "customApiKeyResponses": {
            "approved": [_key_id(_PLACEHOLDER_KEY)],
            "rejected": [],
        },
    }


def settings_file_path(run_dir: str, port: int) -> str:
    """Where the per-session settings file for `port` lives."""
    return os.path.join(run_dir, f"claude-settings-{port}.json")


def write_session_settings(run_dir: str, port: int) -> str:
    """
    Write the settings file that points one Claude Code session at DeepBridge.

    Returns its path. Written via a temp file and os.replace so a session starting while we
    write can never read a half-written file and fail to parse it.
    """
    os.makedirs(run_dir, exist_ok=True)
    path = settings_file_path(run_dir, port)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(_settings(port), f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


def claude_argv(settings_path: str, passthrough: Optional[List[str]] = None) -> List[str]:
    """
    The argv for launching Claude Code against `settings_path`.

    `--settings` is placed first so a user's own trailing flags still win where Claude Code
    honours last-wins, and everything after it is forwarded untouched — `deepbridge -p "..."`
    and `deepbridge --effort low` behave exactly as the same flags on `claude`.
    """
    argv = ["claude", "--settings", settings_path]
    argv.extend(a for a in (passthrough or []) if a != "--")
    return argv


def claude_on_path() -> Optional[str]:
    """The `claude` executable, or None when it is not installed."""
    return shutil.which("claude")


def launch(run_dir: str, port: int, passthrough: Optional[List[str]] = None) -> int:
    """
    Replace this process with a DeepSeek-mode Claude Code session.

    Uses execvp rather than a subprocess so Claude Code inherits the terminal directly: its
    own Ctrl-C handling, exit code, and full-screen UI all behave as if it were run by hand.
    Returns non-zero only when the exec could not happen — on success it never returns.
    """
    exe = claude_on_path()
    if exe is None:
        return 127
    settings_path = write_session_settings(run_dir, port)
    argv = claude_argv(settings_path, passthrough)
    os.execvp(exe, argv)          # replaces this process
    return 1                      # unreachable unless exec fails outright
