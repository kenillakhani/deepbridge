"""
`deepbridge config` — the settings surface that replaces exporting env vars.

The distinction these tests protect: a setting the proxy re-reads per request can be pushed to
a RUNNING proxy, while everything in config/settings.py is frozen at import. Reporting
"applied" for the second kind would be a lie the user only discovers when the behaviour never
changes, so the two paths are asserted separately.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.deepbridge.cli import config as cfg
from src.deepbridge.cli import configcmd
from src.deepbridge.cli import settings_spec as spec


def _env() -> str:
    return os.path.join(tempfile.mkdtemp(), ".env")


# --- the registry ---------------------------------------------------------

def test_every_setting_has_a_unique_key_and_env_var():
    keys = [s.key for s in spec.SETTINGS]
    envs = [s.env for s in spec.SETTINGS]
    assert len(keys) == len(set(keys))
    assert len(envs) == len(set(envs))


def test_registry_covers_the_settings_the_proxy_actually_reads():
    # If a setting is added to effort.py/websearch.py but not here, it stays invisible to the
    # CLI — which is the whole problem this feature exists to fix.
    for env in ("DEEPBRIDGE_THINKING_THRESHOLD", "DEEPBRIDGE_EFFORT",
                "DEEPBRIDGE_EFFORT_DEFAULT", "DEEPBRIDGE_WEB_SEARCH"):
        assert env in spec.BY_ENV, f"{env} is read by the proxy but not exposed in the CLI"
        assert spec.BY_ENV[env].live, f"{env} is read per request, so it should be live"


def test_server_settings_are_not_marked_live():
    # These are class attributes in config/settings.py, evaluated once at import.
    for key in ("port", "host", "headless", "debug"):
        assert not spec.BY_KEY[key].live, f"{key} cannot change without a restart"


def test_validate_rejects_values_outside_the_choices():
    s = spec.BY_KEY["thinking-threshold"]
    assert s.validate("high") is None
    assert s.validate("bogus") is not None
    assert "low" in s.validate("bogus"), "the message should name the valid values"


def test_resolve_names_the_known_settings_on_a_typo():
    try:
        spec.resolve("web_search")     # underscore instead of hyphen
    except ValueError as e:
        # ValueError, not KeyError: str() on a KeyError adds repr quotes, and the CLI prints
        # this message verbatim.
        assert "web-search" in str(e)
        assert not str(e).startswith('"'), "message must not arrive pre-quoted"
    else:
        raise AssertionError("a bad key must raise")


def test_on_off_maps_to_the_wire_values_the_proxy_reads():
    s = spec.BY_KEY["debug"]
    assert spec.to_env_value(s, "on") == "1"
    assert spec.to_env_value(s, "off") == "0"
    assert spec.from_env_value(s, "1") == "on"
    assert spec.from_env_value(s, "0") == "off"
    assert spec.from_env_value(s, None) == spec.UNSET


# --- reading and rendering -----------------------------------------------

def test_unset_settings_report_as_auto():
    values = configcmd.effective(_env())
    assert values["effort"] == spec.UNSET


def test_saved_value_is_reported():
    p = _env()
    cfg.write_env(p, {"DEEPBRIDGE_THINKING_THRESHOLD": "low"})
    assert configcmd.effective(p)["thinking-threshold"] == "low"


def test_table_is_plain_text_with_no_escape_codes():
    # This is the non-TTY path: piping into grep must not receive terminal control codes.
    out = configcmd.render_table(_env())
    assert "\033" not in out
    assert "thinking-threshold" in out
    assert out.endswith("\n")


def test_table_shows_defaults_explicitly():
    # "auto" alone reads like a missing value; the default should be visible.
    out = configcmd.render_table(_env())
    assert "high (default)" in out


# --- writing --------------------------------------------------------------

def test_set_persists_to_env_file():
    p = _env()
    configcmd.apply_value(p, 59999, "thinking-threshold", "low")
    assert cfg.read_env(p)["DEEPBRIDGE_THINKING_THRESHOLD"] == "low"


def test_unset_removes_the_key_entirely():
    p = _env()
    configcmd.apply_value(p, 59999, "thinking-threshold", "low")
    configcmd.apply_value(p, 59999, "thinking-threshold", None)
    assert "DEEPBRIDGE_THINKING_THRESHOLD" not in cfg.read_env(p)
    assert configcmd.effective(p)["thinking-threshold"] == spec.UNSET


def test_web_search_auto_is_stored_as_absence():
    """
    `auto` is the tri-state's third value, expressed by the variable NOT being set.

    Writing the literal string "auto" would make websearch._env_flag log a warning and ignore
    it — same end behaviour by luck, but a warning on every request.
    """
    p = _env()
    configcmd.apply_value(p, 59999, "web-search", "off")
    assert cfg.read_env(p)["DEEPBRIDGE_WEB_SEARCH"] == "0"
    configcmd.apply_value(p, 59999, "web-search", "auto")
    assert "DEEPBRIDGE_WEB_SEARCH" not in cfg.read_env(p)


def test_restart_required_setting_is_not_claimed_as_applied():
    applied, detail = configcmd.apply_value(_env(), 59999, "port", "6000")
    assert applied is False
    assert "restart" in detail


def test_live_setting_reports_not_applied_when_no_proxy_is_running():
    # Port 59999 has nothing on it. Saving still happens; the caller must be told it is not live.
    p = _env()
    applied, detail = configcmd.apply_value(p, 59999, "web-search", "off")
    assert applied is False
    assert detail == "", "a down proxy is a normal outcome, not an error to report"
    assert cfg.read_env(p)["DEEPBRIDGE_WEB_SEARCH"] == "0", "must still be saved"


def test_env_file_keeps_owner_only_permissions():
    # It sits beside the DeepSeek password in the same file.
    import stat
    p = _env()
    configcmd.apply_value(p, 59999, "web-search", "off")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600


def test_writing_a_setting_preserves_unrelated_keys():
    p = _env()
    cfg.write_env(p, {"DEEPSEEK_EMAIL": "a@b.com"})
    configcmd.apply_value(p, 59999, "web-search", "off")
    assert cfg.read_env(p)["DEEPSEEK_EMAIL"] == "a@b.com"


# --- value cycling used by the interactive screen -------------------------

def test_cycle_walks_choices_and_includes_unset():
    s = spec.BY_KEY["web-search"]
    seen = set()
    v = spec.UNSET
    for _ in range(8):
        v = configcmd._cycle(s, v, 1)
        seen.add(v)
    assert {"on", "off", "auto"} <= seen


def test_cycle_reverses():
    s = spec.BY_KEY["thinking-threshold"]
    assert configcmd._cycle(s, configcmd._cycle(s, "high", 1), -1) == "high"


def test_cycle_leaves_free_form_settings_alone():
    # `host` takes any string, so there is nothing to cycle through.
    s = spec.BY_KEY["host"]
    assert configcmd._cycle(s, "127.0.0.1", 1) == "127.0.0.1"


def test_screen_refuses_to_run_without_readable_stdin():
    """
    A tty-looking stdout does not guarantee a keyboard.

    `deepbridge config < /dev/null` and some CI shells would otherwise reach curses' getch()
    and block forever. Returning non-zero makes the caller fall back to the plain table.
    """
    import io

    saved = sys.stdin
    try:
        sys.stdin = io.StringIO("")        # not a tty
        assert configcmd.run_screen(_env(), 59999) == 1
    finally:
        sys.stdin = saved


def test_screen_keypress_path_persists_and_reports():
    """
    The exact sequence a keypress performs: cycle the value, then apply it.

    Driving real curses in a test is brittle, so the branch's logic is asserted directly —
    the curses layer above it only translates a keycode into this call.
    """
    p = _env()
    s = spec.BY_KEY["thinking-threshold"]
    new = configcmd._cycle(s, configcmd.effective(p)[s.key], 1)
    assert new != spec.UNSET, "cycling from the default must produce a real value to save"
    applied, _ = configcmd.apply_value(p, 59999, s.key, new)
    assert cfg.read_env(p)["DEEPBRIDGE_THINKING_THRESHOLD"] == new
    assert applied is False, "no proxy on 59999, so it saves without claiming to be live"
