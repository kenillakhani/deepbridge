"""
`deepbridge` — the command-line interface.

One command to install, one to run, one to point Claude Code at it:

    deepbridge setup       # credentials + dependency check (once)
    deepbridge start       # run the proxy and wire Claude Code to it
    deepbridge status      # what is running, and which provider Claude Code uses
    deepbridge stop

`start` daemonises by default, because the point of a CLI tool is to hand your shell back.
It does not report success until /health says the browser session is actually logged in —
a proxy that is listening but not yet authenticated would accept a Claude Code request and
fail it. `--foreground` keeps it attached with logs on the terminal, which is what you want
when debugging a first run or an anti-bot challenge.
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

from src.deepbridge.cli import config as cfg
from src.deepbridge.cli import daemon as dmn

# ---------------------------------------------------------------------------
# Paths and layout
# ---------------------------------------------------------------------------

def project_root() -> str:
    """
    The DeepBridge install directory.

    Resolved from this file rather than the cwd, so `deepbridge` works from anywhere —
    including via the symlink the installer drops in ~/.local/bin.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def run_dir(root: str) -> str:
    """Where the PID file and log live. Kept out of the source tree when installed."""
    override = os.getenv("DEEPBRIDGE_RUN_DIR")
    if override:
        return override
    home_install = os.path.expanduser("~/.deepbridge")
    if root.startswith(home_install):
        return os.path.join(home_install, "run")
    return os.path.join(root, "data", "run")


def venv_python(root: str) -> str:
    """The interpreter to run the proxy with: the project venv if present, else ours."""
    candidate = os.path.join(root, ".venv", "bin", "python")
    return candidate if os.path.exists(candidate) else sys.executable


# ---------------------------------------------------------------------------
# Output helpers — plain, aligned, no dependencies
# ---------------------------------------------------------------------------

