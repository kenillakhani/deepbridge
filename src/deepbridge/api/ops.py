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


def _service():
    return current_app.extensions["deepbridge"]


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
