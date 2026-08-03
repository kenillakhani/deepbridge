"""
Tests for the CLI: config file handling, process discovery, and port selection.

These deliberately avoid touching anything real — no proxy is started, no browser is
launched, and CLAUDE_SETTINGS_PATH is redirected so the developer's own Claude Code config is
never modified (a lesson learned the hard way: testing the wiring against the live file
repoints the session running the tests).
"""
import json
import os
import socket
import stat
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.deepbridge.cli import config as cfg
from src.deepbridge.cli import daemon as dmn
from src.deepbridge.cli import main as cli


# ---------------------------------------------------------------------------
# .env handling
# ---------------------------------------------------------------------------

def _tmp_env(content: str = "") -> str:
    d = tempfile.mkdtemp()
    p = os.path.join(d, ".env")
    if content:
        with open(p, "w") as f:
            f.write(content)
    return p


def test_write_env_creates_file_with_owner_only_permissions():
    """The file holds a password, so it must not be group/world readable."""
    p = _tmp_env()
    cfg.write_env(p, {"DEEPSEEK_EMAIL": "a@b.com", "DEEPSEEK_PASSWORD": "pw"})
    mode = stat.S_IMODE(os.stat(p).st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"


def test_write_env_preserves_comments_and_unmanaged_keys():
    p = _tmp_env("# my notes\nOTHER_KEY=keepme\nDEEPSEEK_EMAIL=old@x.com\n")
    cfg.write_env(p, {"DEEPSEEK_EMAIL": "new@x.com"})
    text = open(p).read()
    assert "# my notes" in text
    assert "OTHER_KEY=keepme" in text
    assert "DEEPSEEK_EMAIL=new@x.com" in text
    assert "old@x.com" not in text


def test_write_env_uncomments_a_template_key_rather_than_duplicating():
    p = _tmp_env("# PROXY_PORT=5051\n")
    cfg.write_env(p, {"PROXY_PORT": "6000"})
    lines = [ln for ln in open(p).read().splitlines() if "PROXY_PORT" in ln]
    assert lines == ["PROXY_PORT=6000"], lines


def test_read_env_ignores_the_ambient_environment():
    """
    Credentials must come from the FILE. Reading os.environ would make a fresh install look
    configured because an unrelated shell happened to export DEEPSEEK_EMAIL.
    """
    p = _tmp_env("DEEPSEEK_EMAIL=file@x.com\n")
    os.environ["DEEPSEEK_EMAIL"] = "env@evil.com"
    try:
        assert cfg.read_env(p)["DEEPSEEK_EMAIL"] == "file@x.com"
    finally:
        os.environ.pop("DEEPSEEK_EMAIL", None)


def test_credentials_present_rejects_the_example_placeholders():
    """A copied .env.example must not count as configured."""
    p = _tmp_env("DEEPSEEK_EMAIL=your_email@example.com\n"
                 "DEEPSEEK_PASSWORD=your_password_here\n")
    assert cfg.credentials_present(p) is False

    p2 = _tmp_env("DEEPSEEK_EMAIL=real@x.com\nDEEPSEEK_PASSWORD=hunter2\n")
    assert cfg.credentials_present(p2) is True


def test_credentials_present_false_when_missing_or_empty():
    assert cfg.credentials_present("/nonexistent/.env") is False
    assert cfg.credentials_present(_tmp_env("DEEPSEEK_EMAIL=a@b.com\n")) is False


def test_check_permissions_flags_a_world_readable_env():
    p = _tmp_env("DEEPSEEK_PASSWORD=pw\n")
    os.chmod(p, 0o644)
    assert "chmod 600" in (cfg.check_permissions(p) or "")
    os.chmod(p, 0o600)
    assert cfg.check_permissions(p) is None


# ---------------------------------------------------------------------------
# Port selection
# ---------------------------------------------------------------------------

def test_find_free_port_returns_the_preferred_port_when_free():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    # The socket is closed, so `free` should be available again.
    assert dmn.find_free_port(free) == free


def test_find_free_port_steps_past_an_occupied_port():
    """
    A busy default must not stop the proxy from starting: take the next port instead of
    failing with "address already in use".
    """
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    occupied = s.getsockname()[1]
    try:
        chosen = dmn.find_free_port(occupied)
        assert chosen is not None and chosen > occupied
        assert dmn.port_is_free(chosen)
    finally:
        s.close()


def test_port_is_free_reports_an_occupied_port():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert dmn.port_is_free(port) is False
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Process discovery — the pid file is a hint, not the truth
# ---------------------------------------------------------------------------

def test_proxy_cmdline_matcher_accepts_a_real_invocation():
    assert dmn._is_proxy_cmdline(".venv/bin/python scripts/proxy_server.py")
    assert dmn._is_proxy_cmdline("/usr/bin/python3 /opt/db/scripts/proxy_server.py")


def test_proxy_cmdline_matcher_rejects_shells_that_merely_mention_the_path():
    """
    Regression: matching "the command line contains our path" also matched shells, editors and
    greps referencing the directory — and `stop` would then have signalled an unrelated
    process.
    """
    assert not dmn._is_proxy_cmdline(
        "/bin/zsh -c cd /opt/db && cat scripts/proxy_server.py")
    assert not dmn._is_proxy_cmdline("grep -rn foo /opt/db/scripts/proxy_server.py")
    assert not dmn._is_proxy_cmdline("vim scripts/proxy_server.py")
    assert not dmn._is_proxy_cmdline("")


def test_discover_returns_none_when_no_proxy_runs():
    assert dmn.discover(tempfile.mkdtemp()) is None


def test_stale_pid_file_is_detected_and_removed():
    """
    A pid file left by a crash, reboot or kill -9 must not be reported as a running proxy.
    """
    d = tempfile.mkdtemp()
    paths = dmn.DaemonPaths(d)
    paths.ensure()
    # PID 999999 will not exist.
    with open(paths.pid_file, "w") as f:
        json.dump({"pid": 999999, "port": 5051}, f)
    assert dmn.stale_pid_file(paths) == 999999
    assert not os.path.exists(paths.pid_file), "stale pid file should be cleaned up"
    assert dmn.read_pid(paths) is None


def test_write_pid_is_atomic_and_readable():
    d = tempfile.mkdtemp()
    paths = dmn.DaemonPaths(d)
    dmn.write_pid(paths, os.getpid(), 5051)
    info = dmn.pid_info(paths)
    assert info["pid"] == os.getpid()
    assert info["port"] == 5051
    assert "started_at" in info
    assert not os.path.exists(paths.pid_file + ".tmp")


def test_health_returns_none_when_nothing_is_listening():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    status, body = dmn.health(dead_port, timeout=1.0)
    assert status is None and body is None


# ---------------------------------------------------------------------------
# Claude Code wiring safety
# ---------------------------------------------------------------------------

def test_self_wire_guard_trips_inside_claude_code():
    """
    Repointing ANTHROPIC_BASE_URL from inside Claude Code switches the provider for the
    session running the command. `start` must refuse rather than hijack it.
    """
    saved = os.environ.get("CLAUDECODE")
    try:
        os.environ["CLAUDECODE"] = "1"
        assert cli._running_inside_claude_code() is True
        os.environ.pop("CLAUDECODE")
        os.environ.pop("CLAUDE_CODE_VERSION", None)
        assert cli._running_inside_claude_code() is False
    finally:
        if saved is not None:
            os.environ["CLAUDECODE"] = saved


def test_claude_settings_path_is_overridable():
    """Tests must never read or write the developer's real Claude Code settings."""
    saved = os.environ.get("CLAUDE_SETTINGS_PATH")
    try:
        os.environ["CLAUDE_SETTINGS_PATH"] = "/tmp/db_test_only.json"
        assert cli.claude_settings_path() == "/tmp/db_test_only.json"
    finally:
        if saved is None:
            os.environ.pop("CLAUDE_SETTINGS_PATH", None)
        else:
            os.environ["CLAUDE_SETTINGS_PATH"] = saved


def test_claude_provider_reports_deepseek_for_a_local_url():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "settings.json")
    saved = os.environ.get("CLAUDE_SETTINGS_PATH")
    try:
        os.environ["CLAUDE_SETTINGS_PATH"] = p
        with open(p, "w") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:5051"}}, f)
        assert cli._claude_provider() == "deepseek"

        with open(p, "w") as f:
            json.dump({"env": {}}, f)
        assert cli._claude_provider() == "claude"

        with open(p, "w") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": "https://corp.example.com"}}, f)
        assert "custom" in cli._claude_provider()
    finally:
        if saved is None:
            os.environ.pop("CLAUDE_SETTINGS_PATH", None)
        else:
            os.environ["CLAUDE_SETTINGS_PATH"] = saved


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def test_parser_exposes_every_documented_subcommand():
    parser = cli.build_parser()
    for cmd in ("setup", "start", "stop", "restart", "status", "logs", "claude", "config",
                "help", "on", "off", "sessions", "doctor", "update", "uninstall", "version"):
        args = parser.parse_args([cmd])
        assert hasattr(args, "fn"), f"{cmd} has no handler"


