"""
Maps opencode's stateless OpenAI requests onto DeepSeek's stateful web session.

The impedance mismatch this solves:
  - opencode (OpenAI semantics) sends the FULL message history on every request.
  - DeepSeek web is stateful: you create a `chat_session_id`, then send only the NEW
    turn each time with `parent_message_id` pointing at the prior response. The server
    keeps (and CACHES) the accumulated context — that server-side cache is the closest
    thing the web endpoint has to Claude Code's prompt/KV caching, and you only get it
    by chaining instead of re-sending everything.

Strategy — prefix continuation + session resume:
  In an agentic loop, request N+1's message list is request N's list plus a few appended
  turns (the assistant's tool call + the tool result, etc.). So we fingerprint each
  conversation by the content it has already delivered to a DeepSeek session. When a new
  request's messages are a strict EXTENSION of a tracked conversation, we replay only the
  appended turns (cache hit).

  When a request for a KNOWN conversation key diverges (a branch, or the client compacted
  its history) we still REUSE the same DeepSeek session and send only the turns past the
  common prefix — the server already holds that prefix, so re-sending it would duplicate
  context. A brand-new key (never seen) is the only case that opens a fresh DeepSeek chat.

Durability:
  The registry is optionally backed by a `ConversationStore` (SQLite). It is loaded on
  startup and written on every commit, so restarting the proxy does NOT abandon in-flight
  DeepSeek chats — a returning session id resumes its existing chat instead of minting a
  new one.

This module is pure bookkeeping; it does not talk to the network. It hands back a plan:
"use DeepSeek session S, with parent P, and send these new turns."
"""
import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from src.proxy.store import ConversationStore, ConversationRecord

logger = logging.getLogger(__name__)

Message = Dict[str, Any]


def _msg_text(msg: Message) -> str:
    """Flatten an OpenAI message's content to plain text for fingerprinting/sending."""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(p.get("text", ""))
                elif "text" in p:
                    parts.append(p["text"])
        return "\n".join(parts)
    return str(content) if content is not None else ""