_USE_COLOR = sys.stdout.isatty() and not os.getenv("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def ok(msg: str) -> None:
    print(f"  {_c('32', 'OK')}    {msg}")


def warn(msg: str) -> None:
    print(f"  {_c('33', 'WARN')}  {msg}")


def fail(msg: str) -> None:
    print(f"  {_c('31', 'FAIL')}  {msg}")


def info(msg: str) -> None:
    print(f"        {msg}")


def head(msg: str) -> None:
    print(f"\n  {_c('1', msg)}")


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

def cmd_setup(args) -> int:
    root = project_root()
    envp = cfg.env_path(root)
    head("DeepBridge setup")

    # 1. Dependencies
    py = venv_python(root)
    missing = _missing_deps(py)
    if missing:
        fail(f"missing Python packages: {', '.join(missing)}")
        info(f"run: {os.path.join(root, 'scripts', 'setup.sh')}")
        return 1
    ok("dependencies installed")

    if not _chromium_present(py):
        warn("Chromium not installed for Playwright — installing now")
        subprocess.run([py, "-m", "playwright", "install", "chromium"], check=False)
    ok("Chromium available")

    # 2. Credentials
    if cfg.credentials_present(envp) and not args.force:
        env = cfg.read_env(envp)
        ok(f"credentials present ({_mask_email(env.get('DEEPSEEK_EMAIL', ''))})")
        info("re-run with --force to change them")
    else:
        print()
        info("DeepSeek web login (an account you own). Stored locally in .env, chmod 600.")
        print()
        try:
            email = input("        DeepSeek email:    ").strip()
            password = _read_password("        DeepSeek password: ")
        except (EOFError, KeyboardInterrupt):
            print()
            fail("cancelled")
            return 1
        if not email or not password:
            fail("both an email and a password are required")
            return 1
        cfg.write_env(envp, {"DEEPSEEK_EMAIL": email, "DEEPSEEK_PASSWORD": password},
                      template=os.path.join(root, ".env.example"))
        ok(f"credentials saved to {envp}")

    perm = cfg.check_permissions(envp)
    if perm:
        warn(perm)

    head("Next")
    info("deepbridge start        # run the proxy and point Claude Code at it")
    info("deepbridge start --headful   # if login needs an anti-bot challenge solved")
    return 0


def _read_password(prompt: str) -> str:
    import getpass
    try:
        return getpass.getpass(prompt)
    except Exception:
        # No tty (piped input): fall back so `setup` still works in a script.
        return input(prompt).strip()


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    if not domain:
        return "***"
    keep = name[:2] if len(name) > 2 else name[:1]
    return f"{keep}***@{domain}"


def _missing_deps(py: str) -> list:
    code = (
        "import importlib,sys\n"
        "mods=[('curl_cffi','curl-cffi'),('playwright','playwright'),('flask','flask'),"
        "('waitress','waitress'),('pydantic','pydantic'),('dotenv','python-dotenv'),"
        "('requests','requests')]\n"
        "miss=[l for m,l in mods if not _try(m)]\n"
    )
    helper = (
        "def _try(m):\n"
        "    import importlib\n"
        "    try:\n"
        "        importlib.import_module(m); return True\n"
        "    except ImportError:\n"
        "        return False\n"
    )
    try:
        out = subprocess.run([py, "-c", helper + code + "print(','.join(miss))"],
                             capture_output=True, text=True, timeout=60)
        return [x for x in out.stdout.strip().split(",") if x]
    except (OSError, subprocess.SubprocessError):
        return []


def _chromium_present(py: str) -> bool:
    code = ("from playwright.sync_api import sync_playwright\n"
            "with sync_playwright() as p:\n"
            "    print(bool(p.chromium.executable_path))\n")
    try:
        out = subprocess.run([py, "-c", code], capture_output=True, text=True, timeout=60)
        return "True" in out.stdout
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# start / stop / restart
# ---------------------------------------------------------------------------

def _proxy_env(args, root: str) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = root
    if args.port:
        env["PROXY_PORT"] = str(args.port)
    if args.host:
        env["PROXY_HOST"] = args.host
    if getattr(args, "headless", None) is True:
        env["DEEPSEEK_HEADLESS"] = "1"
    elif getattr(args, "headless", None) is False:
        env["DEEPSEEK_HEADLESS"] = "0"
    if getattr(args, "debug", False):
        env["DEEPSEEK_DEBUG"] = "1"
        env["LOG_LEVEL"] = "DEBUG"
    return env


def _resolve_port(args, root: str) -> int:
    if args.port:
        return int(args.port)
    env = cfg.read_env(cfg.env_path(root))
    return int(env.get("PROXY_PORT") or os.getenv("PROXY_PORT") or 5051)


def cmd_start(args) -> int:
    root = project_root()
    envp = cfg.env_path(root)
    paths = dmn.DaemonPaths(run_dir(root))
    port = _resolve_port(args, root)

    if not cfg.credentials_present(envp):
        fail("no DeepSeek credentials configured")
        info("run: deepbridge setup")
        return 1

    # Is a proxy for THIS install already running? Ask the OS, not the pid file.
    existing = dmn.discover(root)
    if existing and not args.foreground:
        live_port = existing.port or port
        status, _ = dmn.health(live_port)
        ok(f"already running (pid {existing.pid}, port {live_port})")
        if status != 200:
            warn("health is not ready yet — `deepbridge logs -f` to watch")
        elif args.wire:
            _wire_claude(live_port, quiet=True)
        return 0

    # Pick a usable port. The default is frequently occupied (a previous run that did not
    # exit, or an unrelated service), and refusing to start is a worse answer than moving.
    requested = port
    free = dmn.find_free_port(port, host=args.host or "127.0.0.1")
    if free is None:
        fail(f"no free port found in {port}..{port + 19}")
        return 1
    if free != requested:
        warn(f"port {requested} is in use — using {free} instead")
        port = free
        args.port = port          # so the child process and the wiring agree

    if args.foreground:
        # Attached: exec the proxy so signals and output belong to this terminal.
        head(f"Starting DeepBridge (foreground) on port {port}")
        info("Ctrl-C to stop")
        print()
        if args.wire:
            _wire_claude(port, quiet=False)
        env = _proxy_env(args, root)
        os.execve(venv_python(root),
                  [venv_python(root), os.path.join(root, "scripts", "proxy_server.py")],
                  env)

    head(f"Starting DeepBridge on port {port}")
    pid = dmn.spawn(root, venv_python(root), _proxy_env(args, root), paths)
    dmn.write_pid(paths, pid, port)

    headless_note = "headless" if _effective_headless(args, root) else "a visible browser"
    info(f"pid {pid}, logging to {paths.log_file}")
    info(f"waiting for the DeepSeek session ({headless_note})...")

    spinner = ["|", "/", "-", "\\"]
    state = {"i": 0}

    def tick(elapsed, status, body):
        state["i"] += 1
        frame = spinner[state["i"] % 4]
        detail = "starting" if status is None else (body or {}).get("status", "starting")
        if sys.stdout.isatty():
            sys.stdout.write(f"\r        {frame} {detail} ({int(elapsed)}s)   ")
            sys.stdout.flush()

    ready, body = dmn.wait_until_ready(port, timeout=args.timeout, on_tick=tick)
    if sys.stdout.isatty():
        sys.stdout.write("\r" + " " * 60 + "\r")

    if not ready:
        # Distinguish "died" from "still working" — they need different actions.
        if dmn.read_pid(paths) is None:
            fail("the proxy exited during startup")
        else:
            fail(f"not ready after {int(args.timeout)}s (still starting)")
        info(f"last 20 log lines ({paths.log_file}):")
        print()
        dmn.tail(paths.log_file, lines=20)
        print()
        info("if DeepSeek is showing an anti-bot challenge, run: deepbridge start --headful")
        return 1

    ok(f"proxy ready at http://127.0.0.1:{port}")
    if body and body.get("tracked_conversations"):
        info(f"{body['tracked_conversations']} saved conversation(s) available to resume")

    if args.wire:
        _wire_claude(port, quiet=False)

    head("Ready")
    info("Restart Claude Code, then it is talking to DeepSeek.")
    info("deepbridge status | logs -f | stop")
    return 0


def _effective_headless(args, root: str) -> bool:
    if getattr(args, "headless", None) is not None:
        return args.headless
    env = cfg.read_env(cfg.env_path(root))
    val = (env.get("DEEPSEEK_HEADLESS") or os.getenv("DEEPSEEK_HEADLESS") or "").lower()
    return val in ("1", "true", "yes", "on")


def cmd_stop(args) -> int:
    root = project_root()
    paths = dmn.DaemonPaths(run_dir(root))
    head("Stopping DeepBridge")
    changed, msg = dmn.stop(paths, root=root)
    (ok if changed else warn)(msg)

    if args.unwire:
        rc = _switch_provider(["claude"])
        if rc == 0:
            ok("Claude Code restored to the real Anthropic API")
    return 0


def cmd_restart(args) -> int:
    args.unwire = False
    cmd_stop(args)
    time.sleep(1.0)
    return cmd_start(args)


# ---------------------------------------------------------------------------
# status / logs
# ---------------------------------------------------------------------------

def cmd_status(args) -> int:
    root = project_root()
    paths = dmn.DaemonPaths(run_dir(root))
    port = _resolve_port(args, root)
    envp = cfg.env_path(root)

    head("DeepBridge status")

    # Ask the OS what is actually running; the pid file is only a hint about which port.
    proc = dmn.discover(root, port=None)
    probe_port = (proc.port if proc and proc.port else port)
    status, body = dmn.health(probe_port)

    if proc and status == 200:
        up = _fmt_age((body or {}).get("uptime_seconds") or 0)
        ok(f"proxy      running (pid {proc.pid}, port {probe_port}, up {up})")
    elif proc:
        warn(f"proxy      process alive (pid {proc.pid}) but health says "
             f"{status or 'nothing on port ' + str(probe_port)}")
        info("           still logging in, or wedged — `deepbridge logs -f`")
    elif status == 200:
        # Something is serving that we did not start (another checkout, or a stale binary).
        warn(f"proxy      responding on port {probe_port}, but no matching process found")
    else:
        fail("proxy      not running")

    # A pid file with no live process is leftover state; say so rather than hiding it.
    stale = dmn.stale_pid_file(paths)
    if stale:
        info(f"           (ignoring stale pid file for {stale})")

    if body:
        reqs = body.get("requests") or {}
        if reqs:
            parts = [f"{k}={v}" for k, v in sorted(reqs.items())]
            info("counters   " + "  ".join(parts))
        if "tracked_conversations" in body:
            info(f"sessions   {body['tracked_conversations']} tracked "
                 f"(deepbridge sessions list)")
        if body.get("pow_pool_ready") is not None:
            info(f"pow pool   {body['pow_pool_ready']} pre-solved")

    # Which provider is Claude Code actually pointed at?
    provider = _claude_provider()
    if provider == "deepseek":
        ok("claude     using DeepBridge")
    elif provider == "claude":
        warn("claude     using the real Anthropic API (deepbridge on)")
    else:
        info(f"claude     {provider}")

    if not cfg.credentials_present(envp):
        warn("config     no credentials (deepbridge setup)")
    perm = cfg.check_permissions(envp)
    if perm:
        warn(f"config     {perm}")

    return 0


def _fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 86400}d"


