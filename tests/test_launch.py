"""
Per-session launching: `deepbridge` opens Claude Code on DeepSeek without going global.

`deepbridge on` rewrites ~/.claude/settings.json, which switches EVERY Claude Code session.
These tests pin the replacement: a per-invocation `--settings` file routes one session, so a
plain `claude` in another terminal still reaches Anthropic and both can run at once.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.deepbridge.cli import launch as lch
from src.deepbridge.cli import main as cli


def test_settings_file_sets_base_url_to_the_proxy():
    d = tempfile.mkdtemp()
    path = lch.write_session_settings(d, 7777)
    data = json.load(open(path))
    assert data["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:7777"


def test_settings_file_includes_a_placeholder_api_key():
    """
    Regression: with only a base URL, Claude Code stops at "Not logged in · /login".

    `--settings` replaces the env block rather than merging, so the global file's credential
    is not inherited and the session never sends a request. The value is irrelevant (the proxy
    never authenticates it) but it has to be present.
    """
    d = tempfile.mkdtemp()
    data = json.load(open(lch.write_session_settings(d, 7777)))
    key = data["env"].get("ANTHROPIC_API_KEY")
    assert key, "a session with no API key cannot send anything"
    assert "deepbridge" in key, "the placeholder should be identifiable as not a real key"


def test_settings_file_pre_approves_our_own_placeholder_key():
    """
    Regression: Claude Code interrupted startup to ask about the key WE just wrote.

    An unrecognised ANTHROPIC_API_KEY triggers "Detected a custom API key in your
    environment · Do you want to use this API key?", where the *recommended* answer is No —
    which leaves the session unable to reach the proxy. Pre-approving it removes a question
    the user has no way to answer well.
    """
    d = tempfile.mkdtemp()
    data = json.load(open(lch.write_session_settings(d, 7777)))
    approved = data["customApiKeyResponses"]["approved"]
    assert approved, "the placeholder must be pre-approved"
    # Claude Code identifies a key by key.trim().slice(-20) — asserted against the key the
    # file actually carries, so changing the placeholder cannot silently un-approve it.
    assert approved == [data["env"]["ANTHROPIC_API_KEY"][-20:]]
    assert data["customApiKeyResponses"]["rejected"] == []


def test_key_id_matches_claude_codes_last_20_rule():
    assert lch._key_id("sk-deepbridge-local-proxy") == "epbridge-local-proxy"
    assert len(lch._key_id("x" * 100)) == 20
    # Shorter than 20 must not raise or pad.
    assert lch._key_id("short") == "short"


def test_settings_file_is_valid_json():
    # Built with json.dump rather than string interpolation, so a value containing a quote
    # cannot produce a file Claude Code fails to parse.
    d = tempfile.mkdtemp()
    data = json.load(open(lch.write_session_settings(d, 7777)))
    assert set(data) == {"env", "customApiKeyResponses"}


def test_settings_file_is_named_per_port():
    # Two proxies on different ports must not share one file, or the second would silently
    # repoint sessions belonging to the first.
    d = tempfile.mkdtemp()
    a = lch.write_session_settings(d, 5051)
    b = lch.write_session_settings(d, 5052)
    assert a != b
    assert json.load(open(a))["env"]["ANTHROPIC_BASE_URL"].endswith("5051")
    assert json.load(open(b))["env"]["ANTHROPIC_BASE_URL"].endswith("5052")


def test_settings_file_is_rewritten_not_appended():
    d = tempfile.mkdtemp()
    lch.write_session_settings(d, 5051)
    path = lch.write_session_settings(d, 5051)
    assert json.load(open(path))          # still valid JSON, not doubled
    assert not os.path.exists(path + ".tmp"), "temp file must be replaced, not left behind"


def test_argv_passes_user_flags_through_untouched():
    argv = lch.claude_argv("/tmp/s.json", ["-p", "fix the test", "--effort", "low"])
    assert argv[:3] == ["claude", "--settings", "/tmp/s.json"]
    assert argv[3:] == ["-p", "fix the test", "--effort", "low"]


def test_argv_drops_a_bare_double_dash():
    # argparse.REMAINDER can hand us a leading "--"; forwarding it would make claude treat
    # the rest as positional.
    assert "--" not in lch.claude_argv("/tmp/s.json", ["--", "-p", "hi"])


def test_argv_with_no_passthrough():
    assert lch.claude_argv("/tmp/s.json") == ["claude", "--settings", "/tmp/s.json"]


def test_launch_reports_missing_claude_instead_of_raising():
    saved = lch.claude_on_path
    try:
        lch.claude_on_path = lambda: None
        assert lch.launch(tempfile.mkdtemp(), 5051) == 127
    finally:
        lch.claude_on_path = saved


# ---------------------------------------------------------------------------
# dispatch: which argv means "launch" vs "run a DeepBridge command"
# ---------------------------------------------------------------------------

def test_bare_invocation_launches():
    assert cli._is_launch_invocation([]) is True


def test_unknown_leading_flag_is_forwarded_to_claude():
    # `deepbridge -p "hi"` must reach Claude Code, not fail as an argparse error.
    assert cli._is_launch_invocation(["-p", "hi"]) is True
    assert cli._is_launch_invocation(["--effort", "low"]) is True


def test_own_commands_are_not_forwarded():
    for cmd in ("start", "stop", "status", "config", "claude", "doctor", "sessions"):
        assert cli._is_launch_invocation([cmd]) is False, cmd


def test_help_and_version_still_describe_deepbridge():
    # Forwarding these would make `deepbridge --help` print Claude Code's help.
    for flag in ("-h", "--help", "--version", "-V"):
        assert cli._is_launch_invocation([flag]) is False, flag


def test_claude_command_refuses_to_nest():
    """Launching from inside Claude Code would repoint the running session's provider."""
    saved = (os.environ.get("CLAUDECODE"), os.environ.get("DEEPBRIDGE_ALLOW_SELF_WIRE"))
    try:
        os.environ["CLAUDECODE"] = "1"
        os.environ.pop("DEEPBRIDGE_ALLOW_SELF_WIRE", None)
        args = cli.build_parser().parse_args(["claude"])
        assert cli.cmd_claude(args) == 1
    finally:
        for name, val in zip(("CLAUDECODE", "DEEPBRIDGE_ALLOW_SELF_WIRE"), saved):
            if val is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = val
