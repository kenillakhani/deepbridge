"""
Integration tests for the translation flow with a fake DeepSeek client.

Proves request -> plan -> render -> DeepSeek(text) -> parse -> client output end to end,
including the multi-turn agentic loop, without any browser or network. Everything is built
through tests.helpers (a real ProxyService over a temp store), so no test mutates global
state or depends on another's leftovers.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.deepbridge.core import turn as turn_core
from src.deepbridge.core.recovery import looks_like_tool_intent
from tests.helpers import FakeClient, make_service

TOOLS = [
    {"type": "function", "function": {
        "name": "Read", "description": "Read a file.",
        "parameters": {"type": "object",
                       "properties": {"file_path": {"type": "string"}},
                       "required": ["file_path"]}}},
]


def _run(service, messages, tools=None, **kw):
    return turn_core.run_turn(service, messages, tools, **kw)


def test_plain_text_turn():
    service = make_service(["Hello! How can I help?"])
    text, calls = _run(service, [{"role": "user", "content": "hi"}])
    assert calls == []
    assert text == "Hello! How can I help?"
    assert service.fake_client.sessions_created == 1


def test_tool_call_emitted_as_tool_call():
    service = make_service(
        ["<thinking>need to read</thinking><Read><file_path>a.py</file_path></Read>"])
    text, calls = _run(service, [{"role": "user", "content": "read a.py"}], TOOLS)
    assert text == ""
    assert len(calls) == 1
    assert calls[0].name == "Read"
    assert calls[0].arguments == {"file_path": "a.py"}
    # A new session must carry the tool-teaching system prompt.
    assert "## Read" in service.fake_client.prompts[0]


def test_agentic_loop_continuation_sends_only_result():
    """
    Request N+1 is request N's history plus a couple of appended turns. Only the appended
    turns may be replayed — DeepSeek already holds the rest server-side, so re-sending it
    would duplicate context and throw away the cache that makes this viable.
    """
    service = make_service([
        "<Read><file_path>a.py</file_path></Read>",   # turn 1: tool call
        "The file prints hello.",                      # turn 2: final answer
    ])
    msgs = [{"role": "user", "content": "what does a.py do?"}]
    _, calls = _run(service, msgs, TOOLS, conversation_id="LOOP")
    assert calls

    msgs += [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "Read", "arguments": '{"file_path": "a.py"}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "print('hello')"},
    ]
    text, calls2 = _run(service, msgs, TOOLS, conversation_id="LOOP")
    assert calls2 == []
    assert text == "The file prints hello."

    second = service.fake_client.prompts[1]
    assert "what does a.py do?" not in second      # not replayed
    assert "## Read" not in second                  # protocol already in session context
    assert "print('hello')" in second               # the new tool result IS sent
    assert second.startswith("[Read"), f"result should be labelled: {second[:40]!r}"
    assert service.fake_client.sessions_created == 1, "must reuse the DeepSeek session"


def test_fresh_session_replays_the_call_before_its_result():
    """
    On a FRESH DeepSeek session the model has no memory of making the call, so the replayed
    transcript must show the call before its result or the model re-issues it.
    """
    service = make_service(["The file contains: my-host.local"])
    msgs = [
        {"role": "user", "content": "read /etc/hostname"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "Read", "arguments": '{"file_path": "/etc/hostname"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "my-host.local"},
    ]
    text, calls = _run(service, msgs, TOOLS, conversation_id="FRESH")
    prompt = service.fake_client.prompts[0]
    assert "<Read><file_path>/etc/hostname</file_path></Read>" in prompt
    assert prompt.index("<Read>") < prompt.index("[Read for")
    assert calls == []
    assert text == "The file contains: my-host.local"


def test_new_conversation_starts_new_session():
    service = make_service(["one", "two"])
    _run(service, [{"role": "user", "content": "first chat"}], conversation_id="A")
    _run(service, [{"role": "user", "content": "second chat"}], conversation_id="B")
    assert service.fake_client.sessions_created == 2


def test_intent_narration_detector():
    assert looks_like_tool_intent("I'll count the files. Let me check the repo.")
    assert looks_like_tool_intent("Let me check the current state of the repo.")
    assert looks_like_tool_intent("Sure, I'll read that file now.")
    assert looks_like_tool_intent("Here are the steps:")
    # Real answers are NOT flagged.
    assert not looks_like_tool_intent("The repo has 42 files across 6 directories.")
    assert not looks_like_tool_intent("This file is a test suite for the SSE parser.")


def test_reprompt_recovers_tool_call_after_narration():
    """Narration with no call wastes the turn, so the proxy re-prompts once."""
    service = make_service([
        "Sure, let me read that file for you.",              # narration, no call
        "<Read><file_path>a.py</file_path></Read>",           # after the re-prompt
    ])
    text, calls = _run(service, [{"role": "user", "content": "read a.py"}], TOOLS)
    assert len(calls) == 1 and calls[0].arguments == {"file_path": "a.py"}
    assert len(service.fake_client.prompts) == 2
    assert "did not emit a tool call" in service.fake_client.prompts[1]


def test_no_reprompt_for_genuine_text_answer():
    service = make_service(["The repository contains 42 Python files."])
    text, calls = _run(service, [{"role": "user", "content": "how many files?"}], TOOLS)
    assert calls == []
    assert text == "The repository contains 42 Python files."
    assert len(service.fake_client.prompts) == 1, "must not re-prompt a real answer"


# ---------------------------------------------------------------------------
# Streaming turn behaviour
# ---------------------------------------------------------------------------

def test_empty_stream_reply_is_retried_once():
    """
    Live-observed: DeepSeek can close a stream having produced nothing (transient throttling).
    Returning silence stalls the agent, so the turn retries once.
    """
    from src.api.models import ChatMessage, ChatResponse, Choice

    class EmptyThenReal(FakeClient):
        def __init__(self):
            super().__init__([])
            self.calls = 0

        def chat_stream(self, prompt, should_stop=None, **kw):
            self.calls += 1
            reply = "" if self.calls == 1 else "Recovered answer."
            self.prompts.append(prompt)
            if reply:
                yield ("delta", reply)
            yield ("done", ChatResponse(
                id="M1", message_id=self.calls,
                choices=[Choice(message=ChatMessage(role="assistant", content=reply))]))

    client = EmptyThenReal()
    service = make_service(client=client)
    events = list(turn_core.run_turn_stream(service, [{"role": "user", "content": "hi"}], None))
    texts = "".join(v for k, v in events if k == turn_core.TEXT)
    assert client.calls == 2, "expected exactly one retry"
    assert texts == "Recovered answer."


def test_client_disconnect_midstream_still_commits_session():
    """
    Pressing Esc in Claude Code closes the streaming generator (GeneratorExit). The DeepSeek
    session binding must still be recorded, or the next turn cannot chain onto the cached
    server-side context and silently starts over.
    """
    service = make_service(["part0 part1 part2 part3 part4 part5"])
    gen = turn_core.run_turn_stream(service, [{"role": "user", "content": "hi"}], None,
                                    conversation_id="S-DISCONNECT")
    next(gen)                 # consume one delta, then walk away
    gen.close()

    rec = service.tracker.get("cid:S-DISCONNECT")
    assert rec is not None, "no mapping recorded after mid-stream disconnect"
    assert rec.ds_session_id == "ds-session-1"


def test_full_stream_records_final_parent_message_id():
    """A completed turn must persist DeepSeek's message id for chaining the next turn."""
    client = FakeClient(["answer"], message_id=1234)
    service = make_service(client=client)
    list(turn_core.run_turn_stream(service, [{"role": "user", "content": "hi"}], None,
                                   conversation_id="S-COMPLETE"))
    rec = service.tracker.get("cid:S-COMPLETE")
    assert rec.parent_message_id == 1234
    assert isinstance(rec.parent_message_id, int)   # u32 contract: never stringified