def cmd_logs(args) -> int:
    root = project_root()
    paths = dmn.DaemonPaths(run_dir(root))
    return dmn.tail(paths.log_file, lines=args.lines, follow=args.follow)


# ---------------------------------------------------------------------------
# on / off — the Claude Code wiring
# ---------------------------------------------------------------------------

def _claude_settings_cmd(argv: list, env_extra: dict = None, quiet: bool = False):
    """
    Run the ~/.claude/settings.json helper as a module.

    Invoked as a subprocess rather than imported because it reads its target path from the
    environment at import time, and `on`/`off` need to vary that per call.
    """
    root = project_root()
    env = os.environ.copy()
    env["PYTHONPATH"] = root
    if env_extra:
        env.update(env_extra)
    try:
        return subprocess.run(
            [venv_python(root), "-m", "src.deepbridge.cli.claude_settings"] + argv,
            env=env, capture_output=quiet, text=True)
    except (OSError, subprocess.SubprocessError) as e:
        fail(f"could not update Claude Code settings: {e}")
        return None


def _switch_provider(argv: list) -> int:
    r = _claude_settings_cmd(argv)
    return r.returncode if r is not None else 1


def _running_inside_claude_code() -> bool:
    """
    True when this command is itself running inside a Claude Code session.

    Repointing ANTHROPIC_BASE_URL changes the provider for the session executing this
    command, which mid-conversation is a surprising way to lose your assistant. Detected via
    the environment Claude Code sets for its own child processes.
    """
    return bool(os.getenv("CLAUDE_CODE_VERSION") or os.getenv("CLAUDECODE"))


