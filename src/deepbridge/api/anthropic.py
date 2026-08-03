"""
Anthropic Messages API endpoint — the path Claude Code uses.

Translation between the Anthropic wire format and the proxy's internal representation lives
in src/proxy/anthropic_api.py; this module is only the HTTP layer: parse, delegate to the
turn core, and frame the response.
"""
import logging

from flask import Blueprint, Response, current_app, jsonify, request

from src.deepbridge.api.sse import SSE_HEADERS
from src.deepbridge.core import turn as turn_core
from src.proxy import anthropic_api

logger = logging.getLogger(__name__)

bp = Blueprint("anthropic", __name__)


def _service():
    return current_app.extensions["deepbridge"]


@bp.post("/v1/messages")
def messages():
    service = _service()
    data = request.get_json(force=True, silent=True) or {}
    model = data.get("model", "deepseek-chat")
    stream = data.get("stream", False)

    service.debug.dump_request_meta(data, dict(request.headers), request.args.to_dict())

    messages_internal, tools = anthropic_api.anthropic_to_internal(data)
    if not messages_internal:
        return jsonify({"type": "error", "error": {
            "type": "invalid_request_error", "message": "no messages"}}), 400

    conversation_id = anthropic_api.conversation_id_from_metadata(data)

    if stream:
        # Real incremental streaming: text reaches Claude Code as DeepSeek writes it, and a
        # tool call is emitted as soon as it parses. An exception escaping the generator
        # would truncate the SSE stream mid-event, leaving the client hanging, so failures
        # are converted into a text delta and a clean termination.
        def events():
            try:
                for ev in turn_core.run_turn_stream(
                    service, messages_internal, tools,
                    conversation_id=conversation_id, model=model, request=data,
                ):
                    yield ev
            except Exception as e:
                logger.exception("run_turn_stream failed")
                service.count("errors")
                yield (turn_core.TEXT, f"[proxy error] {e}")
                yield (turn_core.END, "")

        return Response(anthropic_api.stream_anthropic_turn(model, events()),
                        content_type="text/event-stream", headers=SSE_HEADERS)

    try:
        text, calls = turn_core.run_turn(
            service, messages_internal, tools,
            conversation_id=conversation_id, model=model, request=data,
        )
    except Exception as e:
        logger.exception("run_turn failed (anthropic)")
        service.count("errors")
        text, calls = f"[proxy error] {e}", []

    return jsonify(anthropic_api.build_anthropic_message(model, text, calls)), 200


@bp.post("/v1/messages/count_tokens")
def count_tokens():
    """The web endpoint has no token accounting; Claude Code only needs a number back."""
    import json

    data = request.get_json(force=True, silent=True) or {}
    approx = len(json.dumps(data.get("messages", []))) // 4
    return jsonify({"input_tokens": max(approx, 1)})
