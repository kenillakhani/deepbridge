"""
Operational endpoints: health/readiness, the session-resume mapping, and live settings.

`/sessions` exists because resume state was otherwise only inferable from log lines. It
exposes which Claude Code session is bound to which DeepSeek chat, how many turns have been
replayed, and how stale each binding is — and lets one bad mapping be dropped without
restarting the proxy or wiping everything.

`/config` exists because a running proxy's environment is fixed at spawn, so `deepbridge
config set` could persist a value the proxy would go on ignoring until its next restart. The
reasoning and search settings are re-read on every request, so pushing them here takes effect
on the next turn.
"""
import logging
import os

from flask import Blueprint, current_app, jsonify, request

from src.deepbridge.cli import settings_spec as spec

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

    503 while the browser session is warming up, so a supervisor or wait-for script can tell
    "starting" from "ready" — a flat 200 made a not-yet-logged-in proxy look healthy and the
    first real request then paid the whole login cost or failed.

    Also 503 once the session has DIED. `status` separates the two: `starting` resolves on its
    own, `degraded` needs `deepbridge restart`. Previously a dead Chromium page still reported
    200 and every request failed with "Target page closed".
    """
    info = _service().health()
    return jsonify(info), (200 if info["client_ready"] else 503)


def _effective_config() -> dict:
    """What each setting resolves to in THIS process, right now."""
    return {
        s.key: spec.from_env_value(s, os.environ.get(s.env))
        for s in spec.SETTINGS
    }


@bp.get("/config")
def get_config():
    """The settings the proxy is actually using — the answer to 'did my change apply?'."""
    return jsonify({
        "settings": _effective_config(),
        "live_keys": [s.key for s in spec.SETTINGS if s.live],
    })


@bp.post("/config")
def set_config():
    """
    Apply settings to this running process.

    Only the per-request settings are accepted. A restart-required key is REJECTED rather
    than stored: writing it here would change nothing (config/settings.py read it once at
    import) while reporting success, which is the one outcome worse than refusing.
    """
    payload = request.get_json(force=True, silent=True)
    if not isinstance(payload, dict) or not payload:
        return jsonify({"error": "expected a JSON object of settings"}), 400

    for key, value in payload.items():
        setting = spec.BY_KEY.get(key)
        if setting is None:
            return jsonify({"error": f"unknown setting '{key}'"}), 400
        if not setting.live:
            return jsonify({
                "error": f"'{key}' cannot be changed on a running proxy — restart to apply",
            }), 409
        if value is not None:
            if not isinstance(value, str):
                return jsonify({"error": f"'{key}' must be a string or null"}), 400
            # Accept either the display form ("on") or the wire form ("1"); validate against
            # whichever the setting declares so a bad value never reaches the request path.
            display = spec.from_env_value(setting, value)
            problem = setting.validate(display)
            if problem and setting.validate(value):
                return jsonify({"error": f"'{key}': {problem}"}), 400

    for key, value in payload.items():
        setting = spec.BY_KEY[key]
        if value is None:
            os.environ.pop(setting.env, None)
        else:
            os.environ[setting.env] = value
        logger.info("config: %s -> %s (live)", key, "unset" if value is None else value)

    return jsonify({"settings": _effective_config()})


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
