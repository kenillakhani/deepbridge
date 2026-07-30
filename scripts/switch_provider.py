#!/usr/bin/env python3
"""
Toggle Claude Code's model provider between real Anthropic Claude and the local
DeepSeek proxy, by editing `env.ANTHROPIC_BASE_URL` in ~/.claude/settings.json.

Usage:
    python scripts/switch_provider.py deepseek   # point Claude Code at the DeepSeek proxy
    python scripts/switch_provider.py claude      # restore the previous provider
    python scripts/switch_provider.py toggle      # flip between the two
    python scripts/switch_provider.py status      # show current provider

Safety:
  - The value that was in ANTHROPIC_BASE_URL before switching to DeepSeek is saved
    under a private key so `claude` restores exactly what was there (e.g. an existing
    auth proxy at http://127.0.0.1:48219), never blindly deleted.
  - Writes are atomic (temp file + os.replace).
  - A backup is kept in ~/.deepbridge/backups/, capped at the newest few and chmod 600.
    Backups deliberately do NOT go next to settings.json: earlier versions wrote
    `~/.claude/settings.json.bak.<epoch>` on every switch, which grew without limit,
    cluttered a directory DeepBridge does not own, and copied a file that may contain
    API keys at whatever mode it happened to have.
  - The proxy is health-checked before switching TO deepseek, so you don't silently
    point Claude Code at a dead endpoint.
"""
import argparse
import json
import os
import shutil
import stat
import sys
import time
import urllib.request

# Overridable so this can be exercised against a throwaway file. Without the override there
# is no way to test the wiring except by mutating the developer's OWN live Claude Code
# config — which, on the machine running Claude Code, changes the session in flight.
SETTINGS_PATH = os.path.expanduser(
    os.environ.get("CLAUDE_SETTINGS_PATH", "~/.claude/settings.json"))
DEFAULT_PROXY_URL = os.environ.get("DEEPSEEK_PROXY_URL", "http://127.0.0.1:5051")
# Where we stash the pre-DeepSeek base URL so `claude` can restore it.
SAVED_KEY = "ANTHROPIC_BASE_URL_SAVED_BY_DEEPSEEK_SWITCH"
# How many settings backups to retain. Enough to recover from a bad switch; not a log.
KEEP_BACKUPS = int(os.environ.get("DEEPBRIDGE_KEEP_BACKUPS", "5"))


def _load():
    if not os.path.exists(SETTINGS_PATH):
        return {}
    with open(SETTINGS_PATH, "r") as f:
        return json.load(f)


def _backup_dir():
    """
    Where settings backups live: alongside DeepBridge's own state, NOT in ~/.claude.

    Writing `settings.json.bak.<epoch>` next to the original had three problems: it grew
    without limit (one file per switch, forever), it littered Claude Code's own config
    directory with files Claude Code did not create, and the copies inherited whatever mode
    settings.json had — that file can contain API keys, so world-readable copies of it are a
    leak. Backups now go to a private directory, are capped, and are chmod 600.
    """
    override = os.environ.get("DEEPBRIDGE_BACKUP_DIR")
    if override:
        return os.path.expanduser(override)
    # Keep them with the install's runtime state when installed, else under the user's home.
    home_install = os.path.expanduser("~/.deepbridge")
    if os.path.isdir(home_install):
        return os.path.join(home_install, "backups")
    return os.path.join(os.path.expanduser("~"), ".deepbridge", "backups")


def _prune_backups(directory, keep=KEEP_BACKUPS):
    """Keep only the newest `keep` backups; the rest are noise."""
    try:
        names = sorted(n for n in os.listdir(directory) if n.startswith("settings.json."))
    except OSError:
        return
    for stale in names[:-keep] if len(names) > keep else []:
        try:
            os.unlink(os.path.join(directory, stale))
        except OSError:
            pass


