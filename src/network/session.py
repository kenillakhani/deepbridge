"""
Backwards-compatible re-exports for the session layer.

This module used to hold the browser session, the PoW pool, and the HTTP transport in one
717-line file. They are now three focused modules:

    browser_session.py  — Playwright: login, auth token, chat-session creation, uploads
    pow_pool.py         — pre-solved Proof-of-Work token pool
    transport.py        — thread ownership + auth/PoW recovery + streaming reads

`PersistentSession` is re-exported here because it is the name the rest of the codebase (and
any external caller) already imports. Prefer importing from the specific module in new code.
"""
from src.network.browser_session import BROWSER_START_TIMEOUT, BrowserSession
from src.network.pow_pool import PoWPool, _pow_expire_at_ms
from src.network.transport import PersistentSession, _json_error_code

__all__ = [
    "BrowserSession",
    "BROWSER_START_TIMEOUT",
    "PoWPool",
    "PersistentSession",
    # Private helpers kept exported: the test suite exercises them directly.
    "_pow_expire_at_ms",
    "_json_error_code",
]
