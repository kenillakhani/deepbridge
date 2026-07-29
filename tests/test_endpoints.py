"""
Tests for the operational HTTP surface: health/readiness, session management, and the
request-safety guards.

Each test builds its own app+service via tests.helpers, so there is no shared state and no
browser is ever started.
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.helpers import anthropic_request, make_app


def test_health_reports_starting_until_client_ready():
    """
    Readiness must distinguish "warming up" from "serving". A flat 200 made a not-yet-logged-in
    proxy look healthy, so the first real request paid the whole login cost or failed.
    """
    client, service = make_app(["hi"])
    r = client.get("/health")
    assert r.status_code == 503
    body = r.get_json()
    assert body["status"] == "starting" and body["client_ready"] is False

    service.get_client()            # simulate the warm-up completing
    r2 = client.get("/health")
    assert r2.status_code == 200
    assert r2.get_json()["status"] == "ok"


def test_health_includes_uptime_and_counters():
    client, _ = make_app()
    body = client.get("/health").get_json()
    assert body["uptime_seconds"] >= 0
    assert isinstance(body["requests"], dict)


def test_health_counts_turns_and_aux_separately():
    client, service = make_app(["real answer"])
    client.post("/v1/messages", json=anthropic_request(
        [{"role": "user", "content": "hello"}], session_id="H1", stream=False))
    body = client.get("/health").get_json()
    assert body["requests"]["deepseek_turns"] == 1
    assert body["tracked_conversations"] == 1


def test_sessions_endpoint_lists_the_resume_mapping():
    client, service = make_app(["ok"])
    client.post("/v1/messages", json=anthropic_request(
        [{"role": "user", "content": "hi"}], session_id="S-EP", stream=False))

    body = client.get("/sessions").get_json()
    assert body["count"] >= 1
    assert body["ttl_seconds"] > 0
    row = next(r for r in body["sessions"] if r["key"] == "cid:S-EP")
    assert row["ds_session_id"] == "ds-session-1"
    assert row["turns_sent"] >= 1
    assert row["idle_seconds"] < 30


def test_delete_session_accepts_bare_id_and_404s_when_absent():
    client, _ = make_app(["ok"])
    client.post("/v1/messages", json=anthropic_request(
        [{"role": "user", "content": "hi"}], session_id="S-DEL", stream=False))

    # The caller may pass the raw session id; the stored key is prefixed with `cid:`.
    r = client.delete("/sessions/S-DEL")
    assert r.status_code == 200
    assert "cid:S-DEL" in r.get_json()["forgotten"]

    assert client.delete("/sessions/S-DEL").status_code == 404


def test_forgetting_a_session_starts_a_fresh_deepseek_chat():
    client, service = make_app(["one", "two"])
    body = anthropic_request([{"role": "user", "content": "hi"}],
                             session_id="S-FRESH", stream=False)
    client.post("/v1/messages", json=body)
    client.delete("/sessions/S-FRESH")
    client.post("/v1/messages", json=body)
    assert service.fake_client.sessions_created == 2


def test_oversized_body_returns_413_in_anthropic_error_shape():
    client, service = make_app()
    original = None
    # Shrink the limit on the live app config for a fast test.
    for app_cfg in [client.application.config]:
        original = app_cfg["MAX_CONTENT_LENGTH"]
        app_cfg["MAX_CONTENT_LENGTH"] = 2048
    try:
        r = client.post("/v1/messages",
                        json={"messages": [{"role": "user", "content": "x" * 5000}]})
        assert r.status_code == 413
        body = r.get_json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "invalid_request_error"
        # The message must state the limit actually in force, not a stale constant.
        assert "2048" in body["error"]["message"]
    finally:
        client.application.config["MAX_CONTENT_LENGTH"] = original


def test_empty_messages_is_a_clean_400():
    client, _ = make_app()
    r = client.post("/v1/messages", json={"model": "x", "messages": []})
    assert r.status_code == 400
    assert r.get_json()["type"] == "error"


def test_models_endpoint_advertises_claude_ids():
    """Claude Code refuses to start if the model id it is configured with is absent."""
    client, _ = make_app()
    ids = {m["id"] for m in client.get("/v1/models").get_json()["data"]}
    assert "deepseek-chat" in ids
    assert any(i.startswith("claude-") for i in ids)
    assert client.get("/v1/models/claude-sonnet-5").status_code == 200


def test_doubled_v1_prefix_is_collapsed():
    """Tolerate a base URL written with a trailing /v1 (client appends its own /v1/...)."""
    client, _ = make_app()
    assert client.get("/v1/v1/models").status_code == 200


def test_count_tokens_returns_a_number():
    client, _ = make_app()
    body = client.post("/v1/messages/count_tokens",
                       json={"messages": [{"role": "user", "content": "hello"}]}).get_json()
    assert isinstance(body["input_tokens"], int) and body["input_tokens"] >= 1


def test_unhandled_error_becomes_a_json_api_error():
    """
    Flask's default HTML 500 is unparseable to Claude Code. A turn that raises must still
    produce the Anthropic error shape.
    """
    class Exploding:
        def create_session(self):
            raise RuntimeError("boom")
        def chat(self, *a, **k):
            raise RuntimeError("boom")
        def chat_stream(self, *a, **k):
            raise RuntimeError("boom")

    client, service = make_app(client=Exploding())
    r = client.post("/v1/messages", json=anthropic_request(
        [{"role": "user", "content": "hi"}], session_id="S-ERR", stream=False))
    # run_turn catches and reports the failure as assistant text rather than a 500.
    assert r.status_code == 200
    assert "proxy error" in r.get_json()["content"][0]["text"]
    assert service.metrics["errors"] == 1


def test_two_services_coexist_in_one_process():
    """
    The DI refactor's payoff: independent apps with independent state. With module-level
    globals this was impossible.
    """
    a_client, a_service = make_app(["from A"])
    b_client, b_service = make_app(["from B"])
    a_client.post("/v1/messages", json=anthropic_request(
        [{"role": "user", "content": "hi"}], session_id="only-in-A", stream=False))

    assert a_service.tracker.size() == 1
    assert b_service.tracker.size() == 0
    assert a_service.db_path != b_service.db_path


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
