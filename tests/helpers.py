"""
Shared test helpers: build a real ProxyService + Flask app around a fake DeepSeek client.

Before the DI refactor, tests had to reassign module globals (`proxy._tracker = ...`,
`proxy._client = ...`) because the proxy owned its collaborators at import time. Everything
here is constructed explicitly instead, so tests are isolated by default and no test can
leak state into the next one.
"""
import os
import tempfile

from src.api.models import ChatMessage, ChatResponse, Choice
from src.deepbridge.app import create_app
from src.deepbridge.service import ProxyService
from src.proxy.conversation import ConversationTracker
from src.proxy.store import ConversationStore


class FakeClient:
    """
    Scripted stand-in for DeepSeekClient.

    Replies are consumed in order. `chat_stream` emits them in small pieces and honours
    `should_stop` exactly like the real client, so tests exercise the real streaming and
    early-stop logic rather than a simplification of it.
    """

    def __init__(self, replies=None, chunk_size: int = 7, message_id: int = 1,
                 search_results=None):
        self._replies = list(replies or [])
        self._chunk = chunk_size
        self._message_id = message_id
        # Returned on every reply, standing in for DeepSeek's search_results side-channel.
        self._search_results = list(search_results or [])
        self.prompts = []            # every prompt this client was asked to send
        self.sessions_created = 0
        self.thinking_flags = []     # thinking_enabled per call, to assert effort wiring
        self.search_flags = []       # search_enabled per call, to assert web wiring

    def _next_reply(self) -> str:
        return self._replies.pop(0) if self._replies else ""

    def create_session(self) -> str:
        self.sessions_created += 1
        return f"ds-session-{self.sessions_created}"

    def chat(self, prompt, chat_session_id=None, parent_message_id=None, **kw):
        self.prompts.append(prompt)
        self.thinking_flags.append(kw.get("thinking_enabled"))
        self.search_flags.append(kw.get("search_enabled"))
        reply = self._next_reply()
        # DeepSeek returns message_id as an INTEGER; it must round-trip as parent_message_id
        # (a string 422s the real API), so the fake preserves that type.
        return ChatResponse(
            id="M1", message_id=self._message_id,
            choices=[Choice(message=ChatMessage(role="assistant", content=reply))],
            search_results=list(self._search_results))

    def chat_stream(self, prompt, chat_session_id=None, parent_message_id=None,
                    should_stop=None, **kw):
        self.prompts.append(prompt)
        self.thinking_flags.append(kw.get("thinking_enabled"))
        self.search_flags.append(kw.get("search_enabled"))
        reply = self._next_reply()
        sent = ""
        for i in range(0, len(reply), self._chunk):
            piece = reply[i:i + self._chunk]
            sent += piece
            yield ("delta", piece)
            if should_stop is not None and should_stop(sent):
                break
        yield ("done", ChatResponse(
            id="M1", message_id=self._message_id,
            choices=[Choice(message=ChatMessage(role="assistant", content=sent))],
            search_results=list(self._search_results)))


def make_service(replies=None, client=None, tmpdir=None, **tracker_kwargs):
    """A ProxyService over a throwaway SQLite store, wired to a fake client."""
    d = tmpdir or tempfile.mkdtemp()
    db = os.path.join(d, "conversations.db")
    tracker = ConversationTracker(store=ConversationStore(db), **tracker_kwargs)
    fake = client if client is not None else FakeClient(replies)
    service = ProxyService(tracker=tracker, client_factory=lambda: fake)
    service.fake_client = fake      # convenience handle for assertions
    service.db_path = db
    return service


def make_app(replies=None, client=None, **kw):
    """(app_test_client, service) ready to drive over HTTP."""
    service = make_service(replies=replies, client=client, **kw)
    app = create_app(service)
    return app.test_client(), service


# ---------------------------------------------------------------------------
# SSE reassembly — deltas split at arbitrary boundaries now that streaming is real
# ---------------------------------------------------------------------------

def sse_events(body: str):
    """Parse an SSE body into a list of decoded `data:` objects."""
    import json

    out = []
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            out.append(json.loads(payload))
        except json.JSONDecodeError:
            pass
    return out


def sse_text(body: str) -> str:
    """
    Concatenate the visible assistant text from an Anthropic SSE body.

    Real streaming means DeepSeek's chunking decides delta boundaries, so a test must
    reassemble rather than search for a contiguous substring.
    """
    return "".join(
        (o.get("delta") or {}).get("text", "")
        for o in sse_events(body)
        if o.get("type") == "content_block_delta"
        and (o.get("delta") or {}).get("type") == "text_delta"
    )


def sse_tool_uses(body: str):
    """Reassemble every tool_use block as [{name, input}] from input_json_delta fragments."""
    import json

    tools, current, buf = [], None, []
    for o in sse_events(body):
        t = o.get("type")
        if t == "content_block_start":
            cb = o.get("content_block") or {}
            if cb.get("type") == "tool_use":
                current, buf = {"name": cb.get("name"), "id": cb.get("id")}, []
        elif t == "content_block_delta":
            d = o.get("delta") or {}
            if d.get("type") == "input_json_delta" and current is not None:
                buf.append(d.get("partial_json", ""))
        elif t == "content_block_stop" and current is not None:
            try:
                current["input"] = json.loads("".join(buf)) if buf else {}
            except json.JSONDecodeError:
                current["input"] = "".join(buf)
            tools.append(current)
            current = None
    return tools


def anthropic_request(messages, session_id="S-TEST", tools=None, stream=True, **kw):
    """An Anthropic /v1/messages body shaped the way Claude Code sends one."""
    import json

    body = {
        "model": "claude-opus-4-8",
        "max_tokens": 1024,
        "stream": stream,
        "messages": messages,
        # Claude Code puts its stable session id here; it is what makes resume work.
        "metadata": {"user_id": json.dumps({"session_id": session_id})},
    }
    if tools is not None:
        body["tools"] = tools
    body.update(kw)
    return body


READ_TOOL = {
    "name": "Read",
    "description": "Reads a file from the local filesystem.",
    "input_schema": {
        "type": "object",
        "properties": {"file_path": {"type": "string", "description": "Absolute path"}},
        "required": ["file_path"],
    },
}

BASH_TOOL = {
    "name": "Bash",
    "description": "Executes a bash command and returns its output.",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string", "description": "The command"}},
        "required": ["command"],
    },
}