def _cleanup_legacy_backups():
    """
    Remove the `~/.claude/settings.json.bak.*` files earlier versions left behind.

    Done on every write so an existing install self-cleans rather than requiring the user to
    find and delete them.
    """
    directory = os.path.dirname(SETTINGS_PATH)
    prefix = os.path.basename(SETTINGS_PATH) + ".bak."
    removed = 0
    try:
        for name in os.listdir(directory):
            if name.startswith(prefix):
                try:
                    os.unlink(os.path.join(directory, name))
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def _atomic_write(obj):
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)

    if os.path.exists(SETTINGS_PATH):
        bdir = _backup_dir()
        try:
            os.makedirs(bdir, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = os.path.join(bdir, f"settings.json.{stamp}")
            shutil.copy2(SETTINGS_PATH, backup)
            # settings.json may hold API keys; a backup must not be more readable than needed.
            os.chmod(backup, stat.S_IRUSR | stat.S_IWUSR)
            _prune_backups(bdir)
        except OSError as e:
            # A failed backup must not block the switch itself.
            print(f"  (warning: could not write a settings backup: {e})", file=sys.stderr)

    _cleanup_legacy_backups()

    tmp = f"{SETTINGS_PATH}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")
    os.replace(tmp, SETTINGS_PATH)


def _proxy_up(url, timeout=2.0):
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _current(settings):
    env = settings.get("env", {}) or {}
    url = env.get("ANTHROPIC_BASE_URL", "")
    if url.rstrip("/") == DEFAULT_PROXY_URL.rstrip("/"):
        return "deepseek", url
    if url:
        return "claude", url
    return "claude", "(default Anthropic API)"


def cmd_status():
    settings = _load()
    provider, url = _current(settings)
    saved = (settings.get("env", {}) or {}).get(SAVED_KEY)
    print(f"Claude Code provider: {provider}")
    print(f"  ANTHROPIC_BASE_URL = {url or '(unset — default Anthropic)'}")
    if saved is not None:
        print(f"  (saved pre-DeepSeek value: {saved or '(was unset)'})")
    return 0


def cmd_deepseek():
    settings = _load()
    env = settings.setdefault("env", {})
    provider, current_url = _current(settings)

    if provider == "deepseek":
        print(f"Already on DeepSeek ({DEFAULT_PROXY_URL}).")
        return 0

    if not _proxy_up(DEFAULT_PROXY_URL):
        print(f"ERROR: DeepSeek proxy not reachable at {DEFAULT_PROXY_URL}/health")
        print("Start it first:  PYTHONPATH=. python scripts/proxy_server.py")
        return 1

    # Save whatever is there now so `claude` can restore it (may be an existing proxy).
    if SAVED_KEY not in env:
        env[SAVED_KEY] = env.get("ANTHROPIC_BASE_URL", "")
    env["ANTHROPIC_BASE_URL"] = DEFAULT_PROXY_URL
    _atomic_write(settings)
    print(f"Switched Claude Code -> DeepSeek proxy ({DEFAULT_PROXY_URL}).")
    print("Restart Claude Code for the change to take effect.")
    return 0


def cmd_claude():
    settings = _load()
    env = settings.setdefault("env", {})

    saved = env.pop(SAVED_KEY, None)
    if saved:
        env["ANTHROPIC_BASE_URL"] = saved
        restored = saved
    else:
        # Nothing saved -> remove our override entirely (default Anthropic API).
        env.pop("ANTHROPIC_BASE_URL", None)
        restored = "(default Anthropic API)"
    if not env:
        settings.pop("env", None)
    _atomic_write(settings)
    print(f"Restored Claude Code provider -> {restored}.")
    print("Restart Claude Code for the change to take effect.")
    return 0


def cmd_toggle():
    provider, _ = _current(_load())
    return cmd_claude() if provider == "deepseek" else cmd_deepseek()


def main():
    p = argparse.ArgumentParser(description="Toggle Claude Code between Claude and the DeepSeek proxy.")
    p.add_argument("action", choices=["deepseek", "claude", "toggle", "status"])
    args = p.parse_args()
    return {
        "deepseek": cmd_deepseek,
        "claude": cmd_claude,
        "toggle": cmd_toggle,
        "status": cmd_status,
    }[args.action]()


if __name__ == "__main__":
    sys.exit(main())