def test_stream_emits_calls_event_for_a_tool_call():
    service = make_service(["<Read><file_path>x.py</file_path></Read>"])
    events = list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "read x"}], TOOLS))
    kinds = [k for k, _ in events]
    assert turn_core.CALLS in kinds
    calls = next(v for k, v in events if k == turn_core.CALLS)
    assert calls[0].arguments == {"file_path": "x.py"}
    # The XML must never be emitted as visible text.
    assert "".join(v for k, v in events if k == turn_core.TEXT).strip() == ""


def test_stream_hides_thinking_but_keeps_the_answer():
    service = make_service(["<thinking>secret</thinking>\n\nThe answer is 42."])
    events = list(turn_core.run_turn_stream(service, [{"role": "user", "content": "?"}], None))
    text = "".join(v for k, v in events if k == turn_core.TEXT)
    assert "secret" not in text
    assert text.strip() == "The answer is 42."


def test_aux_request_short_circuits_without_touching_deepseek():
    """Housekeeping requests must never reach DeepSeek (no chat, no PoW, no latency)."""
    service = make_service(["should not be used"])
    text, calls = _run(
        service,
        [{"role": "system", "content": "Generate a concise, sentence-case title"},
         {"role": "user", "content": 'Return JSON with a "title" field for: fix the parser'}],
    )
    assert calls == []
    assert '"title"' in text
    assert service.fake_client.prompts == [], "aux request reached DeepSeek"
    assert service.metrics["aux_short_circuited"] == 1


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
