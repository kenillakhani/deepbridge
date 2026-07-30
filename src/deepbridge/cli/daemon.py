"""
Daemon lifecycle: start detached, wait for readiness, stop cleanly, report status.

`deepbridge start` returns you to your shell with a working proxy, which means detaching the
process, then WAITING until it is actually serving before claiming success. That wait matters
here more than for most daemons: the browser has to log in to DeepSeek (~10s, sometimes an
anti-bot challenge), and a proxy that is listening but not yet logged in would accept a
Claude Code request and fail it. `/health` returns 503 until the session is live, so
readiness is a real signal rather than a guess.

State lives in one directory (default ~/.deepbridge/run):
    proxy.pid   — the detached PID
    proxy.log   — stdout/stderr, tailable via `deepbridge logs`
"""
import errno
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass
class DaemonPaths:
    run_dir: str

    @property
    def pid_file(self) -> str:
        return os.path.join(self.run_dir, "proxy.pid")

    @property
    def log_file(self) -> str:
        return os.path.join(self.run_dir, "proxy.log")

    def ensure(self) -> None:
        os.makedirs(self.run_dir, exist_ok=True)


def discover(root: str, port: Optional[int] = None) -> Optional["Proc"]:
    """
    Find the RUNNING proxy by inspecting live processes — the PID file is only a hint.

    A pid file is not the truth: it goes stale on a crash, a reboot, or a `kill -9`, and it
    misses a proxy someone started by hand (`python scripts/proxy_server.py`) or from another
    shell. Reporting from the file therefore produces confident nonsense in exactly the
    situations where you most need the truth.

    So: enumerate real processes owned by this user whose command line is this install's
    proxy_server.py. Cross-check with the pid file only to recover the port it was started
    on, and to notice a stale file worth cleaning up.
    """
    real_root = os.path.realpath(root)
    me = os.getpid()
    for pid, cmdline in _list_processes():
        if pid == me:
            continue
        # Must actually BE a python running proxy_server.py. Matching on "the command line
        # mentions our path" is wrong: it also matches shells, editors and greps that merely
        # reference the directory — and `stop` would then signal an unrelated process.
        if not _is_proxy_cmdline(cmdline):
            continue
        # The proxy is launched with a RELATIVE script path (cwd=root), so the install is
        # identified by the process's working directory rather than by its argv text.
        cwd = _cwd_of(pid)
        if cwd is not None:
            if os.path.realpath(cwd) != real_root:
                continue
        elif real_root not in cmdline:
            continue        # cannot confirm the cwd — only accept an explicit absolute match
        return Proc(pid=pid, port=port or _port_of(pid) or 0, cmdline=cmdline)
    return None


def _is_proxy_cmdline(cmdline: str) -> bool:
    """True when this command line is a Python interpreter running our proxy entrypoint."""
    parts = cmdline.split()
    if not parts:
        return False
    # argv[0] must look like a python, and the script must appear as an ARGUMENT — not merely
    # be mentioned somewhere inside a longer shell command.
    if not os.path.basename(parts[0]).startswith("python"):
        return False
    return any(p.endswith("proxy_server.py") for p in parts[1:])


def _cwd_of(pid: int) -> Optional[str]:
    """The process's working directory via lsof, or None if it cannot be determined."""
    try:
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:].strip()
    return None


@dataclass
class Proc:
    pid: int
    port: int
    cmdline: str


def _list_processes():
    """[(pid, command_line)] for this user's processes. Empty if ps is unavailable."""
    try:
        out = subprocess.run(["ps", "-x", "-o", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_str, _, cmd = line.partition(" ")
        try:
            rows.append((int(pid_str), cmd.strip()))
        except ValueError:
            continue
    return rows


def _port_of(pid: int) -> Optional[int]:
    """The TCP port `pid` is listening on, via lsof. None if it cannot be determined."""
    try:
        out = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if ":" in line and "LISTEN" in line:
            tail = line.rsplit(":", 1)[-1]
            digits = "".join(ch for ch in tail if ch.isdigit())
            if digits:
                return int(digits)
    return None


def read_pid(paths: DaemonPaths) -> Optional[int]:
    """
    The PID recorded in the pid file, if that process is still alive and still ours.

    Retained for the stop path, which needs the id we started. Prefer `discover()` for
    reporting — see the note there on why a pid file cannot be the source of truth.
    """
    try:
        with open(paths.pid_file) as f:
            data = json.load(f)
        pid = int(data.get("pid"))
    except (OSError, ValueError, TypeError):
        return None
    if not _alive(pid):
        _unlink(paths.pid_file)
        return None
    # Guard against PID reuse: the recorded command must still look like our proxy.
    if not _is_our_process(pid):
        _unlink(paths.pid_file)
        return None
    return pid


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError as e:
        if e.errno == errno.ESRCH:
            return False
        if e.errno == errno.EPERM:      # exists but owned by someone else
            return True
    return True


def _is_our_process(pid: int) -> bool:
    """Best-effort check that `pid` is a DeepBridge proxy and not a recycled id."""
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return True          # cannot tell — assume it is ours rather than killing state
    return "proxy_server.py" in out or "deepbridge" in out.lower()


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def write_pid(paths: DaemonPaths, pid: int, port: int) -> None:
    paths.ensure()
    tmp = paths.pid_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"pid": pid, "port": port, "started_at": time.time()}, f)
    os.replace(tmp, paths.pid_file)      # atomic: never a half-written pid file


