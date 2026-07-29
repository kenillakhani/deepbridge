import json
import uuid
import logging
from typing import Callable, Iterator, Optional
from src.network.transport import PersistentSession
from src.api.sse_parser import parse_stream, StreamAccumulator
from src.api.models import ChatResponse, Choice, ChatMessage

logger = logging.getLogger(__name__)


def _error_response(text: str) -> ChatResponse:
    """A ChatResponse carrying a proxy-level error as the assistant message."""
    return ChatResponse(
        id="error",
        choices=[Choice(message=ChatMessage(role="assistant", content=text))],
    )


def _rate_limited_response(parsed) -> ChatResponse:
    """
    Turn a stated DeepSeek refusal into assistant text the user can act on.

    `id="error"` marks it as not-a-real-turn so the caller does not chain
    parent_message_id onto it, and does not treat it as an empty reply to retry.
    """
    if parsed.finish_reason == "rate_limit_reached":
        text = ("[DeepSeek rate limit] " + (parsed.error or "Messages too frequent.") +
                " Wait a moment and send again — the conversation is preserved.")
    else:
        text = f"[DeepSeek error] {parsed.error}"
    return ChatResponse(
        id="error",
        message_id=None,
        choices=[Choice(message=ChatMessage(role="assistant", content=text))],
    )


