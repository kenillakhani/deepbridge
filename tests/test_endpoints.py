"""
Tests for the operational HTTP surface: health/readiness, session management, and the
request-safety guards. No browser or network — the DeepSeek client is never constructed.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.proxy_server as proxy
from src.proxy.conversation import ConversationTracker


def _client():
    return proxy.app.test_client()


def test_health_reports_starting_until_client_ready():
    """
    Readiness must distinguish "warming up" from "serving". A flat 200 made a not-yet-logged-in
    proxy look healthy, so the first real request paid the whole login cost or failed.
    """
    proxy._client = None
    r = _client().get("/health")
    assert r.status_code == 503
    body = r.get_json()
    assert body["status"] == "starting" and body["client_ready"] is False

    proxy._client = object()          # pretend the browser session came up
    try:
        r2 = _client().get("/health")
        assert r2.status_code == 200
        assert r2.get_json()["status"] == "ok"
    finally:
        proxy._client = None


def test_health_includes_uptime_and_counters():
    proxy._client = None
    body = _client().get("/health").get_json()
    assert "uptime_seconds" in body and body["uptime_seconds"] >= 0
    assert isinstance(body["requests"], dict)


def test_sessions_endpoint_lists_the_resume_mapping():
    proxy._tracker = ConversationTracker()
    plan = proxy._tracker.plan_turn([{"role": "user", "content": "hi"}], "",
                                    conversation_id="S-EP")
    proxy._tracker.commit(plan, "ds-endpoint", 6)

    body = _client().get("/sessions").get_json()
    assert body["count"] >= 1
    assert body["ttl_seconds"] > 0
    row = next(r for r in body["sessions"] if r["key"] == "cid:S-EP")
    assert row["ds_session_id"] == "ds-endpoint"
    assert row["parent_message_id"] == 6


def test_delete_session_accepts_bare_id_and_is_404_when_absent():
    proxy._tracker = ConversationTracker()
    plan = proxy._tracker.plan_turn([{"role": "user", "content": "hi"}], "",
                                    conversation_id="S-DEL")
    proxy._tracker.commit(plan, "ds-del", 2)

    c = _client()
    # The caller may pass the raw session id; the stored key is prefixed with `cid:`.
    r = c.delete("/sessions/S-DEL")
    assert r.status_code == 200
    assert "cid:S-DEL" in r.get_json()["forgotten"]

    # Now gone -> a fresh DeepSeek chat next time, and a second delete 404s.
    assert c.delete("/sessions/S-DEL").status_code == 404


def test_oversized_body_returns_413_in_anthropic_error_shape():
    original = proxy.app.config["MAX_CONTENT_LENGTH"]
    proxy.app.config["MAX_CONTENT_LENGTH"] = 2048
    try:
        r = _client().post("/v1/messages",
                           json={"messages": [{"role": "user", "content": "x" * 5000}]})
        assert r.status_code == 413
        body = r.get_json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "invalid_request_error"
        # The message must state the limit actually in force, not a stale constant.
        assert "2048" in body["error"]["message"]
    finally:
        proxy.app.config["MAX_CONTENT_LENGTH"] = original


def test_empty_messages_is_a_clean_400():
    r = _client().post("/v1/messages", json={"model": "x", "messages": []})
    assert r.status_code == 400
    assert r.get_json()["type"] == "error"


def test_models_endpoint_advertises_claude_ids():
    """Claude Code refuses to start if the model id it is configured with is absent."""
    ids = {m["id"] for m in _client().get("/v1/models").get_json()["data"]}
    assert "deepseek-chat" in ids
    assert any(i.startswith("claude-") for i in ids)
    # A specific probe is always affirmed.
    assert _client().get("/v1/models/claude-sonnet-5").status_code == 200


def test_doubled_v1_prefix_is_collapsed():
    """Tolerate a base URL written with a trailing /v1 (client appends its own /v1/...)."""
    assert _client().get("/v1/v1/models").status_code == 200


def test_count_tokens_returns_a_number():
    body = _client().post("/v1/messages/count_tokens",
                          json={"messages": [{"role": "user", "content": "hello"}]}).get_json()
    assert isinstance(body["input_tokens"], int) and body["input_tokens"] >= 1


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