def _wire_claude(port: int, quiet: bool = True) -> None:
    if _running_inside_claude_code() and not os.getenv("DEEPBRIDGE_ALLOW_SELF_WIRE"):
        warn("skipped wiring: this command is running INSIDE Claude Code")
        info(f"      repointing it now would switch this session's provider mid-conversation.")
        info(f"      when ready, run from a normal terminal:  deepbridge on --port {port}")
        return
    r = _claude_settings_cmd(["deepseek"],
                             {"DEEPSEEK_PROXY_URL": f"http://127.0.0.1:{port}"},
                             quiet=quiet)
    if r is not None and r.returncode == 0:
        ok("Claude Code pointed at DeepBridge")
    elif r is not None:
        warn("could not update ~/.claude/settings.json automatically")
        info("run manually: deepbridge on")


def claude_settings_path() -> str:
    """Claude Code's settings file. Overridable so tests never touch the real one."""
    return os.path.expanduser(
        os.environ.get("CLAUDE_SETTINGS_PATH", "~/.claude/settings.json"))


def _claude_provider() -> str:
    import json
    path = claude_settings_path()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return "no ~/.claude/settings.json"
    url = ((data.get("env") or {}).get("ANTHROPIC_BASE_URL") or "").strip()
    if not url:
        return "claude"
    if "127.0.0.1" in url or "localhost" in url:
        return "deepseek"
    return f"custom ({url})"


def cmd_on(args) -> int:
    root = project_root()
    port = _resolve_port(args, root)
    head("Pointing Claude Code at DeepBridge")
    status, _ = dmn.health(port)
    if status != 200:
        warn(f"the proxy is not ready on port {port} — start it first (deepbridge start)")
    _wire_claude(port, quiet=False)
    info("Restart Claude Code for the change to take effect.")
    return 0


