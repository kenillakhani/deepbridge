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


# DeepSeek's "parent_message_id is stale" code. The turn cannot succeed against the parent
# we sent, but it CAN succeed on a fresh session — so this is recoverable, not an error to
# report. Both chat paths retry once on it.
_STALE_PARENT_BIZ_CODE = 26

# Shown when a stale parent survives the one retry — rare, but it must not surface as an
# empty reply. Says what happened and what to do, without leaking a bare biz code.
_STALE_UNRECOVERABLE = (
    "[DeepSeek session error] DeepSeek no longer recognizes this conversation, and "
    "starting a fresh one did not help. Send your message again to begin a new "
    "conversation — earlier context will be lost."
)


def _http_error_text(status: int) -> str:
    """
    A user-actionable message for a non-200 from DeepSeek.

    A bare "DeepSeek returned 401" tells the user nothing they can act on, and these arrive
    in the middle of a coding session where the cause (an expired web login) is not obvious.
    Only the codes this proxy actually provokes get specific advice; anything else keeps the
    number, which is still the most useful thing to report.
    """
    if status in (401, 403):
        return ("[DeepSeek auth error] Your DeepSeek web session is no longer valid "
                "(HTTP %d). Run `deepbridge setup` to log in again, then retry." % status)
    if status == 429:
        return ("[DeepSeek rate limit] DeepSeek is throttling requests (HTTP 429). "
                "Wait a moment and send again — the conversation is preserved.")
    if status in (502, 503, 504):
        return ("[DeepSeek unavailable] DeepSeek returned HTTP %d. This is usually "
                "temporary — retry in a few seconds." % status)
    return f"[proxy error] DeepSeek returned {status}"


