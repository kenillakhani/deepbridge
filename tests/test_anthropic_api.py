"""Tests for the Anthropic Messages API translation (Claude Code path), mock DeepSeek."""
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.proxy_server as proxy
from src.proxy import anthropic_api
from src.api.models import ChatResponse, Choice, ChatMessage


class MockClient:
    def __init__(self, replies):
        self._replies = list(replies)
        self.prompts = []
    def create_session(self):
        return "S1"
    def chat(self, prompt, chat_session_id=None, parent_message_id=None, **kw):
        self.prompts.append(prompt)
        reply = self._replies.pop(0) if self._replies else ""
        return ChatResponse(id="M1", choices=[Choice(message=ChatMessage(role="assistant", content=reply))])

    def chat_stream(self, prompt, chat_session_id=None, parent_message_id=None,
                    should_stop=None, **kw):
        """Emit the scripted reply in small deltas, honouring should_stop like the real client."""
        self.prompts.append(prompt)
        reply = self._replies.pop(0) if self._replies else ""
        sent = ""
        for i in range(0, len(reply), 7):
            piece = reply[i:i + 7]
            sent += piece
            yield ("delta", piece)
            if should_stop is not None and should_stop(sent):
                break
        yield ("done", ChatResponse(
            id="M1", message_id=1,
            choices=[Choice(message=ChatMessage(role="assistant", content=sent))]))


def _install(replies):
    from src.proxy.conversation import ConversationTracker
    proxy._tracker = ConversationTracker()
    mock = MockClient(replies)
    proxy.get_client = lambda: mock
    proxy._client = mock
    return mock


# ---- request translation ----

def test_anthropic_request_to_internal_basic():
    data = {
        "system": "You are helpful.",
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"name": "read", "description": "Read", "input_schema": {"type": "object", "properties": {"filePath": {"type": "string"}}}}],
    }
    messages, tools = anthropic_api.anthropic_to_internal(data)
    assert messages[0] == {"role": "system", "content": "You are helpful."}
    assert messages[1] == {"role": "user", "content": "hi"}
    assert tools[0]["function"]["name"] == "read"
    assert tools[0]["function"]["parameters"]["properties"]["filePath"]["type"] == "string"


def test_anthropic_tool_result_becomes_tool_message():
    data = {"messages": [
        {"role": "user", "content": "read x"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"filePath": "x"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "file body"}]},
    ]}
    messages, _ = anthropic_api.anthropic_to_internal(data)
    assert messages[0]["role"] == "user"
    assert messages[1]["role"] == "assistant"
    assert messages[1]["tool_calls"][0]["function"]["name"] == "read"
    assert messages[2] == {"role": "tool", "tool_call_id": "toolu_1", "content": "file body"}


# ---- conversation id from metadata ----

def test_conversation_id_extracts_session_component():
    data = {"metadata": {"user_id": "user_abc123_account_uuid-999_session_SESS-42"}}
    assert anthropic_api.conversation_id_from_metadata(data) == "SESS-42"


def test_conversation_id_absent_returns_empty():
    assert anthropic_api.conversation_id_from_metadata({}) == ""
    assert anthropic_api.conversation_id_from_metadata({"metadata": {}}) == ""


def test_conversation_id_no_session_marker_falls_back_to_uid():
    data = {"metadata": {"user_id": "user_only"}}
    assert anthropic_api.conversation_id_from_metadata(data) == "user_only"


# ---- response: non-streaming ----

def test_build_anthropic_text_message():
    body = anthropic_api.build_anthropic_message("deepseek-chat", "hello there", [])
    assert body["type"] == "message"
    assert body["stop_reason"] == "end_turn"
    assert body["content"][0] == {"type": "text", "text": "hello there"}


def test_build_anthropic_tool_use_message():
    from src.proxy.tool_protocol import ToolCall
    body = anthropic_api.build_anthropic_message(
        "deepseek-chat", "", [ToolCall(name="read", arguments={"filePath": "a.py"})])
    assert body["stop_reason"] == "tool_use"
    blk = body["content"][0]
    assert blk["type"] == "tool_use"
    assert blk["name"] == "read"
    assert blk["input"] == {"filePath": "a.py"}
    assert blk["id"].startswith("toolu_")


# ---- response: streaming SSE shape ----

def test_stream_text_event_sequence():
    events = "".join(anthropic_api.stream_anthropic_text("m", "hi"))
    for ev in ["message_start", "content_block_start", "content_block_delta",
               "content_block_stop", "message_delta", "message_stop"]:
        assert f"event: {ev}" in events, ev
    assert '"text_delta"' in events
    assert '"stop_reason": "end_turn"' in events


def test_stream_tool_use_event_sequence():
    from src.proxy.tool_protocol import ToolCall
    events = "".join(anthropic_api.stream_anthropic_tool_calls(
        "m", [ToolCall(name="bash", arguments={"command": "ls"})]))
    assert '"type": "tool_use"' in events
    assert '"input_json_delta"' in events
    assert '"stop_reason": "tool_use"' in events
    # the streamed partial_json must reconstruct to the real arguments
    import re
    parts = re.findall(r'"partial_json": "((?:[^"\\]|\\.)*)"', events)
    joined = "".join(json.loads(f'"{p}"') for p in parts)
    assert json.loads(joined) == {"command": "ls"}


# ---- full HTTP round trip through the proxy ----

