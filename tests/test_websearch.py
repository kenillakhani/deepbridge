"""
Web-search tests: Claude Code's WebSearch/WebFetch -> DeepSeek's search toggle.

The decision has three inputs (tool offered, latest-turn intent, attachments) plus an env
override, and the failure that matters most is not "search didn't run" but "search ran on
every turn" — that would add latency to every `ls` and silently turn a coding proxy into a
search proxy. So the negative cases here carry as much weight as the positive ones.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from src.deepbridge.core import turn as turn_core
from src.proxy import websearch
from src.proxy.tool_protocol import build_tool_system_prompt
from tests.helpers import FakeClient, make_service

WEB_TOOLS = [
    {"type": "function", "function": {
        "name": "WebSearch", "description": "Search the web.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "WebFetch", "description": "Fetch a URL.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}},
]

READ_TOOL = [
    {"type": "function", "function": {
        "name": "Read", "description": "Read a file.",
        "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}},
                       "required": ["file_path"]}}},
]

_ENV = ("DEEPBRIDGE_WEB_SEARCH",)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _user(text):
    return [{"role": "user", "content": text}]


# --- tool detection --------------------------------------------------------

def test_detects_claude_code_web_tools():
    assert websearch.offers_web_tool(WEB_TOOLS) is True


def test_detects_api_native_spellings():
    tools = [{"type": "function", "function": {"name": "web_search"}}]
    assert websearch.offers_web_tool(tools) is True


def test_no_web_tool_when_only_coding_tools():
    assert websearch.offers_web_tool(READ_TOOL) is False
    assert websearch.offers_web_tool(None) is False
    assert websearch.offers_web_tool([]) is False


def test_tool_detection_survives_junk_entries():
    assert websearch.offers_web_tool(["nonsense", None, {}, {"function": None}]) is False


# --- intent detection -----------------------------------------------------

@pytest.mark.parametrize("text", [
    "search the web for rust async runtimes",
    "google for the latest pydantic release",
    "what's the current price of bitcoin",
    "look it up online",
    "check https://example.com/changelog",
    "read www.python.org",
    "what are the latest news on the EU AI act",
    "who won the world cup",
    "release notes for postgres 17",
])
def test_web_intent_is_recognized(text):
    assert websearch.wants_web(text) is True


@pytest.mark.parametrize("text", [
    "search the codebase for parse_tool_calls",
    "grep for TODO in src/",
    "fix the failing test in tests/test_turn.py",
    "refactor this function",
    "what does this regex do",
    "",
])
def test_coding_work_is_not_web_intent(text):
    # The important negative: a codebase search must not trigger a web search.
    assert websearch.wants_web(text) is False


# --- latest-turn extraction ----------------------------------------------

def test_uses_only_the_latest_user_turn():
    # Once "search the web" appears in history, every later turn would search forever if we
    # scanned the whole conversation.
    messages = [
        {"role": "user", "content": "search the web for rust runtimes"},
        {"role": "assistant", "content": "here you go"},
        {"role": "user", "content": "now rename that variable"},
    ]
    assert websearch.latest_user_text(messages) == "now rename that variable"
    assert websearch.plan(messages, WEB_TOOLS)["search"] is False


def test_tool_results_do_not_count_as_user_intent():
    # A fetched page pasted back as a tool result must not re-trigger search.
    messages = [
        {"role": "user", "content": "rename the variable"},
        {"role": "tool", "tool_call_id": "1", "content": "see https://example.com for docs"},
    ]
    assert websearch.plan(messages, WEB_TOOLS)["search"] is False


def test_extracts_text_from_block_content():
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "search the web for asyncio docs"}]}]
    assert websearch.plan(messages, WEB_TOOLS)["search"] is True


# --- the decision ---------------------------------------------------------

def test_search_on_when_tool_offered_and_intent_present():
    plan = websearch.plan(_user("search the web for rust runtimes"), WEB_TOOLS)
    assert plan["search"] is True


def test_intent_without_web_tool_does_not_search():
    # The client can't be expected to handle results it never offered to fetch.
    plan = websearch.plan(_user("search the web for rust runtimes"), READ_TOOL)
    assert plan["search"] is False
    assert "no web tool" in plan["reason"]


def test_web_tool_without_intent_does_not_search():
    # THE regression that matters: Claude Code sends WebSearch on nearly every request, so
    # presence alone must never be enough or search latches on for the whole session.
    plan = websearch.plan(_user("fix the failing test"), WEB_TOOLS)
    assert plan["search"] is False
    assert "no web intent" in plan["reason"]


def test_attachments_veto_search():
    plan = websearch.plan(_user("what is at https://example.com"), WEB_TOOLS,
                          has_attachments=True)
    assert plan["search"] is False
    assert "attachments" in plan["reason"]


def test_attachments_beat_the_forced_override(monkeypatch):
    # DeepSeek drops file refs when search is on, so losing the user's image is the worse
    # failure — the veto has to outrank an explicit force.
    monkeypatch.setenv("DEEPBRIDGE_WEB_SEARCH", "1")
    plan = websearch.plan(_user("hi"), WEB_TOOLS, has_attachments=True)
    assert plan["search"] is False


def test_env_can_force_search_on(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_WEB_SEARCH", "1")
    plan = websearch.plan(_user("fix the test"), READ_TOOL)
    assert plan["search"] is True
    assert "forced" in plan["reason"]


def test_env_can_force_search_off(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_WEB_SEARCH", "0")
    plan = websearch.plan(_user("search the web for rust"), WEB_TOOLS)
    assert plan["search"] is False
    assert "disabled" in plan["reason"]


def test_invalid_env_flag_is_ignored(monkeypatch):
    monkeypatch.setenv("DEEPBRIDGE_WEB_SEARCH", "maybe")
    assert websearch.plan(_user("fix the test"), WEB_TOOLS)["search"] is False
    assert websearch.plan(_user("search the web"), WEB_TOOLS)["search"] is True


# --- citations ------------------------------------------------------------

def test_citations_render_as_markdown_links():
    out = websearch.format_citations([
        {"title": "Rust async book", "url": "https://rust-lang.github.io/async-book/"},
    ])
    assert "**Sources**" in out
    assert "- [Rust async book](https://rust-lang.github.io/async-book/)" in out


def test_citations_tolerate_alternate_key_names():
    # DeepSeek's result schema isn't documented; the formatter probes several spellings.
    out = websearch.format_citations([{"name": "Docs", "link": "https://example.com"}])
    assert "[Docs](https://example.com)" in out


def test_citations_skip_entries_without_a_url():
    out = websearch.format_citations([{"title": "No link here"}])
    assert out == ""


def test_citations_deduplicate_urls():
    out = websearch.format_citations([
        {"title": "A", "url": "https://example.com"},
        {"title": "A again", "url": "https://example.com"},
    ])
    assert out.count("https://example.com") == 1


def test_citations_fall_back_to_url_as_title():
    out = websearch.format_citations([{"url": "https://example.com"}])
    assert "[https://example.com](https://example.com)" in out


def test_no_citations_for_empty_or_junk():
    assert websearch.format_citations([]) == ""
    assert websearch.format_citations(None) == ""
    assert websearch.format_citations(["nope", None]) == ""


def test_citations_are_capped():
    many = [{"title": f"t{i}", "url": f"https://e{i}.com"} for i in range(50)]
    assert websearch.format_citations(many, limit=3).count("- [") == 3


# --- prompt ---------------------------------------------------------------

def test_prompt_tells_model_not_to_double_search_when_active():
    prompt = build_tool_system_prompt(WEB_TOOLS, search_active=True)
    assert "already" in prompt.lower()
    assert "Do NOT call WebSearch" in prompt


def test_prompt_is_unchanged_when_search_is_off():
    assert "Web results are already available" not in build_tool_system_prompt(WEB_TOOLS)


# --- wiring: the flag must reach the DeepSeek payload ---------------------

def test_search_flag_reaches_deepseek_on_stream():
    service = make_service(["Rust has tokio and async-std."])
    list(turn_core.run_turn_stream(
        service, _user("search the web for rust async runtimes"), WEB_TOOLS))
    assert service.fake_client.search_flags[0] is True


def test_search_stays_off_for_coding_turns_on_stream():
    service = make_service(["Fixed it."])
    list(turn_core.run_turn_stream(service, _user("fix the failing test"), WEB_TOOLS))
    assert service.fake_client.search_flags == [False]


def test_search_flag_reaches_deepseek_on_buffered_path():
    service = make_service(["Answer."])
    turn_core.run_turn(service, _user("what's the latest news on the EU AI act"), WEB_TOOLS)
    assert service.fake_client.search_flags[0] is True


def test_citations_appended_to_streamed_answer():
    fake = FakeClient(["tokio is the main one"],
                      search_results=[{"title": "Tokio", "url": "https://tokio.rs"}])
    service = make_service(client=fake)
    events = list(turn_core.run_turn_stream(
        service, _user("search the web for rust async runtimes"), WEB_TOOLS))
    final = [v for k, v in events if k == turn_core.END][-1]
    assert "tokio is the main one" in final
    assert "[Tokio](https://tokio.rs)" in final


def test_citations_appended_on_buffered_path():
    fake = FakeClient(["tokio is the main one"],
                      search_results=[{"title": "Tokio", "url": "https://tokio.rs"}])
    service = make_service(client=fake)
    text, calls = turn_core.run_turn(
        service, _user("search the web for rust async runtimes"), WEB_TOOLS)
    assert calls == []
    assert "[Tokio](https://tokio.rs)" in text


def test_no_citations_when_search_did_not_run():
    # Results must never be appended on a turn that didn't search — stale side-channel data
    # would otherwise leak sources into an unrelated coding answer.
    fake = FakeClient(["Fixed it."],
                      search_results=[{"title": "Tokio", "url": "https://tokio.rs"}])
    service = make_service(client=fake)
    text, _ = turn_core.run_turn(service, _user("fix the failing test"), WEB_TOOLS)
    assert "tokio.rs" not in text


def test_no_citations_on_a_tool_call():
    fake = FakeClient(["<Read><file_path>a.py</file_path></Read>"],
                      search_results=[{"title": "Tokio", "url": "https://tokio.rs"}])
    service = make_service(client=fake)
    text, calls = turn_core.run_turn(
        service, _user("check https://example.com then read a.py"), WEB_TOOLS + READ_TOOL)
    assert [c.name for c in calls] == ["Read"]
    assert "tokio.rs" not in text


def test_recovery_reprompt_never_searches():
    # The re-prompt is a formatting correction, not a user question; re-searching for it
    # would add seconds and pull fresh results into a message that restates a decision.
    service = make_service([
        "Let me read that file for you.",
        "<Read><file_path>a.py</file_path></Read>",
    ])
    turn_core.run_turn(
        service, _user("check https://example.com then read a.py"), WEB_TOOLS + READ_TOOL)
    assert service.fake_client.search_flags == [True, False]


def test_attachment_veto_fires_end_to_end():
    # The unit test above covers websearch.plan(); this covers the wiring, because the veto
    # depends on upload_attachments having already run. Getting the order wrong would send
    # search_enabled=True alongside file refs, and DeepSeek would drop the file.
    from unittest.mock import patch

    service = make_service(["I see the image."])
    with patch.object(turn_core, "upload_attachments",
                      return_value=(["file-1"], "default", {})):
        turn_core.run_turn(service, _user("compare this image to https://example.com"),
                           WEB_TOOLS)
    assert service.fake_client.search_flags == [False]


def test_search_and_effort_coexist():
    # Both flags are derived independently; a searching turn must still honour effort.
    service = make_service(["Answer."])
    turn_core.run_turn(service, _user("search the web for rust"), WEB_TOOLS,
                       request={"output_config": {"effort": "low"}})
    assert service.fake_client.search_flags == [True]
    assert service.fake_client.thinking_flags == [False]
