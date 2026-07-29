"""
Pre-solved Proof-of-Work token pool.

DeepSeek binds each PoW to a target path and an expiry (~5 min), and solving one takes 2-4
seconds of browser work that would otherwise block the request. A background refiller keeps
a few valid tokens ready so most chat requests pick one up instantly.

This is BEST EFFORT by design: a pooled token can still be rejected if it went stale in
flight, so the caller must handle rejection by re-solving fresh (see Transport). A bad
pooled token therefore costs one re-solve, never a failed request.
"""
import base64
import json
import logging
import threading
import time
from collections import deque
from typing import Optional

logger = logging.getLogger(__name__)


def _pow_expire_at_ms(pow_token: str) -> Optional[int]:
    """Read `expire_at` (epoch ms) out of a base64-encoded PoW solution, if present."""
    try:
        raw = base64.b64decode(pow_token)
        obj = json.loads(raw)
        # The solution echoes the challenge fields, incl. expire_at (camel or snake).
        return obj.get("expire_at") or obj.get("expireAt")
    except Exception:
        return None


class PoWPool:
    """
    A small pool of pre-solved, unexpired PoW tokens.

    DeepSeek's PoW is bound to the target path (/api/v0/chat/completion) and carries an
    expiry (~5 min). Solving takes 2-4s and blocks the request. A background refiller keeps
    a few valid tokens ready so most chat requests grab one instantly. `solve_fn` performs
    one solve (returns a base64 token); it MUST be called under the caller's browser lock —
    the pool takes `lock` and holds it only for the solve itself.

    This is a BEST-EFFORT optimization: a pooled token can occasionally be rejected
    (INVALID_POW_RESPONSE) if it went stale. The caller must handle that by re-solving
    fresh (see _chat_request's rejection retry), so a bad pool token costs one re-solve,
    never a failed request. The generous safety margin minimizes how often that happens.
    """

    def __init__(self, solve_fn, lock: threading.Lock, target_size: int = 3,
                 safety_margin_s: float = 90.0):
        self._solve_fn = solve_fn
        self._lock = lock                     # the shared browser lock (_chat_lock)
        self._target = target_size
        self._margin = safety_margin_s
        self._pool = deque()                  # (token, expire_at_ms)
        self._pool_lock = threading.Lock()
        self._refill_event = threading.Event()
        self._stop = False
        self._thread = threading.Thread(target=self._refiller, daemon=True)
        self._thread.start()

    def _valid(self, entry) -> bool:
        _tok, exp = entry
        if exp is None:
            return True  # unknown expiry — assume usable (real solves carry it)
        return (exp / 1000.0) - time.time() > self._margin

    def take(self) -> Optional[str]:
        """Return a ready valid token instantly, or None if the pool is empty."""
        with self._pool_lock:
            while self._pool:
                entry = self._pool.popleft()
                if self._valid(entry):
                    # Nudge the refiller to top back up.
                    self._refill_event.set()
                    return entry[0]
            # Pool empty — signal a refill and let the caller solve inline this time.
            self._refill_event.set()
            return None

    def put(self, token: str) -> None:
        if not token:
            return
        with self._pool_lock:
            self._pool.append((token, _pow_expire_at_ms(token)))

    def count_valid(self) -> int:
        """Number of pooled tokens still safely in date (drops expired while counting)."""
        with self._pool_lock:
            self._pool = deque(e for e in self._pool if self._valid(e))
            return len(self._pool)

    # Retained as an alias: existing callers/tests reference the private spelling.
    _count_valid = count_valid

    def _refiller(self):
        first = True
        while not self._stop:
            # Fill immediately on startup; thereafter wait for a nudge or idle interval.
            if not first:
                self._refill_event.wait(timeout=20.0)
                self._refill_event.clear()
            first = False
            try:
                while not self._stop and self._count_valid() < self._target:
                    # Solve one token under the browser lock (competes politely with live
                    # requests — they hold the lock only briefly per solve).
                    with self._lock:
                        token = self._solve_fn()
                    if token:
                        self.put(token)
                    else:
                        break
            except Exception as e:
                logger.debug("PoW pool refill error: %s", e)
                time.sleep(2.0)

    def stop(self):
        self._stop = True
        self._refill_event.set()