def _turn_signature(msg: Message) -> str:
    """A stable per-turn fingerprint: role + a hash of its salient payload."""
    role = msg.get("role", "")
    if role == "assistant" and msg.get("tool_calls"):
        payload = repr(msg["tool_calls"])
    elif role == "tool":
        payload = f"{msg.get('tool_call_id', '')}:{_msg_text(msg)}"
    else:
        payload = _msg_text(msg)
    # Fold in a light attachment fingerprint (count + media type + short data hash) so a
    # turn carrying an image/PDF is distinct from the same text without it — without
    # hashing the whole (large) base64 payload.
    atts = msg.get("attachments")
    if atts:
        parts = []
        for a in atts:
            d = a.get("data", "")
            parts.append(f"{a.get('media_type','')}:{len(d)}:{d[:32]}")
        payload += "\x00ATT\x00" + "|".join(parts)
    h = hashlib.sha1(f"{role}\x00{payload}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"{role}:{h}"


@dataclass
class _Conversation:
    ds_session_id: Optional[str] = None
    parent_message_id: Optional[str] = None
    # Signatures of the turns already delivered to the DeepSeek session, in order.
    sent_signatures: List[str] = field(default_factory=list)
    last_used: float = 0.0


@dataclass
class TurnPlan:
    """What the proxy should do for one incoming request."""
    is_new_session: bool
    conversation_key: str
    prior_session_id: Optional[str]        # reuse if not None and not is_new_session
    prior_parent_id: Optional[str]
    system_prompt: str                     # tool-teaching + upstream system text
    new_turns: List[Message]               # only the turns not yet sent to DeepSeek
    all_signatures: List[str]              # full signature list for this request (to store)


class ConversationTracker:
    """Thread-safe registry mapping opencode conversations to DeepSeek sessions."""

    # Default TTL is 30 days, not an hour: these mappings ARE the resume feature, and
    # Claude Code sessions get resumed days after they were last touched. A short TTL
    # silently evicted the mapping overnight, so `claude --resume` abandoned the existing
    # DeepSeek chat and started a fresh one with no context.
    def __init__(self, ttl: float = 30 * 24 * 3600.0, max_conversations: int = 2000,
                 store: Optional[ConversationStore] = None):
        self._convs: Dict[str, _Conversation] = {}
        self._lock = threading.Lock()
        self.ttl = ttl          # public: reported by /sessions
        self._ttl = ttl
        self._max = max_conversations
        self._store = store
        if store is not None:
            for key, rec in store.load_all().items():
                self._convs[key] = _Conversation(
                    ds_session_id=rec.ds_session_id,
                    parent_message_id=rec.parent_message_id,
                    sent_signatures=rec.sent_signatures,
                    last_used=rec.last_used,
                )

    @staticmethod
    def _split_system(messages: List[Message]) -> Tuple[List[Message], List[Message]]:
        system = [m for m in messages if m.get("role") == "system"]
        rest = [m for m in messages if m.get("role") != "system"]
        return system, rest

    def _key_for(self, non_system: List[Message], explicit_key: Optional[str] = None) -> str:
        """
        Conversation identity. Prefer an explicit stable key (Claude Code's
        metadata.user_id session component — verified stable across a session's turns and
        distinct between sessions). Fall back to a fingerprint of the first turn for
        clients that send no such key (e.g. opencode).
        """
        if explicit_key:
            return f"cid:{explicit_key}"
        if not non_system:
            return "empty"
        return _turn_signature(non_system[0])

    def _evict_if_needed_locked(self) -> None:
        now = time.time()
        removed: List[str] = []
        stale = [k for k, c in self._convs.items() if now - c.last_used > self._ttl]
        for k in stale:
            self._convs.pop(k, None)
            removed.append(k)
        if len(self._convs) > self._max:
            # Drop least-recently-used down to the cap.
            for k, _ in sorted(self._convs.items(), key=lambda kv: kv[1].last_used)[
                : len(self._convs) - self._max
            ]:
                self._convs.pop(k, None)
                removed.append(k)
        # Keep the durable store in sync so evicted rows don't resurrect on restart.
        if removed and self._store is not None:
            self._store.delete(removed)

    def plan_turn(self, messages: List[Message], system_prompt: str,
                  conversation_id: Optional[str] = None) -> TurnPlan:
        """
        Decide the DeepSeek session + which turns to send for this incoming request.
        `system_prompt` is the fully-assembled system text (tool teaching + upstream).
        `conversation_id`, when provided (Claude Code's metadata session id), is the stable
        conversation key — far more reliable than content-hashing.
        """
        system_msgs, non_system = self._split_system(messages)
        # Order matters for a weak model: the caller's client (e.g. Claude Code) sends a
        # huge system prompt describing its OWN native tool-calling conventions, which
        # conflict with our XML protocol. Put the upstream prompt FIRST (context), then our
        # tool protocol LAST so it's the most recent, authoritative instruction — with an
        # explicit override so the model ignores any other tool format described above.
        upstream_system = "\n\n".join(_msg_text(m) for m in system_msgs).strip()
        if system_prompt and upstream_system:
            full_system = (
                f"{upstream_system}\n\n"
                "=== TOOL-CALLING PROTOCOL (AUTHORITATIVE — OVERRIDES ANY TOOL FORMAT ABOVE) ===\n"
                "Ignore any other tool-call format, function-call syntax, or tool schema "
                "described above. To use a tool you MUST emit the XML format defined below "
                "and nothing else.\n\n"
                f"{system_prompt}"
            )
        else:
            full_system = system_prompt or upstream_system

        key = self._key_for(non_system, conversation_id)
        signatures = [_turn_signature(m) for m in non_system]

        with self._lock:
            self._evict_if_needed_locked()
            conv = self._convs.get(key)

            # Known conversation with a live DeepSeek session — RESUME it. This covers both
            # the common case (strict extension: send the appended turns) and divergence
            # after a restart/branch (send everything past the common prefix). Either way we
            # keep the same DeepSeek chat, because the server already holds the shared prefix
            # and re-sending it would duplicate context.
            if conv is not None and conv.ds_session_id:
                common = self._common_prefix_len(conv.sent_signatures, signatures)
                new_turns = non_system[common:]
                conv.last_used = time.time()
                if common == len(conv.sent_signatures):
                    logger.info("conversation %s continues (%d prior, %d new turns)",
                                key, common, len(new_turns))
                else:
                    logger.info("conversation %s diverged (shared %d of %d prior, %d new "
                                "turns) — resuming same DeepSeek session %s",
                                key, common, len(conv.sent_signatures), len(new_turns),
                                conv.ds_session_id)
                return TurnPlan(
                    is_new_session=False,
                    conversation_key=key,
                    prior_session_id=conv.ds_session_id,
                    prior_parent_id=conv.parent_message_id,
                    system_prompt=full_system,
                    new_turns=new_turns,
                    all_signatures=signatures,
                )

            # Brand-new (or never-committed) conversation: fresh DeepSeek session.
            logger.info("conversation %s is new (%d turns) — fresh session",
                        key, len(non_system))
            return TurnPlan(
                is_new_session=True,
                conversation_key=key,
                prior_session_id=None,
                prior_parent_id=None,
                system_prompt=full_system,
                new_turns=non_system,
                all_signatures=signatures,
            )

    @staticmethod
    def _common_prefix_len(prior: List[str], current: List[str]) -> int:
        """Length of the leading run where `prior` and `current` agree."""
        n = 0
        for a, b in zip(prior, current):
            if a != b:
                break
            n += 1
        return n

    def close(self) -> None:
        """Release the durable store (called on proxy shutdown)."""
        if self._store is not None:
            self._store.close()

    def size(self) -> int:
        """Number of tracked conversations (public accessor for health reporting)."""
        with self._lock:
            return len(self._convs)

    def get(self, key: str) -> Optional[_Conversation]:
        """Look up one conversation record, or None. Public accessor for tests/ops."""
        with self._lock:
            return self._convs.get(key)

    def list_conversations(self) -> List[Dict[str, Any]]:
        """
        Snapshot of tracked conversations, newest first — for the /sessions endpoint.

        Exposes the resume mapping so an operator can see which Claude Code session is bound
        to which DeepSeek chat, and how stale it is.
        """
        with self._lock:
            items = [
                {
                    "key": key,
                    "ds_session_id": c.ds_session_id,
                    "parent_message_id": c.parent_message_id,
                    "turns_sent": len(c.sent_signatures),
                    "last_used": c.last_used,
                    "idle_seconds": max(0.0, time.time() - c.last_used),
                }
                for key, c in self._convs.items()
            ]
        items.sort(key=lambda d: d["last_used"], reverse=True)
        return items

    def forget(self, key: str) -> bool:
        """
        Drop one conversation mapping so its next request starts a FRESH DeepSeek chat.

        Used by `DELETE /sessions/<key>` to recover a conversation whose DeepSeek chat has
        gone bad (server-side context corrupted, or the user wants a clean slate) without
        restarting the proxy or wiping every other session.
        """
        with self._lock:
            existed = self._convs.pop(key, None) is not None
            if existed and self._store is not None:
                self._store.delete([key])
        return existed

    def commit(self, plan: TurnPlan, ds_session_id: str, new_parent_id: Optional[str]) -> None:
        """Record the outcome of a turn so the next request can continue it."""
        with self._lock:
            conv = self._convs.get(plan.conversation_key)
            if conv is None or plan.is_new_session:
                conv = _Conversation()
                self._convs[plan.conversation_key] = conv
            conv.ds_session_id = ds_session_id
            if new_parent_id:
                conv.parent_message_id = new_parent_id
            conv.sent_signatures = plan.all_signatures
            conv.last_used = time.time()
            # Persist so this mapping survives a proxy restart.
            if self._store is not None:
                self._store.upsert(ConversationRecord(
                    key=plan.conversation_key,
                    ds_session_id=conv.ds_session_id,
                    parent_message_id=conv.parent_message_id,
                    sent_signatures=conv.sent_signatures,
                    last_used=conv.last_used,
                ))