def _biz_error(chunk: bytes) -> Optional[str]:
    """Describe a DeepSeek JSON error body, or None when the chunk is an SSE stream."""
    if not chunk:
        return None
    try:
        obj = json.loads(chunk.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None  # SSE — not an error body
    if not isinstance(obj, dict):
        return None
    if obj.get("code") or obj.get("msg"):
        return f"{obj.get('code')}: {obj.get('msg')}"
    return None


def _chain(first: bytes, rest):
    """Re-attach the peeked first chunk ahead of the remaining stream."""
    if first:
        yield first
    for c in rest:
        yield c


class DeepSeekClient:
    """
    Thin client over chat.deepseek.com's `/api/v0/chat/completion`.

    Maintains a single DeepSeek chat session and chains `parent_message_id` so the
    server keeps (and caches) conversation context across turns. Callers that manage
    their own multi-session mapping should pass `chat_session_id`/`parent_message_id`
    explicitly and read `.message_id` off the response to chain the next turn.
    """

    def __init__(self, session: PersistentSession = None):
        self.session = session or PersistentSession()
        self._session_id = None
        self._parent_message_id = None

    def reset(self) -> None:
        """Forget the current DeepSeek session so the next chat() starts a fresh one."""
        self._session_id = None
        self._parent_message_id = None

    def create_session(self) -> str:
        """Create a fresh DeepSeek chat session and return its id."""
        return self.session.create_session()

    def _build_payload(self, message, chat_session_id, parent_message_id, thinking_enabled,
                       search_enabled, ref_file_ids, model_type, kwargs):
        """Resolve session/parent and assemble the completion payload. Shared by chat paths."""
        # Resolve the session id: explicit arg > instance state > create new.
        session_id = chat_session_id or self._session_id
        if not session_id:
            session_id = self._session_id = self.session.create_session()

        # Resolve parent: explicit arg wins (including explicit None for a fresh root
        # is expressed by passing chat_session_id with parent_message_id omitted).
        parent_id = parent_message_id if parent_message_id is not None else self._parent_message_id

        # Files require search OFF (DeepSeek rejects file refs with search on).
        if ref_file_ids:
            search_enabled = False

        payload = {
            "chat_session_id": session_id,
            "parent_message_id": parent_id,
            "model_type": model_type,
            "prompt": message,
            "ref_file_ids": ref_file_ids or [],
            "thinking_enabled": thinking_enabled,
            "search_enabled": search_enabled,
            "action": None,
            "preempt": False,
        }
        payload.update(kwargs)

        logger.info("chat request (session=%s parent=%s len=%d model=%s files=%d)",
                    session_id, parent_id, len(message), model_type, len(ref_file_ids or []))
        return payload, session_id

    def chat_stream(
        self,
        message: str,
        chat_session_id: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        ref_file_ids: Optional[list] = None,
        model_type: str = "default",
        extra_headers: Optional[dict] = None,
        should_stop: Optional[Callable[[str], bool]] = None,
        **kwargs,
    ) -> Iterator[tuple]:
        """
        Stream a completion INCREMENTALLY.

        Yields ("delta", text) for each newly produced piece of answer text as DeepSeek
        writes it, then a final ("done", ChatResponse) carrying the complete content and the
        message_id needed to chain the next turn. On failure yields ("done", <error resp>).

        `should_stop(full_text_so_far)` is polled after each delta; returning True stops
        reading the upstream body early. The proxy uses it to abandon the rest of DeepSeek's
        output once a complete tool call has been produced — the remaining tokens can only be
        the model hallucinating the tool's result, which must never reach the client.
        """
        payload, session_id = self._build_payload(
            message, chat_session_id, parent_message_id, thinking_enabled,
            search_enabled, ref_file_ids, model_type, kwargs)

        post_kwargs = {"json": payload}
        if extra_headers:
            post_kwargs["headers"] = extra_headers

        try:
            resp, first, chunks = self.session.stream_chat(
                "https://chat.deepseek.com/api/v0/chat/completion", **post_kwargs)
        except Exception as e:
            logger.exception("stream_chat failed")
            yield ("done", _error_response(f"[proxy error] {e}"))
            return

        if resp.status_code != 200:
            body = (first or b"").decode("utf-8", "replace")[:500]
            logger.error("non-200 (%d): %s", resp.status_code, body)
            resp.close()
            yield ("done", _error_response(
                f"[proxy error] DeepSeek returned {resp.status_code}"))
            return

        # A JSON (non-SSE) first chunk after the retries in stream_chat is a real error.
        biz = _biz_error(first)
        if biz:
            logger.error("chat error body: %s", biz)
            resp.close()
            yield ("done", _error_response(f"[proxy error] {biz}"))
            return

        acc = StreamAccumulator()
        emitted = 0
        parsed = None
        stopped = False
        raw_head = b""
        try:
            for chunk in _chain(first, chunks):
                if not chunk:
                    continue
                if len(raw_head) < 600:
                    raw_head += chunk[:600]
                parsed = acc.feed(chunk.decode("utf-8", "replace"))
                if len(parsed.content) > emitted:
                    delta = parsed.content[emitted:]
                    emitted = len(parsed.content)
                    yield ("delta", delta)
                if should_stop is not None and should_stop(parsed.content):
                    logger.info("stopping upstream read early (tool call complete)")
                    stopped = True
                    break
                if parsed.finished or parsed.error:
                    break
        except Exception as e:
            logger.warning("stream read interrupted: %s", e)
        finally:
            try:
                resp.close()
            except Exception:
                pass

        if not stopped:
            parsed = acc.finish()
            if len(parsed.content) > emitted:
                yield ("delta", parsed.content[emitted:])
        parsed = parsed or acc.finish()

        if parsed.error:
            logger.error("stream error: %s (finish_reason=%s)",
                         parsed.error, parsed.finish_reason)
        if not parsed.content and not parsed.thinking and not parsed.error:
            # Closed having produced nothing, with no stated reason. Log the raw head so the
            # cause is diagnosable rather than guessed at.
            logger.warning("empty streamed response (msg_id=%s) raw head: %r",
                           parsed.message_id, raw_head[:400])

        if parsed.message_id and chat_session_id is None:
            self._parent_message_id = parsed.message_id

        logger.info("chat stream done (msg_id=%s content_len=%d thinking_len=%d stopped=%s)",
                    parsed.message_id, len(parsed.content), len(parsed.thinking), stopped)

        # A stated refusal (notably rate limiting) must reach the user as text. Retrying it
        # would hit the same limit, and returning silence makes the agent stall on an empty
        # turn — so report the reason DeepSeek gave and let the user decide to wait.
        if parsed.error and not parsed.content:
            yield ("done", _rate_limited_response(parsed))
            return

        yield ("done", ChatResponse(
            id=str(parsed.message_id or uuid.uuid4()),
            message_id=parsed.message_id,
            choices=[Choice(message=ChatMessage(role="assistant", content=parsed.content))],
        ))

    def chat(
        self,
        message: str,
        chat_session_id: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        thinking_enabled: bool = False,
        search_enabled: bool = False,
        ref_file_ids: Optional[list] = None,
        model_type: str = "default",
        extra_headers: Optional[dict] = None,
        **kwargs,
    ) -> ChatResponse:
        payload, session_id = self._build_payload(
            message, chat_session_id, parent_message_id, thinking_enabled,
            search_enabled, ref_file_ids, model_type, kwargs)

        post_kwargs = {"json": payload}
        if extra_headers:
            post_kwargs["headers"] = extra_headers  # e.g. x-hif-leim/x-hif-dliq for vision
        resp = self.session.post(
            "https://chat.deepseek.com/api/v0/chat/completion",
            **post_kwargs,
        )

        if resp.status_code != 200:
            logger.error("non-200 (%d): %s", resp.status_code, resp.text[:500])
            return ChatResponse(
                id="error",
                choices=[Choice(message=ChatMessage(role="assistant",
                                                    content=f"[proxy error] DeepSeek returned {resp.status_code}"))],
            )

        # A biz_code 26 means the parent_message_id is stale — reset once and retry.
        # NB: use `(head.get("data") or {})` — `.get("data", {})` returns None when the
        # JSON is literally {"data": null}, and None.get(...) would crash.
        try:
            head = resp.json()
            if isinstance(head, dict) and (head.get("data") or {}).get("biz_code") == 26:
                logger.warning("stale message id (biz_code 26) — resetting session and retrying")
                self.reset()
                return self.chat(message, thinking_enabled=thinking_enabled,
                                 search_enabled=search_enabled, **kwargs)
        except (json.JSONDecodeError, ValueError):
            pass  # SSE body isn't a single JSON object — expected on success.

        parsed = parse_stream(resp.text)

        if parsed.error:
            logger.error("stream error: %s", parsed.error)
        if not parsed.content and not parsed.thinking:
            logger.warning("empty response; raw SSE head: %s", resp.text[:800])

        # Chain the next turn only when we own the session state.
        if parsed.message_id and chat_session_id is None:
            self._parent_message_id = parsed.message_id

        logger.info("chat response (msg_id=%s content_len=%d thinking_len=%d)",
                    parsed.message_id, len(parsed.content), len(parsed.thinking))

        return ChatResponse(
            id=str(parsed.message_id or uuid.uuid4()),
            message_id=parsed.message_id,  # native type for parent_message_id chaining
            choices=[Choice(message=ChatMessage(role="assistant", content=parsed.content))],
        )