def test_start_does_not_touch_global_config_by_default():
    """
    `start` must NOT rewrite ~/.claude/settings.json.

    Wiring globally switches every Claude Code session, which makes running one task on
    DeepSeek and another on Anthropic impossible. Per-session routing (`deepbridge`) replaced
    it, so wiring is opt-in.
    """
    args = cli.build_parser().parse_args(["start"])
    assert args.foreground is False, "start must daemonise by default"
    assert args.wire is False, "start must leave the user's Claude Code config alone"
    assert args.headless is None, "headless should be unset so .env/default decides"


def test_start_flags_parse():
    p = cli.build_parser()
    assert p.parse_args(["start", "--foreground"]).foreground is True
    assert p.parse_args(["start", "--headless"]).headless is True
    assert p.parse_args(["start", "--headful"]).headless is False
    assert p.parse_args(["start", "--wire"]).wire is True
    # Kept as a no-op alias so existing scripts keep working now that it is the default.
    assert p.parse_args(["start", "--no-wire"]).wire is False
    assert p.parse_args(["start", "--port", "6000"]).port == 6000


def test_fmt_age_is_human_readable():
    assert cli._fmt_age(5) == "5s"
    assert cli._fmt_age(120) == "2m"
    assert cli._fmt_age(3700).startswith("1h")
    assert cli._fmt_age(90000).endswith("d")
    # Regression: status once printed "up 20663d" from adding uptime to the current epoch.
    assert cli._fmt_age(0) == "0s"


