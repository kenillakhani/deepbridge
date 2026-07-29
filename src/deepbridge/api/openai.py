"""
OpenAI-compatible endpoint (`/v1/chat/completions`) plus `/v1/models`.

Claude Code speaks the Anthropic API, so this is the secondary path — kept because the
translation core is shared and other OpenAI-compatible clients can point at it. The SSE
framing differs from Anthropic's (flat `choices[].delta` chunks terminated by `[DONE]`), so
it lives here rather than in the turn core.
"""
import json
import logging
import time
import uuid

from flask import Blueprint, Response, current_app, jsonify, request

from src.deepbridge.api.sse import SSE_HEADERS
from src.deepbridge.core import turn as turn_core
from src.proxy.tool_protocol import to_openai_tool_call

logger = logging.getLogger(__name__)

bp = Blueprint("openai", __name__)

MODEL_ID = "deepseek-chat"

# Claude Code probes /v1/models for the exact id it is configured with and refuses to start
# if it is absent. The proxy ignores the model field (everything routes to DeepSeek), so the
# common Claude ids are advertised alongside deepseek-chat.
ADVERTISED_MODELS = [
    MODEL_ID,
    "claude-opus-4-8", "claude-opus-4-8[1m]",
    "claude-opus-4-7", "claude-sonnet-5", "claude-haiku-4-5",
    "claude-3-5-haiku-20241022",   # Claude Code's small/background model
]


def _service():
    return current_app.extensions["deepbridge"]


def _chunk(chat_id, created, delta, finish_reason=None):
    body = {
        "id": chat_id, "object": "chat.completion.chunk", "created": created,
        "model": MODEL_ID,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(body)}\n\n"


def stream_openai_turn(chat_id, created, events):
    """Frame turn events as OpenAI-format SSE (mirrors the Anthropic streaming path)."""
    yield _chunk(chat_id, created, {"role": "assistant", "content": ""})
    calls = []
    for kind, val in events:
        if kind == turn_core.TEXT:
            if val:
                yield _chunk(chat_id, created, {"content": val})
        elif kind == turn_core.CALLS:
            calls = val or []
            break
        elif kind == turn_core.END:
            break

    if calls:
        openai_calls = [to_openai_tool_call(c, f"call_{uuid.uuid4().hex[:12]}") for c in calls]
        for idx, oc in enumerate(openai_calls):
            yield _chunk(chat_id, created, {"tool_calls": [{
                "index": idx, "id": oc["id"], "type": "function",
                "function": {"name": oc["function"]["name"], "arguments": ""},
            }]})
            args = oc["function"]["arguments"]
            for i in range(0, len(args), 128):
                yield _chunk(chat_id, created, {"tool_calls": [{
                    "index": idx, "function": {"arguments": args[i:i + 128]},
                }]})
        yield _chunk(chat_id, created, {}, finish_reason="tool_calls")
    else:
        yield _chunk(chat_id, created, {}, finish_reason="stop")
    yield "data: [DONE]\n\n"


def _completion_body(chat_id, created, text, calls):
    if calls:
        openai_calls = [to_openai_tool_call(c, f"call_{uuid.uuid4().hex[:12]}") for c in calls]
        message = {"role": "assistant", "content": None, "tool_calls": openai_calls}
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": text or ""}
        finish = "stop"
    return {
        "id": chat_id, "object": "chat.completion", "created": created, "model": MODEL_ID,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@bp.post("/v1/chat/completions")
def chat_completions():
    service = _service()
    data = request.get_json(force=True, silent=True) or {}
    messages = data.get("messages", [])
    tools = data.get("tools")
    stream = data.get("stream", False)
    req_model = data.get("model", "")

    if not messages:
        return jsonify({"error": {"message": "no messages provided"}}), 400

    chat_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    if stream:
        def events():
            try:
                for ev in turn_core.run_turn_stream(service, messages, tools,
                                                    model=req_model):
                    yield ev
            except Exception as e:
                logger.exception("run_turn_stream failed")
                service.count("errors")
                yield (turn_core.TEXT, f"[proxy error] {e}")
                yield (turn_core.END, "")

        return Response(stream_openai_turn(chat_id, created, events()),
                        content_type="text/event-stream", headers=SSE_HEADERS)

    try:
        text, calls = turn_core.run_turn(service, messages, tools, model=req_model)
    except Exception as e:
        logger.exception("run_turn failed")
        service.count("errors")
        return jsonify(_completion_body(chat_id, created, f"[proxy error] {e}", None)), 200

    if calls:
        return jsonify(_completion_body(chat_id, created, None, calls)), 200
    return jsonify(_completion_body(chat_id, created, text, None)), 200


@bp.get("/v1/models")
def list_models():
    return jsonify({"object": "list", "data": [
        {"id": m, "object": "model", "created": 1686935002, "owned_by": "deepseek-proxy"}
        for m in ADVERTISED_MODELS
    ]})


@bp.get("/v1/models/<path:model_id>")
def get_model(model_id):
    """Claude Code may GET a specific model to confirm it exists — always affirm."""
    return jsonify({"id": model_id, "object": "model", "created": 1686935002,
                    "owned_by": "deepseek-proxy"})
