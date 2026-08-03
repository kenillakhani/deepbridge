"""
ProxyService — the proxy's dependencies, owned by an object instead of module globals.

Why this exists: the proxy used to keep its tracker, DeepSeek client and counters as
module-level globals in scripts/proxy_server.py. That had three concrete costs:

  1. Importing the module opened SQLite and loaded every stored conversation, so any
     importer (a CLI, a test, a second process) paid that cost and took a file lock.
  2. Nothing could be built independently, so tests had to reach in and reassign
     internals (`proxy._tracker = ...`, `proxy._client = ...`) — 24 such mutations.
  3. Two configurations could not coexist in one process.

Everything the request path needs now hangs off a ProxyService instance that is created
explicitly and passed to `create_app`. Construction is cheap and side-effect-free except
for opening the store, which is the service's stated job; the DeepSeek client (which
launches a browser) stays lazy so importing and unit-testing never start Chromium.
"""
import logging
import threading
from collections import Counter
from typing import Any, Dict, Optional

from src.proxy.conversation import ConversationTracker
from src.proxy.store import ConversationStore
from src.deepbridge.core.debug import DebugDumper

logger = logging.getLogger(__name__)


class ProxyService:
    """
    Holds the long-lived collaborators for one proxy instance.

    `client_factory` is injected so tests can supply a fake DeepSeek client without
    monkey-patching a module, and so the real one (which starts a browser) is only built
    when a request actually needs it.
    """

    def __init__(
        self,
        tracker: ConversationTracker,
        client_factory=None,
        started_at: Optional[float] = None,
        debug: Optional["DebugDumper"] = None,
    ):
        import time

        self.tracker = tracker
        self.metrics: Counter = Counter()
        self.started_at = started_at if started_at is not None else time.time()
        # Always present so callers can dump unconditionally; disabled unless DEEPSEEK_DEBUG.
        self.debug = debug if debug is not None else DebugDumper("", enabled=False)

        self._client = None
        self._client_lock = threading.Lock()
        self._client_factory = client_factory or _default_client_factory
        self._closed = False

    # -- DeepSeek client ---------------------------------------------------

    @property
    def client_ready(self) -> bool:
        """True once the DeepSeek client (and its browser session) exists."""
        return self._client is not None

    def session_is_live(self) -> bool:
        """
        Whether the browser session can actually serve a request right now.

        `client_ready` only says the client OBJECT exists. The Chromium page behind it can die
        — crash, be closed by hand, or be torn down by something else driving the same profile
        — and nothing noticed: /health kept answering 200 while every real request failed with
        "Target page closed". This is the difference between "constructed" and "usable".

        A client that cannot be asked (a fake in tests, or a transport without the probe) is
        treated as live: the alternative is reporting a browser problem for a proxy that has no
        browser, which would be a worse lie than the one this fixes.
        """
        if self._client is None:
            return False
        probe = getattr(getattr(self._client, "session", None), "page_is_alive", None)
        if not callable(probe):
            return True
        try:
            return bool(probe())
        except Exception as e:
            logger.debug("liveness probe failed: %s", e)
            return False

    def get_client(self):
        """
        Return the DeepSeek client, building it on first use.

        Built under a lock because concurrent requests would otherwise each launch a
        browser. Kept lazy so importing the package — or running the offline test suite —
        never starts Chromium.
        """
        with self._client_lock:
            if self._client is None:
                self._client = self._client_factory()
                logger.info("DeepSeek client initialized")
            return self._client

    def set_client(self, client) -> None:
        """Install a client directly. Used by tests and by the startup warm-up."""
        with self._client_lock:
            self._client = client

    # -- observability -----------------------------------------------------

    def count(self, name: str, n: int = 1) -> None:
        self.metrics[name] += n

    def health(self) -> Dict[str, Any]:
        """
        Health/readiness snapshot.

        Reports `ready=False` until the browser session is up, so a supervisor can tell
        "starting" from "serving" — a flat 200 made a not-yet-logged-in proxy look healthy
        and the first real request then paid the whole login cost or failed.
        """
        import time

        exists = self.client_ready
        # Probed only once the client exists: before that there is nothing to ask, and
        # "starting" is already the right answer.
        live = self.session_is_live() if exists else False
        ready = exists and live

        if not exists:
            status = "starting"
        elif not live:
            # Distinct from "starting" on purpose. Both are 503, but they need opposite
            # responses: starting resolves itself, a dead session needs a restart. Collapsing
            # them would leave an operator waiting for a recovery that cannot happen.
            status = "degraded"
        else:
            status = "ok"

        info: Dict[str, Any] = {
            "status": status,
            "client_ready": ready,
            # Reported separately so the two failure modes are distinguishable in a log or a
            # dashboard, not just in the status string.
            "client_exists": exists,
            "session_live": live,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "requests": dict(self.metrics),
        }
        # Conversation count does not depend on the browser being up, so report it either
        # way; only the PoW pool needs a live client.
        try:
            info["tracked_conversations"] = self.tracker.size()
        except Exception as e:                      # never let /health raise
            logger.debug("conversation count unavailable: %s", e)
        if ready:
            try:
                pool = getattr(self._client.session, "_pow_pool", None)
                if pool is not None:
                    info["pow_pool_ready"] = pool.count_valid()
            except Exception as e:
                logger.debug("pow pool detail unavailable: %s", e)
        return info

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        """
        Release the browser session and the durable store. Idempotent.

        Closing the browser matters: Playwright objects are bound to the thread that made
        them, and skipping this left the Chromium process running after every restart,
        holding memory and the shared profile lock.
        """
        if self._closed:
            return
        self._closed = True
        with self._client_lock:
            client, self._client = self._client, None
        if client is not None:
            try:
                client.session.close()
                logger.info("browser session closed")
            except Exception as e:
                logger.warning("error closing browser session: %s", e)
        try:
            self.tracker.close()
        except Exception as e:
            logger.warning("error closing conversation store: %s", e)


def _default_client_factory():
    """Import lazily: importing DeepSeekClient pulls in curl_cffi and Playwright."""
    from src.api.client import DeepSeekClient
    return DeepSeekClient()


def build_service(db_path: str, settings=None, client_factory=None,
                  debug_dir: Optional[str] = None) -> ProxyService:
    """
    Construct a ProxyService from settings — the one place production wiring happens.

    Kept separate from ProxyService.__init__ so tests can build a service with a temp-file
    store and a fake client without going through settings at all.
    """
    import os

    if settings is None:
        from config.settings import settings as _s
        settings = _s
    tracker = ConversationTracker(
        ttl=settings.CONVERSATION_TTL_SECONDS,
        max_conversations=settings.MAX_CONVERSATIONS,
        store=ConversationStore(db_path),
    )
    dumper = DebugDumper(
        debug_dir or os.path.join(os.path.dirname(db_path), "debug"),
        keep=settings.DEBUG_KEEP_FILES,
        enabled=bool(os.getenv("DEEPSEEK_DEBUG")),
    )
    return ProxyService(tracker=tracker, client_factory=client_factory, debug=dumper)