def stale_pid_file(paths: DaemonPaths) -> Optional[int]:
    """The pid recorded in a pid file whose process is gone, else None (and clean it up)."""
    try:
        with open(paths.pid_file) as f:
            pid = int(json.load(f).get("pid"))
    except (OSError, ValueError, TypeError):
        return None
    if _alive(pid) and _is_our_process(pid):
        return None
    _unlink(paths.pid_file)
    return pid


def pid_info(paths: DaemonPaths) -> dict:
    try:
        with open(paths.pid_file) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing is listening on `port`."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(preferred: int, host: str = "127.0.0.1", tries: int = 20) -> Optional[int]:
    """
    `preferred` if it is free, else the next free port above it.

    Falling back beats failing: the default 5051 is often taken by a previous run that did not
    shut down, or by an unrelated service, and "port in use" is not something a user should
    have to resolve by hand before they can work. The chosen port is reported and written to
    the pid file, and Claude Code is wired to that exact port.
    """
    for candidate in range(preferred, preferred + tries):
        if port_is_free(candidate, host):
            return candidate
    return None


def health(port: int, timeout: float = 2.0) -> Tuple[Optional[int], Optional[dict]]:
    """
    Poll /health. Returns (status_code, body) — (None, None) if nothing is listening.

    503 is a real answer, not a failure: it means "process up, browser still logging in".
    """
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except Exception:
            return e.code, None
    except Exception:
        return None, None


def wait_until_ready(port: int, timeout: float, on_tick=None) -> Tuple[bool, Optional[dict]]:
    """
    Block until /health reports ready (200), or `timeout` elapses.

    `on_tick(elapsed, status, body)` is called each poll so the caller can show progress —
    the first run can take a while (login, possibly a challenge) and silence looks like a hang.
    """
    deadline = time.time() + timeout
    last_body = None
    while time.time() < deadline:
        status, body = health(port)
        last_body = body or last_body
        if status == 200:
            return True, body
        if on_tick:
            on_tick(time.time() - (deadline - timeout), status, body)
        time.sleep(1.0)
    return False, last_body


def spawn(project_root: str, python: str, env: dict, paths: DaemonPaths) -> int:
    """
    Launch the proxy fully detached and return its PID.

    `start_new_session=True` puts it in its own session so it survives the terminal closing
    and does not receive the shell's Ctrl-C. stdout/stderr go to the log file, which is the
    only place a detached process can usefully report anything.
    """
    paths.ensure()
    log = open(paths.log_file, "a", buffering=1)
    log.write(f"\n=== deepbridge start {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
    proc = subprocess.Popen(
        [python, os.path.join(project_root, "scripts", "proxy_server.py")],
        cwd=project_root,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def stop(paths: DaemonPaths, timeout: float = 20.0,
         root: Optional[str] = None) -> Tuple[bool, str]:
    """
    Stop the proxy with SIGTERM and wait for it to exit.

    Finds the process by inspecting the OS (falling back to the pid file), so it can also stop
    a proxy started by hand or from another shell — the common case where a pid-file-only
    implementation reports "not running" while a browser is very much still open.

    SIGTERM (not SIGKILL) because the proxy installs a handler that closes the Playwright
    browser on its owning thread; killing it outright orphans Chromium, which then holds
    memory and a lock on the shared profile.
    """
    pid = None
    if root:
        proc = discover(root)
        pid = proc.pid if proc else None
    if pid is None:
        pid = read_pid(paths)
    if pid is None:
        return False, "not running"

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        _unlink(paths.pid_file)
        return False, f"could not signal pid {pid}: {e}"

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _alive(pid):
            _unlink(paths.pid_file)
            return True, f"stopped (pid {pid})"
        time.sleep(0.3)

    # Refused to go: escalate, otherwise `start` would keep refusing as "already running".
    try:
        os.kill(pid, signal.SIGKILL)
        time.sleep(0.5)
    except OSError:
        pass
    _unlink(paths.pid_file)
    return True, f"force-killed (pid {pid} ignored SIGTERM)"


def tail(path: str, lines: int = 40, follow: bool = False) -> int:
    """Print the last `lines` of the log, optionally following. Returns an exit code."""
    if not os.path.exists(path):
        print(f"  no log yet at {path}")
        return 1
    if follow:
        os.execvp("tail", ["tail", "-n", str(lines), "-f", path])
    try:
        out = subprocess.run(["tail", "-n", str(lines), path],
                             capture_output=True, text=True, timeout=10).stdout
        print(out, end="")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  could not read log: {e}")
        return 1
    return 0