def _biz_code(chunk_or_obj) -> Optional[int]:
    """
    The `data.biz_code` from a DeepSeek JSON error body, or None.

    Accepts either a raw chunk (streaming path, which peeks the first bytes) or an
    already-decoded dict (buffered path), so both paths classify a stale parent identically
    instead of one recovering and the other reporting an error to the user.
    """
    obj = chunk_or_obj
    if isinstance(obj, (bytes, bytearray)):
        if not obj:
            return None
        try:
            obj = json.loads(bytes(obj).decode("utf-8", "replace"))
        except (ValueError, UnicodeDecodeError):
            return None  # SSE — not an error body
    if not isinstance(obj, dict):
        return None
    code = (obj.get("data") or {}).get("biz_code")
    if isinstance(code, bool):
        return None  # `True` is an int in Python; not a code
    return code if isinstance(code, int) else None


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
        # (rejected_session_id, replacement_session_id) from the stale-parent retry, or None.
        # Read via `rerouted_from` by callers that maintain their own session mapping.
        self._reroute = None

    def reset(self) -> None:
        """Forget the current DeepSeek session so the next chat() starts a fresh one."""
        self._session_id = None
        self._parent_message_id = None

    def rerouted_from(self, session_id: Optional[str]) -> Optional[str]:
        """
        The session this client moved to after `session_id` was rejected, else None.

        Only the stale-parent retry records a reroute. A caller that tracks its own sessions
        must consult this after each turn: it passed `chat_session_id` explicitly, so it
        would otherwise persist the session DeepSeek just rejected and chain every later turn
        onto the same dead reference — losing the server-side context the mapping exists to
        keep.

        Keyed on the session that was rejected rather than exposing a bare "last reroute",
        because one client instance is shared across the server's worker threads: a plain
        latch could be read by a concurrent turn that never had a stale parent, silently
        repointing an unrelated conversation at this turn's session.
        """
        pair = self._reroute
        if not pair:
            return None
        rejected, fresh = pair
        return fresh if rejected == session_id else None

    def _retry_on_stale(self, fn, message, rejected_session_id=None, **call_kwargs):
        """
        Re-run `fn` once after DeepSeek rejected our parent_message_id as stale.

        Opens a brand-new session and pins the retry to it with `parent_message_id=None`.
        Clearing instance state alone is not enough: callers that track their own sessions
        (the proxy always does) pass `chat_session_id` explicitly, and forwarding that would
        rebuild the very parent DeepSeek just rejected.

        `_is_retry=True` makes this strictly one attempt — a server that answered 26 twice
        would otherwise recurse until the stack ran out.
        """
        self.reset()
        try:
            fresh = self.create_session()
        except Exception as e:
            # Without a session there is nothing to retry into; report rather than raise, so
            # the caller yields assistant text instead of a 500.
            logger.warning("stale-parent retry could not open a new session: %s", e)
            return _error_response(
                "[proxy error] DeepSeek rejected the conversation state and a new "
                "session could not be started. Try again in a moment.")
        logger.warning("stale parent_message_id — retrying once on fresh session %s", fresh)
        self._session_id = fresh
        # Recorded against the session that was rejected, so only the caller whose session
        # this actually replaced will pick it up (see `rerouted_from`).
        self._reroute = (rejected_session_id, fresh)
        return fn(message, chat_session_id=fresh, parent_message_id=None,
                  _is_retry=True, **call_kwargs)

    def _retry_on_stale_stream(self, message, **call_kwargs) -> Iterator[tuple]:
        """
        Generator form of `_retry_on_stale` for the streaming path.

        `_retry_on_stale` returns whatever `fn` returns, which for `chat_stream` is a
        generator — but the session-open failure branch returns a plain ChatResponse. Wrapping
        it here keeps the caller a single `yield from` instead of having to tell those two
        cases apart mid-stream.
        """
        out = self._retry_on_stale(self.chat_stream, message, **call_kwargs)
        if isinstance(out, ChatResponse):
            yield ("done", out)
            return
        yield from out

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
        _is_retry: bool = False,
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
            yield ("done", _error_response(_http_error_text(resp.status_code)))
            return

        # A stale parent is recoverable, and this is the path Claude Code actually uses.
        # Checked BEFORE _biz_error and independently of it: a 26 body may carry only
        # `data.biz_code` with no top-level code/msg, which _biz_error reports as None — so
        # gating this on _biz_error would leave the retry unreachable and the turn would fall
        # through to "empty response" instead of recovering.
        if _biz_code(first) == _STALE_PARENT_BIZ_CODE:
            resp.close()
            if not _is_retry:
                yield from self._retry_on_stale_stream(
                    message, rejected_session_id=session_id,
                    thinking_enabled=thinking_enabled, search_enabled=search_enabled,
                    ref_file_ids=ref_file_ids, model_type=model_type,
                    extra_headers=extra_headers, should_stop=should_stop, **kwargs)
                return
            # Stale again on a session we just created. Say so — falling through would parse
            # the JSON error body as an empty stream and hand the user a blank reply.
            logger.error("stale parent persisted after retry on a fresh session")
            yield ("done", _error_response(_STALE_UNRECOVERABLE))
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
            search_results=parsed.search_results,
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
        _is_retry: bool = False,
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
            return _error_response(_http_error_text(resp.status_code))

        # A stale parent_message_id is recoverable: the same prompt succeeds on a fresh
        # session. Retry once, from scratch.
        #
        # `_retry_on_stale` (not a bare recursive call) because three things must hold, and
        # the previous version got all three wrong: every argument has to be forwarded or an
        # attachment turn silently loses its files and vision headers; the retry must be
        # pinned to a NEW session rather than reusing the caller's explicit one, or it
        # rebuilds the identical stale parent and fails the same way; and it must not be able
        # to recurse.
        try:
            head = resp.json()
        except (json.JSONDecodeError, ValueError):
            head = None  # SSE body isn't a single JSON object — expected on success.
        if _biz_code(head) == _STALE_PARENT_BIZ_CODE:
            if not _is_retry:
                return self._retry_on_stale(
                    self.chat, message, rejected_session_id=session_id,
                    thinking_enabled=thinking_enabled, search_enabled=search_enabled,
                    ref_file_ids=ref_file_ids, model_type=model_type,
                    extra_headers=extra_headers, **kwargs)
            # Stale again on a fresh session — report instead of returning a blank reply.
            logger.error("stale parent persisted after retry on a fresh session")
            return _error_response(_STALE_UNRECOVERABLE)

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
            search_results=parsed.search_results,
        )
