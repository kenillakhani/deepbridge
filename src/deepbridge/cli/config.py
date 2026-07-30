"""
Read and write the `.env` that holds the DeepSeek login and runtime settings.

Deliberately hand-rolled rather than using a dotenv writer: the file is small, must preserve
the user's comments and any keys we do not manage, and — because it contains a password —
must never widen its own permissions.
"""
import os
import re
import stat
from typing import Dict, Optional


def env_path(project_root: str) -> str:
    return os.path.join(project_root, ".env")


def read_env(path: str) -> Dict[str, str]:
    """Parse KEY=VALUE lines, ignoring comments and blanks."""
    out: Dict[str, str] = {}
    if not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_env(path: str, updates: Dict[str, Optional[str]],
              template: Optional[str] = None) -> None:
    """
    Apply `updates` to the .env, preserving every other line.

    A key set to None is removed. If the file does not exist and `template` does, the
    template is used as the starting point so the user keeps its explanatory comments.
    The result is written atomically and chmod 0600 — it holds a password, so it must not be
    group/world readable.
    """
    if os.path.exists(path):
        with open(path) as f:
            lines = f.read().splitlines()
    elif template and os.path.exists(template):
        with open(template) as f:
            lines = f.read().splitlines()
    else:
        lines = []

    remaining = dict(updates)
    result = []
    for line in lines:
        m = re.match(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*)=(.*)$", line)
        if not m:
            result.append(line)
            continue
        key = m.group(2)
        if key not in remaining:
            result.append(line)
            continue
        val = remaining.pop(key)
        if val is None:
            continue                      # drop the line entirely
        result.append(f"{key}={val}")

    # Any key not already present gets appended.
    leftover = {k: v for k, v in remaining.items() if v is not None}
    if leftover:
        if result and result[-1].strip():
            result.append("")
        for k, v in leftover.items():
            # If the template carries a commented-out form, replace it rather than duplicate.
            commented = re.compile(rf"^\s*#\s*{re.escape(k)}\s*=")
            idx = next((i for i, ln in enumerate(result) if commented.match(ln)), None)
            if idx is not None:
                result[idx] = f"{k}={v}"
            else:
                result.append(f"{k}={v}")

    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(result).rstrip("\n") + "\n")
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)          # 0600
    os.replace(tmp, path)


def credentials_present(path: str) -> bool:
    """True when .env holds a login that is not still the example placeholder."""
    env = read_env(path)
    email = env.get("DEEPSEEK_EMAIL", "")
    password = env.get("DEEPSEEK_PASSWORD", "")
    if not email or not password:
        return False
    if "your_email@example.com" in email or "your_password_here" in password:
        return False
    return True


def check_permissions(path: str) -> Optional[str]:
    """Warn if the .env is readable by anyone but the owner (it holds a password)."""
    if not os.path.exists(path):
        return None
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & (stat.S_IRGRP | stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH):
        return f"{path} is mode {oct(mode)[-3:]} — it holds your password; run: chmod 600 {path}"
    return None