def test_mask_email_hides_most_of_the_local_part():
    assert cli._mask_email("kenil@gmail.com") == "ke***@gmail.com"
    assert "***" in cli._mask_email("a@b.com")
    assert cli._mask_email("garbage") == "***"


if __name__ == "__main__":
    import traceback

    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception:
            print(f"  FAIL  {t.__name__}")
            traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")


# ---------------------------------------------------------------------------
# settings backups — must not accumulate, must not litter ~/.claude
# ---------------------------------------------------------------------------

def _switch_env(tmp):
    """Point the settings helper at a throwaway file + backup dir."""
    claude_dir = os.path.join(tmp, "claude")
    os.makedirs(claude_dir, exist_ok=True)
    settings = os.path.join(claude_dir, "settings.json")
    with open(settings, "w") as f:
        json.dump({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:48219"}}, f)
    os.environ["CLAUDE_SETTINGS_PATH"] = settings
    os.environ["DEEPBRIDGE_BACKUP_DIR"] = os.path.join(tmp, "backups")
    return settings


def _reload_switch():
    """Re-import the settings helper so it picks up the patched env vars."""
    import importlib
    import src.deepbridge.cli.claude_settings as sp
    return importlib.reload(sp)


def test_backups_are_capped_and_do_not_grow_without_limit():
    """
    Regression: every switch wrote a new `settings.json.bak.<epoch>` and nothing ever removed
    them, so ~/.claude filled up one file at a time.
    """
    tmp = tempfile.mkdtemp()
    saved = (os.environ.get("CLAUDE_SETTINGS_PATH"),
             os.environ.get("DEEPBRIDGE_BACKUP_DIR"),
             os.environ.get("DEEPBRIDGE_KEEP_BACKUPS"))
    try:
        os.environ["DEEPBRIDGE_KEEP_BACKUPS"] = "3"
        settings = _switch_env(tmp)
        sp = _reload_switch()

        for i in range(9):
            state = sp._load()
            state.setdefault("env", {})["ANTHROPIC_BASE_URL"] = f"http://x/{i}"
            # Distinct backup names come from a second-resolution stamp; force uniqueness.
            sp.time.strftime = lambda fmt, _i=i: f"stamp{_i:02d}"
            sp._atomic_write(state)

        backups = os.listdir(os.path.join(tmp, "backups"))
        assert len(backups) == 3, f"expected 3 retained backups, got {len(backups)}"
        # The newest are kept.
        assert "settings.json.stamp08" in backups
    finally:
        for key, val in zip(("CLAUDE_SETTINGS_PATH", "DEEPBRIDGE_BACKUP_DIR",
                             "DEEPBRIDGE_KEEP_BACKUPS"), saved):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        _reload_switch()


def test_backups_live_outside_the_claude_directory():
    """DeepBridge must not drop files into a config directory it does not own."""
    tmp = tempfile.mkdtemp()
    saved = (os.environ.get("CLAUDE_SETTINGS_PATH"),
             os.environ.get("DEEPBRIDGE_BACKUP_DIR"))
    try:
        settings = _switch_env(tmp)
        sp = _reload_switch()
        sp._atomic_write(sp._load())

        claude_files = os.listdir(os.path.dirname(settings))
        assert claude_files == ["settings.json"], f"litter in ~/.claude: {claude_files}"
        assert os.listdir(os.path.join(tmp, "backups")), "no backup was written"
    finally:
        for key, val in zip(("CLAUDE_SETTINGS_PATH", "DEEPBRIDGE_BACKUP_DIR"), saved):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        _reload_switch()


def test_backup_is_owner_readable_only():
    """settings.json can hold API keys, so copies of it must not be world-readable."""
    tmp = tempfile.mkdtemp()
    saved = (os.environ.get("CLAUDE_SETTINGS_PATH"),
             os.environ.get("DEEPBRIDGE_BACKUP_DIR"))
    try:
        settings = _switch_env(tmp)
        os.chmod(settings, 0o644)          # the permissive mode a backup used to inherit
        sp = _reload_switch()
        sp._atomic_write(sp._load())

        bdir = os.path.join(tmp, "backups")
        for name in os.listdir(bdir):
            mode = stat.S_IMODE(os.stat(os.path.join(bdir, name)).st_mode)
            assert mode == 0o600, f"{name} is {oct(mode)}, expected 0600"
    finally:
        for key, val in zip(("CLAUDE_SETTINGS_PATH", "DEEPBRIDGE_BACKUP_DIR"), saved):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        _reload_switch()


def test_legacy_bak_files_are_cleaned_up():
    """An existing install must self-clean the files earlier versions left behind."""
    tmp = tempfile.mkdtemp()
    saved = (os.environ.get("CLAUDE_SETTINGS_PATH"),
             os.environ.get("DEEPBRIDGE_BACKUP_DIR"))
    try:
        settings = _switch_env(tmp)
        for i in range(4):
            with open(f"{settings}.bak.17853914{i}", "w") as f:
                f.write("{}")
        sp = _reload_switch()
        removed = sp._cleanup_legacy_backups()
        assert removed == 4
        assert os.listdir(os.path.dirname(settings)) == ["settings.json"]
    finally:
        for key, val in zip(("CLAUDE_SETTINGS_PATH", "DEEPBRIDGE_BACKUP_DIR"), saved):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        _reload_switch()