def test_messages_endpoint_tool_call_nonstream():
    _install(["<read><filePath>a.py</filePath></read>"])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": False,
        "system": "sys", "messages": [{"role": "user", "content": "read a.py"}],
        "tools": [{"name": "read", "description": "Read a file",
                   "input_schema": {"type": "object", "properties": {"filePath": {"type": "string"}},
                                    "required": ["filePath"]}}],
    })
    body = r.get_json()
    assert body["stop_reason"] == "tool_use"
    assert body["content"][0]["name"] == "read"
    assert body["content"][0]["input"] == {"filePath": "a.py"}


def sse_text(data: str) -> str:
    """Reassemble the visible assistant text from an Anthropic SSE body.

    Deltas split at arbitrary boundaries now that streaming is real (DeepSeek's chunking
    decides them), so a test must concatenate text_delta values rather than search for a
    contiguous substring.
    """
    out = []
    for line in data.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "content_block_delta":
            d = obj.get("delta") or {}
            if d.get("type") == "text_delta":
                out.append(d.get("text", ""))
    return "".join(out)


def sse_tool_input(data: str) -> dict:
    """Reassemble a tool_use block's input JSON from input_json_delta fragments."""
    name, buf = None, []
    for line in data.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            obj = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "content_block_start":
            cb = obj.get("content_block") or {}
            if cb.get("type") == "tool_use":
                name = cb.get("name")
        elif obj.get("type") == "content_block_delta":
            d = obj.get("delta") or {}
            if d.get("type") == "input_json_delta":
                buf.append(d.get("partial_json", ""))
    return {"name": name, "input": json.loads("".join(buf)) if buf else None}


def test_messages_endpoint_text_stream():
    _install(["All done."])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "say done"}],
    })
    data = r.get_data(as_text=True)
    assert "event: message_start" in data
    assert sse_text(data) == "All done."   # reassembled across real deltas
    assert "event: message_stop" in data


def test_messages_endpoint_streams_incrementally():
    """Text must arrive as MULTIPLE deltas, not one buffered blob."""
    _install(["The status is green and everything passed."])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "status?"}],
    })
    data = r.get_data(as_text=True)
    n_deltas = data.count('"text_delta"')
    assert n_deltas > 1, f"expected incremental deltas, got {n_deltas}"
    assert sse_text(data) == "The status is green and everything passed."


def test_stream_tool_call_emits_tool_use_and_hides_xml():
    """A streamed tool call must surface as tool_use — never as visible XML text."""
    _install(["<Read><file_path>/tmp/a.py</file_path></Read>"])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "read it"}],
        "tools": [{"name": "Read", "description": "Read a file.",
                   "input_schema": {"type": "object",
                                    "properties": {"file_path": {"type": "string"}},
                                    "required": ["file_path"]}}],
    })
    data = r.get_data(as_text=True)
    assert '"stop_reason": "tool_use"' in data
    got = sse_tool_input(data)
    assert got["name"] == "Read"
    assert got["input"] == {"file_path": "/tmp/a.py"}
    # The raw XML must never reach the user as text.
    assert "<Read>" not in sse_text(data)
    assert sse_text(data).strip() == ""


def test_stream_prose_then_tool_call_shows_prose_only():
    """Narration before a call is shown; the call itself becomes a tool_use block."""
    _install(["Let me check that file.\n<Read><file_path>/tmp/b.py</file_path></Read>"])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "check"}],
        "tools": [{"name": "Read", "description": "Read a file.",
                   "input_schema": {"type": "object",
                                    "properties": {"file_path": {"type": "string"}},
                                    "required": ["file_path"]}}],
    })
    data = r.get_data(as_text=True)
    visible = sse_text(data)
    assert "Let me check that file." in visible
    assert "<Read>" not in visible and "file_path" not in visible
    assert sse_tool_input(data)["input"] == {"file_path": "/tmp/b.py"}


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t(); print(f"  PASS  {t.__name__}"); passed += 1
        except Exception:
            print(f"  FAIL  {t.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
    sys.exit(0 if passed == len(tests) else 1)


def test_stream_hides_thinking_block_from_visible_text():
    """Regression (found against the LIVE endpoint): a CLOSED <thinking> block leaked
    verbatim to the user as the assistant's answer."""
    _install(["<thinking>Internal plan the user must not see.</thinking>\n\nThe answer is 42."])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "what is it?"}],
    })
    visible = sse_text(r.get_data(as_text=True))
    assert "Internal plan" not in visible and "<thinking>" not in visible
    assert visible.strip() == "The answer is 42."


def test_stream_narration_then_tool_call_keeps_both():
    """The reported flow: an explanation streams as text AND the call becomes tool_use."""
    _install(["`git status` shows repo state.\n<Bash><command>git status</command></Bash>"])
    c = proxy.app.test_client()
    r = c.post("/v1/messages", json={
        "model": "deepseek-chat", "max_tokens": 1024, "stream": True,
        "messages": [{"role": "user", "content": "explain then check"}],
        "tools": [{"name": "Bash", "description": "Run a command.",
                   "input_schema": {"type": "object",
                                    "properties": {"command": {"type": "string"}},
                                    "required": ["command"]}}],
    })
    data = r.get_data(as_text=True)
    visible = sse_text(data)
    assert "git status` shows repo state." in visible
    assert "<Bash>" not in visible and "<command>" not in visible
    assert sse_tool_input(data)["input"] == {"command": "git status"}
    assert '"stop_reason": "tool_use"' in data
    # The text block must come before the tool block, and use its own index.
    assert data.index('"type": "text"') < data.index('"type": "tool_use"')
