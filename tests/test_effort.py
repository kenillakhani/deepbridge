"""
Reasoning-effort tests: Claude Code's output_config.effort -> DeepSeek's DeepThink.

Two layers are covered, because a correct mapping that never reaches the payload would still
be a broken feature:
  1. src/proxy/effort.py in isolation — parsing, threshold comparison, env overrides.
  2. The wiring end to end — that the resolved flag actually lands on the DeepSeek call, on
     the streaming path, the buffered path, and the mid-turn recovery re-prompt.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from src.deepbridge.core import turn as turn_core
from src.proxy import effort
from tests.helpers import FakeClient, make_service

TOOLS = [
    {"type": "function", "function": {
        "name": "Read", "description": "Read a file.",
        "parameters": {"type": "object",
                       "properties": {"file_path": {"type": "string"}},
                       "required": ["file_path"]}}},
]

# Env vars effort.py reads. Cleared around every test so a stray export in the developer's
# shell can't silently flip an assertion.
_ENV = ("DEEPBRIDGE_EFFORT", "DEEPBRIDGE_EFFORT_DEFAULT", "DEEPBRIDGE_THINKING_THRESHOLD")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _body(level=None):
    """An Anthropic request body carrying `level` the way Claude Code sends it."""
    body = {"model": "claude-opus-4-8", "messages": []}
    if level is not None:
        body["output_config"] = {"effort": level}
    return body


# --- parsing ---------------------------------------------------------------

def test_reads_effort_from_output_config():
    assert effort.level_from_request(_body("xhigh")) == "xhigh"


def test_reads_bare_toplevel_effort():
    assert effort.level_from_request({"effort": "low"}) == "low"


def test_output_config_wins_over_toplevel():
    body = {"output_config": {"effort": "max"}, "effort": "low"}
    assert effort.level_from_request(body) == "max"


def test_absent_effort_is_none():
    assert effort.level_from_request(_body()) is None
    assert effort.level_from_request({}) is None


def test_med_alias_normalizes():
    # Claude Code accepts `med` as shorthand; it must not fall through to the default.
    assert effort.level_from_request(_body("med")) == "medium"


def test_level_is_case_and_space_insensitive():
    assert effort.level_from_request(_body("  XHigh ")) == "xhigh"


def test_unknown_level_is_rejected_not_guessed():
    assert effort.level_from_request(_body("turbo")) is None
    assert effort.level_from_request(_body("")) is None


def test_non_string_level_is_rejected():
    # A client sending a number must not crash the lookup.
    assert effort.level_from_request(_body(3)) is None
    assert effort.level_from_request({"output_config": {"effort": None}}) is None


def test_malformed_output_config_is_ignored():
    assert effort.level_from_request({"output_config": "high"}) is None
    assert effort.level_from_request({"output_config": []}) is None


# --- threshold -------------------------------------------------------------

def test_default_threshold_splits_at_high():
    # Claude Code's coding default (xhigh) reasons; routine low/medium stays fast.
    assert effort.thinking_for_level("low") is False
    assert effort.thinking_for_level("medium") is False
    assert effort.thinking_for_level("high") is True
    assert effort.thinking_for_level("xhigh") is True
    assert effort.thinking_for_level("max") is True


def test_threshold_is_configurable(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_THINKING_THRESHOLD", "low")
    assert effort.thinking_for_level("low") is True

    monkeypatch.setenv("DEEPBRIDGE_THINKING_THRESHOLD", "max")
    assert effort.thinking_for_level("xhigh") is False
    assert effort.thinking_for_level("max") is True


def test_invalid_threshold_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_THINKING_THRESHOLD", "nonsense")
    assert effort.threshold() == effort.DEFAULT_THRESHOLD
    assert effort.thinking_for_level("medium") is False


# --- resolution ------------------------------------------------------------

def test_missing_level_uses_default():
    plan = effort.plan(_body())
    assert plan["level"] == effort.DEFAULT_LEVEL
    assert plan["from_client"] is False


def test_client_level_is_reported_as_from_client():
    plan = effort.plan(_body("low"))
    assert (plan["level"], plan["from_client"], plan["thinking"]) == ("low", True, False)


def test_env_default_only_applies_when_client_is_silent(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_EFFORT_DEFAULT", "max")
    assert effort.plan(_body())["level"] == "max"
    # A client that did state a level keeps it.
    assert effort.plan(_body("low"))["level"] == "low"


def test_forced_env_overrides_the_client(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_EFFORT", "low")
    plan = effort.plan(_body("max"))
    assert plan["level"] == "low"
    assert plan["thinking"] is False


def test_invalid_forced_env_is_ignored(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_EFFORT", "ludicrous")
    assert effort.plan(_body("low"))["level"] == "low"


# --- wiring: the flag must reach the DeepSeek payload ----------------------

def test_high_effort_enables_thinking_on_stream():
    service = make_service(["done"])
    list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "hi"}], None, request=_body("xhigh")))
    assert service.fake_client.thinking_flags == [True]


def test_low_effort_disables_thinking_on_stream():
    service = make_service(["done"])
    list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "hi"}], None, request=_body("low")))
    assert service.fake_client.thinking_flags == [False]


def test_buffered_path_is_wired_too():
    service = make_service(["done"])
    turn_core.run_turn(service, [{"role": "user", "content": "hi"}], None,
                       request=_body("max"))
    assert service.fake_client.thinking_flags == [True]


def test_absent_request_falls_back_to_default_not_crash():
    # Callers with no wire body (tests, internal calls) must still work.
    service = make_service(["done"])
    turn_core.run_turn(service, [{"role": "user", "content": "hi"}], None)
    assert service.fake_client.thinking_flags == [effort.thinking_for_level(effort.DEFAULT_LEVEL)]


def test_recovery_reprompt_keeps_the_turns_effort():
    # The re-prompt used to hardcode thinking off; it must match the turn it recovers,
    # otherwise a high-effort turn silently drops to no reasoning mid-flight.
    service = make_service([
        "Let me read that file for you.",              # narrates intent, no tool call
        "<Read><file_path>a.py</file_path></Read>",    # the recovery re-prompt lands it
    ])
    _, calls = turn_core.run_turn(
        service, [{"role": "user", "content": "read a.py"}], TOOLS, request=_body("max"))
    assert [c.name for c in calls] == ["Read"]
    assert service.fake_client.thinking_flags == [True, True]


def test_streaming_recovery_reprompt_keeps_effort():
    service = make_service([
        "Let me read that file for you.",
        "<Read><file_path>a.py</file_path></Read>",
    ])
    list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "read a.py"}], TOOLS, request=_body("high")))
    assert service.fake_client.thinking_flags == [True, True]


def test_empty_reply_retry_keeps_effort():
    # The empty-reply retry reuses ctx.chat_kwargs(); assert it too, so the retry can't
    # regress to a different reasoning setting than the original attempt.
    service = make_service(["", "recovered"])
    events = list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "hi"}], None, request=_body("xhigh")))
    assert any(kind == turn_core.END for kind, _ in events)
    assert service.fake_client.thinking_flags == [True, True]
