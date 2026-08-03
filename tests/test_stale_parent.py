"""
Stale-parent recovery: DeepSeek rejecting our parent_message_id (biz_code 26).

A resumed conversation can outlive the message it chains onto — DeepSeek then answers
biz_code 26 instead of a stream. The same prompt succeeds on a fresh session, so this is
recoverable, and the recovery has to be exact:

  - forward EVERY argument (a dropped ref_file_ids silently loses the user's attachment)
  - retry against a genuinely NEW session (reusing the caller's explicit one rebuilds the
    very parent DeepSeek just rejected, so the retry fails identically)
  - retry at most once (a server answering 26 twice must not recurse)
  - never surface a blank reply or a bare "26" to the user

Both chat paths are covered. The streaming one matters most: it is what Claude Code uses.
"""
import json
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from src.api.client import (
    DeepSeekClient,
    _biz_code,
    _http_error_text,
    _STALE_PARENT_BIZ_CODE,
)

# A 26 body carrying ONLY data.biz_code — no top-level code/msg. This is the shape that made
# the first version of the fix unreachable, because _biz_error() returns None for it.
STALE_BARE = json.dumps({"data": {"biz_code": 26}}).encode()
# A 26 body that also carries code/msg, as some DeepSeek errors do.
STALE_FULL = json.dumps({"code": 26, "msg": "message not found",
                         "data": {"biz_code": 26}}).encode()

def _ok_sse(message_id: int = 777, text: str = "hi there") -> bytes:
    """A minimal successful stream. message_id rides the metadata object, not a path."""
    return (
        b"data: " + json.dumps({"v": {"response": {"message_id": message_id,
                                                  "fragments": []}}}).encode() + b"\n\n"
        b"data: " + json.dumps({"p": "response/content", "v": text}).encode() + b"\n\n"
        b"data: " + json.dumps({"p": "response/status", "v": "FINISHED"}).encode() + b"\n\n"
    )


OK_SSE = _ok_sse()


class _Resp:
    def __init__(self, text: bytes):
        self.status_code = 200
        self._text = text

    @property
    def text(self):
        return self._text.decode()

    def json(self):
        return json.loads(self._text.decode())

    def close(self):
        pass


class ScriptedSession:
    """
    Stands in for PersistentSession, replaying a scripted sequence of bodies.

    `bodies` is consumed one per completion request; the last entry repeats, so a
    single-element script models a server that always fails the same way.
    """

    def __init__(self, bodies, fail_create_session=False):
        self._bodies = list(bodies)
        self.payloads = []          # the payload of every completion attempt
        self.sessions_created = 0
        self._fail_create = fail_create_session

    def create_session(self):
        if self._fail_create:
            raise RuntimeError("session endpoint down")
        self.sessions_created += 1
        return f"fresh-{self.sessions_created}"

    def _next(self) -> bytes:
        return self._bodies[0] if len(self._bodies) == 1 else self._bodies.pop(0)

    def stream_chat(self, url, **kwargs):
        self.payloads.append(kwargs.get("json"))
        body = self._next()
        return _Resp(body), body, iter([])

    def post(self, url, **kwargs):
        self.payloads.append(kwargs.get("json"))
        return _Resp(self._next())


def _client(bodies, **kw):
    session = ScriptedSession(bodies, **kw)
    return DeepSeekClient(session=session), session


def _stream_text(client, **kw):
    events = list(client.chat_stream("q", **kw))
    done = [v for k, v in events if k == "done"][-1]
    return done


# --- classification --------------------------------------------------------

def test_biz_code_read_from_bare_body():
    # _biz_error() reports None here, so the retry must not be gated on it.
    assert _biz_code(STALE_BARE) == _STALE_PARENT_BIZ_CODE


def test_biz_code_read_from_full_body():
    assert _biz_code(STALE_FULL) == _STALE_PARENT_BIZ_CODE


def test_biz_code_none_for_sse_and_junk():
    assert _biz_code(OK_SSE) is None
    assert _biz_code(b"") is None
    assert _biz_code(b"not json") is None
    assert _biz_code(json.dumps({"data": None}).encode()) is None
    assert _biz_code(json.dumps({"data": {}}).encode()) is None


