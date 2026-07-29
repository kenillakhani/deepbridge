"""
Tests for the real incremental streaming path (client + session), with a fake DeepSeek
SSE server — no browser, no PoW, no network beyond loopback.

What matters here is that text is produced INCREMENTALLY (the old code buffered the whole
body via `resp.text` before anything reached the client) and that the PoW-rejection retry
still works when the body is streamed rather than read whole.
"""
import sys
import os
import json
import time
import threading
import http.server
import socketserver

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.client import DeepSeekClient
from src.api.sse_parser import StreamAccumulator
from src.network.transport import _json_error_code


# ---------------------------------------------------------------------------
# Fake DeepSeek completion endpoint
# ---------------------------------------------------------------------------

SCRIPT = {"mode": "ok", "tokens": [], "delay": 0.0}


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        if SCRIPT["mode"] == "pow_reject":
            body = json.dumps({"code": 40301, "msg": "INVALID_POW_RESPONSE"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def emit(obj):
            payload = ("data: " + json.dumps(obj) + "\n\n").encode()
            self.wfile.write(hex(len(payload))[2:].encode() + b"\r\n" + payload + b"\r\n")
            self.wfile.flush()

        try:
            emit({"v": {"response": {"message_id": 4242,
                                     "fragments": [{"type": "RESPONSE", "content": ""}]}}})
            for tok in SCRIPT["tokens"]:
                emit({"p": "response/fragments/-1/content", "o": "APPEND", "v": tok})
                if SCRIPT["delay"]:
                    time.sleep(SCRIPT["delay"])
            emit({"p": "response/status", "v": "FINISHED"})
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client stopped early (should_stop) — expected

    def log_message(self, *a):
        pass

    def handle_one_request(self):
        # The should_stop test closes the connection mid-body on purpose; the base handler
        # would dump a ConnectionResetError traceback to stderr for it.
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True


_server = None
_port = None


def _ensure_server():
    global _server, _port
    if _server is None:
        _server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
        _server.daemon_threads = True
        _port = _server.server_address[1]
        threading.Thread(target=_server.serve_forever, daemon=True).start()
    return _port


class FakeSession:
    """Stands in for PersistentSession: real loopback HTTP, no browser or PoW."""

    def __init__(self):
        from curl_cffi.requests import Session
        self._s = Session()
        self.attempts = 0

    def create_session(self):
        return "SESS-1"

    def _open(self, payload):
        port = _ensure_server()
        return self._s.post(f"http://127.0.0.1:{port}/api/v0/chat/completion",
                            json=payload, stream=True)

    def stream_chat(self, url, **kwargs):
        payload = kwargs.get("json")
        self.attempts += 1
        resp = self._open(payload)
        it = resp.iter_content()
        try:
            first = next(it)
        except StopIteration:
            first = b""
        # Mirror PersistentSession.stream_chat's PoW-rejection recovery.
        if _json_error_code(first) in (40301, 40003):
            resp.close()
            SCRIPT["mode"] = "ok"          # a fresh PoW would now succeed
            self.attempts += 1
            resp = self._open(payload)
            it = resp.iter_content()
            try:
                first = next(it)
            except StopIteration:
                first = b""
        return resp, first, it


def _run(tokens, delay=0.0, mode="ok", **kw):
    SCRIPT.update(mode=mode, tokens=tokens, delay=delay)
    client = DeepSeekClient(session=FakeSession())
    deltas, final = [], None
    for kind, val in client.chat_stream("prompt", chat_session_id="S1", **kw):
        if kind == "delta":
            deltas.append((time.time(), val))
        else:
            final = val
    return deltas, final, client


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_stream_yields_multiple_deltas():
    deltas, final, _ = _run(["Hello ", "from ", "DeepSeek."])
    assert len(deltas) >= 3, f"expected incremental deltas, got {len(deltas)}"
    assert "".join(d[1] for d in deltas) == "Hello from DeepSeek."
    assert final.choices[0].message.content == "Hello from DeepSeek."


def test_stream_is_actually_incremental_over_time():
    """Deltas must be spread over time, not delivered all at once at the end."""
    deltas, _, _ = _run(["a" * 20, "b" * 20, "c" * 20], delay=0.12)
    assert len(deltas) >= 3
    spread = deltas[-1][0] - deltas[0][0]
    assert spread > 0.15, f"deltas arrived together (spread {spread:.3f}s) — still buffered"


def test_message_id_preserved_as_int_for_chaining():
    """parent_message_id must round-trip as DeepSeek's native int (a string 422s)."""
    _, final, _ = _run(["ok"])
    assert final.message_id == 4242 and isinstance(final.message_id, int)


def test_should_stop_halts_upstream_read():
    """Once a complete tool call exists, the rest of the reply is abandoned."""
    tokens = ["<Read><file_path>a.py</file_path></Read>",
              " Result: file contains hallucinated junk"]
    deltas, final, _ = _run(tokens, should_stop=lambda t: "</Read>" in t)
    content = final.choices[0].message.content
    assert "</Read>" in content
    assert "hallucinated" not in content, "should_stop did not stop the read"


def test_pow_rejection_recovers_and_streams():
    deltas, final, client = _run(["recovered ", "fine"], mode="pow_reject")
    assert final.choices[0].message.content == "recovered fine"
    assert client.session.attempts >= 2, "expected a retry after PoW rejection"


def test_empty_stream_yields_empty_content():
    deltas, final, _ = _run([])
    assert final.choices[0].message.content == ""


def test_accumulator_matches_buffered_parse():
    """Feeding a body in arbitrary chunks equals parsing it whole."""
    from src.api.sse_parser import parse_stream
    body = "".join(
        'data: {"p":"response/fragments/-1/content","o":"APPEND","v":"%s"}\n\n' % t
        for t in ("one ", "two ", "three")
    )
    whole = parse_stream(body)
    acc = StreamAccumulator()
    for i in range(0, len(body), 7):        # split mid-line on purpose
        acc.feed(body[i:i + 7])
    assert acc.finish().content == whole.content == "one two three"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")


def test_rate_limit_hint_is_surfaced_not_treated_as_empty():
    """
    Regression found in live logs: DeepSeek reports throttling as an `event: hint` whose data
    is {"type":"error","content":"Messages too frequent...","finish_reason":
    "rate_limit_reached"}. The `event:` line is metadata we skip, so the payload used to parse
    as an EMPTY stream — the caller then saw silence and retried straight back into the limit.
    """
    from src.api.sse_parser import parse_stream

    body = (
        'event: ready\ndata: {"request_message_id":3,"response_message_id":4}\n\n'
        'event: hint\ndata: {"type":"error","content":"Messages too frequent. Try again '
        'later.","clear_response":true,"finish_reason":"rate_limit_reached"}\n\n'
        'event: close\ndata: {"click_behavior":"retry","auto_resume":false}\n\n'
    )
    parsed = parse_stream(body)
    assert parsed.error == "Messages too frequent. Try again later."
    assert parsed.finish_reason == "rate_limit_reached"
    assert parsed.content == ""


def test_rate_limited_stream_reports_reason_and_does_not_retry():
    """A stated rate limit must reach the user as text, and must not be retried."""
    import sys as _sys
    import os as _os
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from src.deepbridge.core import turn as turn_core
    from tests.helpers import make_service
    from src.api.models import ChatMessage, ChatResponse, Choice

    class RateLimited:
        def __init__(self):
            self.calls = 0
        def create_session(self):
            return "ds-rl"
        def chat_stream(self, prompt, should_stop=None, **kw):
            self.calls += 1
            # Mirrors what DeepSeekClient yields for a stated refusal: id="error".
            yield ("done", ChatResponse(
                id="error", message_id=None,
                choices=[Choice(message=ChatMessage(
                    role="assistant",
                    content="[DeepSeek rate limit] Messages too frequent. Try again later."))]))

    client = RateLimited()
    service = make_service(client=client)
    events = list(turn_core.run_turn_stream(
        service, [{"role": "user", "content": "hi"}], None, conversation_id="S-RL"))
    text = "".join(v for k, v in events if k == turn_core.TEXT)
    assert "rate limit" in text.lower()
    assert client.calls == 1, "a stated rate limit must NOT be retried"
    assert service.metrics["deepseek_refusals"] == 1