def cmd_off(args) -> int:
    head("Restoring Claude Code to the Anthropic API")
    rc = _switch_provider(["claude"])
    if rc == 0:
        ok("restored")
        info("Restart Claude Code for the change to take effect.")
    return rc


# ---------------------------------------------------------------------------
# sessions / doctor / update
# ---------------------------------------------------------------------------

def cmd_sessions(args) -> int:
    root = project_root()
    env = os.environ.copy()
    env["PYTHONPATH"] = root
    return subprocess.run(
        [venv_python(root), "-m", "src.deepbridge.cli.sessions"] + args.args,
        env=env).returncode


def cmd_doctor(args) -> int:
    root = project_root()
    py = venv_python(root)
    envp = cfg.env_path(root)
    paths = dmn.DaemonPaths(run_dir(root))
    port = _resolve_port(args, root)
    problems = 0

    head("DeepBridge doctor")
    info(f"install    {root}")
    info(f"python     {py}")

    if not os.path.exists(os.path.join(root, ".venv", "bin", "python")):
        warn("venv       missing (run scripts/setup.sh)")
        problems += 1
    else:
        # A venv records absolute paths and cannot be moved; catch that explicitly.
        try:
            r = subprocess.run([py, "-c", "import sys;print(sys.prefix)"],
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                warn("venv       broken — it cannot be relocated; run scripts/setup.sh --force")
                problems += 1
            else:
                ok("venv       usable")
        except (OSError, subprocess.SubprocessError):
            warn("venv       could not be checked")
            problems += 1

    missing = _missing_deps(py)
    if missing:
        fail(f"deps       missing: {', '.join(missing)}")
        problems += 1
    else:
        ok("deps       installed")

    if _chromium_present(py):
        ok("chromium   installed")
    else:
        fail("chromium   missing (deepbridge setup)")
        problems += 1

    if cfg.credentials_present(envp):
        ok("config     credentials present")
    else:
        fail("config     no credentials (deepbridge setup)")
        problems += 1
    perm = cfg.check_permissions(envp)
    if perm:
        warn(f"config     {perm}")
        problems += 1

    proc = dmn.discover(root)
    probe = (proc.port if proc and proc.port else port)
    status, body = dmn.health(probe)
    if proc and status == 200:
        ok(f"proxy      running (pid {proc.pid}, port {probe})")
    elif proc:
        warn(f"proxy      pid {proc.pid} alive but health says {status or 'nothing'}")
        problems += 1
    elif status == 200:
        warn(f"proxy      responding on {probe} but no matching process found")
    else:
        info("proxy      not running (deepbridge start)")
    if dmn.stale_pid_file(paths):
        info("           (cleaned up a stale pid file)")

    prov = _claude_provider()
    (ok if prov == "deepseek" else info)(f"claude     {prov}")

    print()
    if problems:
        warn(f"{problems} issue(s) found")
        return 1
    ok("no problems found")
    return 0


REPO = os.getenv("DEEPBRIDGE_REPO", "kenillakhani/deepbridge")
INSTALL_URL = os.getenv(
    "DEEPBRIDGE_INSTALL_URL",
    "https://deepbridge-releases.s3.ap-south-1.amazonaws.com/install.sh")


def cmd_update(args) -> int:
    """
    Re-run the installer, which fetches and swaps in the latest release.

    The installer preserves .env and data/, so updating never costs the user their
    credentials, browser login, or saved sessions.
    """
    head("Updating DeepBridge")
    if not shutil.which("curl"):
        fail("curl not found")
        return 1
    info(f"fetching {INSTALL_URL}")
    rc = subprocess.run(f"curl -fsSL {INSTALL_URL} | bash", shell=True).returncode
    if rc == 0:
        ok("updated — your login and saved sessions were kept")
    return rc


def cmd_uninstall(args) -> int:
    """Remove DeepBridge (keeps credentials and sessions unless --purge)."""
    root = project_root()
    script = os.path.join(root, "scripts", "uninstall.sh")
    if not os.path.exists(script):
        fail(f"uninstaller not found at {script}")
        return 1
    argv = [script] + (["--purge"] if args.purge else [])
    return subprocess.run(argv).returncode


def cmd_version(args) -> int:
    root = project_root()
    v = "unknown"
    vf = os.path.join(root, "VERSION")
    if os.path.exists(vf):
        with open(vf) as f:
            v = f.read().strip()
    print(f"deepbridge {v}")
    return 0


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="deepbridge",
        description="Run Claude Code against DeepSeek's free web chat.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  deepbridge setup                 configure your DeepSeek login (once)
  deepbridge start                 run the proxy and point Claude Code at it
  deepbridge start --headful       show the browser (to clear an anti-bot challenge)
  deepbridge start --foreground    stay attached, logs on this terminal
  deepbridge status                what is running, and which provider Claude Code uses
  deepbridge logs -f               follow the proxy log
  deepbridge off                   put Claude Code back on the real Anthropic API
  deepbridge sessions list         inspect the resume mappings
  deepbridge doctor                diagnose a broken install
""")
    sub = p.add_subparsers(dest="command")

    def common(sp):
        sp.add_argument("--port", type=int, help="port to serve on (default 5051)")
        sp.add_argument("--host", help="interface to bind (default 127.0.0.1)")

    s = sub.add_parser("setup", help="configure credentials and dependencies")
    s.add_argument("--force", action="store_true", help="re-enter credentials")
    s.set_defaults(fn=cmd_setup)

    s = sub.add_parser("start", help="start the proxy (daemon by default)")
    common(s)
    s.add_argument("--foreground", "-f", action="store_true",
                   help="run attached instead of detaching")
    s.add_argument("--headless", dest="headless", action="store_true", default=None,
                   help="run the browser headless")
    s.add_argument("--headful", dest="headless", action="store_false",
                   help="show the browser window (default; needed for a challenge)")
    s.add_argument("--no-wire", dest="wire", action="store_false", default=True,
                   help="do not touch ~/.claude/settings.json")
    s.add_argument("--timeout", type=float, default=180.0,
                   help="seconds to wait for readiness (default 180)")
    s.add_argument("--debug", action="store_true", help="verbose logs + request dumps")
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("stop", help="stop the proxy")
    s.add_argument("--unwire", action="store_true",
                   help="also restore Claude Code to the Anthropic API")
    s.set_defaults(fn=cmd_stop)

    s = sub.add_parser("restart", help="restart the proxy")
    common(s)
    s.add_argument("--headless", dest="headless", action="store_true", default=None)
    s.add_argument("--headful", dest="headless", action="store_false")
    s.add_argument("--no-wire", dest="wire", action="store_false", default=True)
    s.add_argument("--timeout", type=float, default=180.0)
    s.add_argument("--debug", action="store_true")
    s.set_defaults(fn=cmd_restart, foreground=False)

    s = sub.add_parser("status", help="show what is running")
    common(s)
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("logs", help="show the proxy log")
    s.add_argument("-n", "--lines", type=int, default=40)
    s.add_argument("-f", "--follow", action="store_true")
    s.set_defaults(fn=cmd_logs)

    s = sub.add_parser("on", help="point Claude Code at DeepBridge")
    common(s)
    s.set_defaults(fn=cmd_on)

    s = sub.add_parser("off", help="restore Claude Code to the Anthropic API")
    s.set_defaults(fn=cmd_off)

    s = sub.add_parser("sessions", help="inspect/manage resume mappings")
    s.add_argument("args", nargs=argparse.REMAINDER,
                   help="list | show <id> | forget <id> | export | import | prune")
    s.set_defaults(fn=cmd_sessions)

    s = sub.add_parser("doctor", help="diagnose the install")
    common(s)
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("update", help="update to the latest release")
    s.set_defaults(fn=cmd_update)

    s = sub.add_parser("uninstall", help="remove DeepBridge")
    s.add_argument("--purge", action="store_true",
                   help="also delete credentials, browser profile and saved sessions")
    s.set_defaults(fn=cmd_uninstall)

    s = sub.add_parser("version", help="print the version")
    s.set_defaults(fn=cmd_version)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