def test_biz_code_rejects_boolean():
    # `True` is an int in Python; it must not read as a code.
    assert _biz_code(json.dumps({"data": {"biz_code": True}}).encode()) is None


# --- streaming path (what Claude Code uses) -------------------------------

def test_stream_recovers_from_stale_parent():
    client, session = _client([STALE_BARE, OK_SSE])
    done = _stream_text(client, chat_session_id="old-sess", parent_message_id=999)
    assert done.id != "error"
    assert done.choices[0].message.content == "hi there"
    assert len(session.payloads) == 2


def test_stream_retry_uses_a_fresh_session_not_the_stale_one():
    # The heart of the bug: reset() only cleared instance state, so a caller-supplied
    # session id was rebuilt verbatim and the retry hit the identical stale parent.
    client, session = _client([STALE_BARE, OK_SSE])
    _stream_text(client, chat_session_id="old-sess", parent_message_id=999)
    retry = session.payloads[1]
    assert retry["chat_session_id"] == "fresh-1"
    assert retry["chat_session_id"] != "old-sess"
    assert retry["parent_message_id"] is None


def test_stream_retry_preserves_attachments_and_model():
    # Dropped before the fix — an image turn lost its file refs and vision model on retry.
    client, session = _client([STALE_BARE, OK_SSE])
    _stream_text(client, chat_session_id="old", parent_message_id=1,
                 ref_file_ids=["file-7"], model_type="vision")
    retry = session.payloads[1]
    assert retry["ref_file_ids"] == ["file-7"]
    assert retry["model_type"] == "vision"


def test_stream_retry_preserves_thinking_and_search():
    client, session = _client([STALE_BARE, OK_SSE])
    _stream_text(client, chat_session_id="old", parent_message_id=1,
                 thinking_enabled=True, search_enabled=True)
    retry = session.payloads[1]
    assert retry["thinking_enabled"] is True
    assert retry["search_enabled"] is True


def test_stream_retries_only_once():
    client, session = _client([STALE_BARE])          # always stale
    done = _stream_text(client, chat_session_id="old", parent_message_id=1)
    assert len(session.payloads) == 2                # not unbounded recursion
    assert done.id == "error"


def test_stream_reports_persistent_stale_instead_of_blank_reply():
    # Before this branch existed the JSON error body parsed as an empty stream and the user
    # got silence with no explanation.
    client, _ = _client([STALE_BARE])
    done = _stream_text(client, chat_session_id="old", parent_message_id=1)
    text = done.choices[0].message.content
    assert text.strip()
    assert "session" in text.lower()
    assert "26" not in text                          # no raw biz code leaked


def test_stream_full_body_shape_also_recovers():
    client, session = _client([STALE_FULL, OK_SSE])
    done = _stream_text(client, chat_session_id="old", parent_message_id=1)
    assert done.choices[0].message.content == "hi there"
    assert len(session.payloads) == 2


def test_stream_reports_when_a_fresh_session_cannot_be_opened():
    # No session to retry into: report as assistant text rather than raising, so the route
    # doesn't turn it into a 500.
    client, _ = _client([STALE_BARE], fail_create_session=True)
    done = _stream_text(client, chat_session_id="old", parent_message_id=1)
    assert done.id == "error"
    assert "[proxy error]" in done.choices[0].message.content


def test_stream_unrelated_error_is_still_reported_verbatim():
    other = json.dumps({"code": 40301, "msg": "pow required"}).encode()
    client, session = _client([other])
    done = _stream_text(client)
    assert done.id == "error"
    assert "40301" in done.choices[0].message.content
    assert len(session.payloads) == 1                # not retried as a stale parent


# --- buffered path --------------------------------------------------------

def test_buffered_recovers_from_stale_parent():
    client, session = _client([STALE_BARE, OK_SSE])
    resp = client.chat("q", chat_session_id="old", parent_message_id=42)
    assert resp.choices[0].message.content == "hi there"
    assert len(session.payloads) == 2


