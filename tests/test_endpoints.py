"""
Tests for the operational HTTP surface: health/readiness, session management, and the
request-safety guards.

Each test builds its own app+service via tests.helpers, so there is no shared state and no
browser is ever started.
"""
import json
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


# ---------------------------------------------------------------------------
# A dead browser session must not report healthy.
#
# `client_ready` only meant "the client object exists". The Chromium page behind it can die —
# crash, closed by hand, torn down by something else driving the same profile — and nothing
# noticed: /health kept answering 200 while every request failed with "Target page closed".
# ---------------------------------------------------------------------------

class _DeadSession:
    """A transport whose page has gone."""
    def page_is_alive(self):
        return False


class _WedgedSession:
    """A transport that cannot answer — a browser thread stuck mid-call."""
    def page_is_alive(self):
        raise TimeoutError("browser call timed out")


def test_health_is_degraded_when_the_session_is_dead():
    client, service = make_app(["hi"])
    service.get_client()
    assert client.get("/health").status_code == 200      # healthy first

    service._client.session = _DeadSession()
    r = client.get("/health")
    body = r.get_json()
    assert r.status_code == 503, "a dead session must not report healthy"
    assert body["status"] == "degraded"
    assert body["client_exists"] is True                 # the object is still there...
    assert body["session_live"] is False                 # ...but it cannot serve
    assert body["client_ready"] is False


def test_degraded_is_distinct_from_starting():
    """
    Both are 503, but they need opposite responses: `starting` resolves itself, `degraded`
    needs a restart. Collapsing them leaves an operator waiting for a recovery that cannot
    happen.
    """
    client, service = make_app(["hi"])
    assert client.get("/health").get_json()["status"] == "starting"
    service.get_client()
    service._client.session = _DeadSession()
    assert client.get("/health").get_json()["status"] == "degraded"


def test_health_never_raises_when_the_probe_fails():
    # The probe runs on the browser thread; a wedged one must degrade the report, not hang or
    # 500 the endpoint that exists to report exactly that condition.
    client, service = make_app(["hi"])
    service.get_client()
    service._client.session = _WedgedSession()
    r = client.get("/health")
    assert r.status_code == 503
    assert r.get_json()["status"] == "degraded"


def test_a_client_without_the_probe_is_treated_as_live():
    """
    Reporting a browser problem for a proxy that has no browser would be a worse lie than the
    one this fixes. The fake client in these tests has no `session`, and must still read ok.
    """
    client, service = make_app(["hi"])
    service.get_client()
    assert not hasattr(service._client, "session")
    assert client.get("/health").get_json()["status"] == "ok"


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


# ---------------------------------------------------------------------------
# /config — applying settings to a RUNNING proxy
#
# The proxy's environment is fixed when it spawns, so `deepbridge config set` would otherwise
# persist a value the proxy keeps ignoring until its next restart. This endpoint is what makes
# a change take effect on the next turn.
# ---------------------------------------------------------------------------

def _config_env_guard():
    """Save/restore the settings this endpoint mutates, so tests don't leak into each other."""
    from src.deepbridge.cli import settings_spec as spec
    return {s.env: os.environ.get(s.env) for s in spec.SETTINGS}


def _config_env_restore(saved):
    for name, val in saved.items():
        if val is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = val


def test_config_get_reports_effective_settings():
    client, _ = make_app()
    body = client.get("/config").get_json()
    assert "settings" in body and "live_keys" in body
    assert "thinking-threshold" in body["settings"]
    # Only the per-request settings may be pushed live.
    assert set(body["live_keys"]) == {
        "thinking-threshold", "effort", "effort-default", "web-search"}


def test_config_post_applies_a_live_setting():
    saved = _config_env_guard()
    try:
        client, _ = make_app()
        r = client.post("/config", json={"thinking-threshold": "low"})
        assert r.status_code == 200
        assert r.get_json()["settings"]["thinking-threshold"] == "low"
        assert os.environ["DEEPBRIDGE_THINKING_THRESHOLD"] == "low"
    finally:
        _config_env_restore(saved)


def test_config_post_null_clears_a_setting():
    saved = _config_env_guard()
    try:
        client, _ = make_app()
        client.post("/config", json={"web-search": "0"})
        client.post("/config", json={"web-search": None})
        assert "DEEPBRIDGE_WEB_SEARCH" not in os.environ
    finally:
        _config_env_restore(saved)


def test_config_post_rejects_a_restart_required_setting():
    """
    Accepting `port` here would report success while changing nothing — config/settings.py
    read it once at import. Refusing is the honest answer.
    """
    saved = _config_env_guard()
    try:
        client, _ = make_app()
        r = client.post("/config", json={"port": "9999"})
        assert r.status_code == 409
        assert "restart" in r.get_json()["error"]
    finally:
        _config_env_restore(saved)


def test_config_post_rejects_unknown_and_invalid_values():
    saved = _config_env_guard()
    try:
        client, _ = make_app()
        assert client.post("/config", json={"nope": "x"}).status_code == 400
        assert client.post("/config", json={"thinking-threshold": "turbo"}).status_code == 400
        assert client.post("/config", json={}).status_code == 400
        assert client.post("/config", json=[1, 2]).status_code == 400
        # A bad value must not be half-applied.
        assert os.environ.get("DEEPBRIDGE_THINKING_THRESHOLD") != "turbo"
    finally:
        _config_env_restore(saved)


def test_config_change_alters_request_behaviour():
    """
    The point of the endpoint: the SAME prompt behaves differently after the push, with no
    restart. Asserting the reported value alone would not prove the request path picked it up.
    """
    saved = _config_env_guard()
    try:
        client, service = make_app(["one", "two"])
        tools = [{"name": "WebSearch", "description": "Search the web.",
                  "input_schema": {"type": "object",
                                   "properties": {"q": {"type": "string"}}}}]

        def turn(conversation, text):
            # Distinct conversation ids: two identical bodies would resolve to the same
            # tracked turn and the second would never reach the client.
            client.post("/v1/messages", json={
                "model": "m", "max_tokens": 50, "tools": tools,
                "metadata": {"user_id": json.dumps({"session_id": conversation})},
                "messages": [{"role": "user", "content": text}]})

        turn("c1", "search the web for rust")
        client.post("/config", json={"web-search": "0"})
        turn("c2", "search the web for go")

        assert service.fake_client.search_flags == [True, False], (
            "the second turn should not have searched")
    finally:
        _config_env_restore(saved)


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
