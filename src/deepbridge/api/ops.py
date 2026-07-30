"""
Operational endpoints: health/readiness and the session-resume mapping.

`/sessions` exists because resume state was otherwise only inferable from log lines. It
exposes which Claude Code session is bound to which DeepSeek chat, how many turns have been
replayed, and how stale each binding is — and lets one bad mapping be dropped without
restarting the proxy or wiping everything.
"""
import logging

from flask import Blueprint, current_app, jsonify

logger = logging.getLogger(__name__)

bp = Blueprint("ops", __name__)

MODEL_ID = "deepseek-chat"

# Claude Code probes /v1/models for the exact model id it is configured with and refuses to
# start if it is absent. The proxy ignores the model field entirely (everything routes to
# DeepSeek), so the common Claude ids are advertised alongside deepseek-chat.
ADVERTISED_MODELS = [
    MODEL_ID,
    "claude-opus-4-8", "claude-opus-4-8[1m]",
    "claude-opus-4-7", "claude-sonnet-5", "claude-haiku-4-5",
    "claude-3-5-haiku-20241022",   # Claude Code's small/background model
]


def _service():
    return current_app.extensions["deepbridge"]


@bp.get("/v1/models")
def list_models():
    return jsonify({"object": "list", "data": [
        {"id": m, "object": "model", "created": 1686935002, "owned_by": "deepbridge"}
        for m in ADVERTISED_MODELS
    ]})


@bp.get("/v1/models/<path:model_id>")
def get_model(model_id):
    """Claude Code may GET a specific model to confirm it exists — always affirm."""
    return jsonify({"id": model_id, "object": "model", "created": 1686935002,
                    "owned_by": "deepbridge"})


@bp.get("/health")
def health():
    """
    Liveness/readiness probe.

    Returns 503 while the browser session is still warming up, so a supervisor or wait-for
    script can distinguish "starting" from "ready" — a flat 200 made a not-yet-logged-in
    proxy look healthy and the first real request then paid the whole login cost or failed.
    """
    info = _service().health()
    return jsonify(info), (200 if info["client_ready"] else 503)


@bp.get("/sessions")
def list_sessions():
    service = _service()
    convs = service.tracker.list_conversations()
    return jsonify({
        "count": len(convs),
        "ttl_seconds": service.tracker.ttl,
        "sessions": convs,
    })


@bp.delete("/sessions/<path:key>")
def forget_session(key):
    """Drop one mapping so the next request for it starts a fresh DeepSeek chat."""
    service = _service()
    # Accept either the raw session id or the stored `cid:` form.
    candidates = [key] if key.startswith("cid:") else [f"cid:{key}", key]
    removed = [k for k in candidates if service.tracker.forget(k)]
    if not removed:
        return jsonify({"error": "no such session", "key": key}), 404
    logger.info("forgot conversation mapping(s): %s", removed)
    return jsonify({"forgotten": removed})