def test_buffered_retry_uses_fresh_session_and_keeps_args():
    client, session = _client([STALE_BARE, OK_SSE])
    client.chat("q", chat_session_id="old", parent_message_id=42,
                ref_file_ids=["f1"], model_type="vision")
    retry = session.payloads[1]
    assert retry["chat_session_id"] == "fresh-1"
    assert retry["parent_message_id"] is None
    assert retry["ref_file_ids"] == ["f1"]
    assert retry["model_type"] == "vision"


def test_buffered_retries_only_once():
    client, session = _client([STALE_BARE])
    resp = client.chat("q", chat_session_id="old", parent_message_id=42)
    assert len(session.payloads) == 2
    assert resp.id == "error"
    assert "session" in resp.choices[0].message.content.lower()


def test_buffered_success_path_is_untouched():
    client, session = _client([OK_SSE])
    resp = client.chat("q")
    assert resp.choices[0].message.content == "hi there"
    assert len(session.payloads) == 1


# --- the reroute must reach the conversation mapping ----------------------
# The retry answers on a session the caller never asked for. If the proxy commits the
# rejected id instead, every later turn chains onto the same dead reference: the stale error
# repeats forever and the conversation loses its server-side context.

def test_client_publishes_the_session_it_rerouted_to():
    client, _ = _client([STALE_BARE, OK_SSE])
    _stream_text(client, chat_session_id="old-sess", parent_message_id=9)
    assert client.rerouted_from("old-sess") == "fresh-1"


def test_reroute_is_keyed_to_the_rejected_session():
    # One client is shared across worker threads, so a bare "last reroute" latch could be
    # read by a concurrent turn that never had a stale parent — silently repointing an
    # unrelated conversation at this turn's session.
    client, _ = _client([STALE_BARE, OK_SSE])
    _stream_text(client, chat_session_id="old-sess", parent_message_id=9)
    assert client.rerouted_from("old-sess") == "fresh-1"
    assert client.rerouted_from("some-other-conversation") is None
    assert client.rerouted_from(None) is None


def test_no_reroute_on_a_clean_turn():
    client, _ = _client([OK_SSE])
    _stream_text(client, chat_session_id="s")
    assert client.rerouted_from("s") is None


def test_proxy_commits_the_rerouted_session_and_reuses_it():
    # End-to-end over the turn core: turn 1 hits a stale parent and recovers; turn 2 must go
    # to the NEW session, not back to the rejected one.
    from tests.helpers import make_service
    from src.deepbridge.core import turn as turn_core

    session = ScriptedSession([STALE_BARE, _ok_sse(101), _ok_sse(102)])
    real = DeepSeekClient(session=session)
    service = make_service(client=real)

    for text in ("turn one", "turn two"):
        list(turn_core.run_turn_stream(service, [{"role": "user", "content": text}], None,
                                       conversation_id="conv-A"))

    # Three attempts: the stale one, its retry, then turn two.
    used = [p["chat_session_id"] for p in session.payloads]
    assert len(used) == 3
    assert used[0] != used[1]        # rerouted away from the rejected session
    assert used[1] == used[2]        # turn two reused the session that actually worked
    assert used.count(used[0]) == 1  # the rejected session is never chained onto again


# --- HTTP error wording ---------------------------------------------------
# A bare "DeepSeek returned 401" mid-session doesn't tell the user the cause (an expired web
# login) or the fix, so the codes this proxy actually provokes name both.

@pytest.mark.parametrize("status,needle", [
    (401, "deepbridge setup"),
    (403, "deepbridge setup"),
    (429, "rate limit"),
    (503, "temporary"),
])
def test_http_errors_say_what_to_do(status, needle):
    assert needle in _http_error_text(status).lower()


def test_unknown_http_error_still_reports_the_code():
    assert "418" in _http_error_text(418)


class _ErrResp(_Resp):
    def __init__(self, status):
        super().__init__(b'{"msg":"nope"}')
        self.status_code = status


def test_stream_surfaces_actionable_auth_error():
    client, session = _client([OK_SSE])
    session.stream_chat = lambda url, **kw: (_ErrResp(401), b'{"msg":"nope"}', iter([]))
    done = _stream_text(client)
    assert done.id == "error"
    assert "deepbridge setup" in done.choices[0].message.content.lower()
