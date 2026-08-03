"""
Transport: the thread-safe bridge between HTTP requests and the single browser session.

Two responsibilities that must not be separated:

  1. THREAD OWNERSHIP. Playwright objects belong to the thread that created them, so all
     browser work runs on one dedicated worker thread and callers submit closures to it.
     Each submission carries its OWN reply queue — a single shared result queue matched
     results to callers by arrival order, so any caller that stopped waiting (a timeout, a
     dropped request) left its result behind and every later caller then read the PREVIOUS
     caller's result, permanently off by one. With concurrent requests that meant
     `create_session()` could hand conversation A the DeepSeek session belonging to
     conversation B, cross-wiring two chats.

  2. AUTH + PoW RECOVERY. Chat requests go out over curl_cffi with Chrome TLS, carrying the
     browser's auth token and a PoW token. Both can expire, so a 401/403 refreshes the token
     from the live browser and retries, and a rejected PoW is re-solved fresh.

`stream_chat` is the streaming entry point. It must keep those retries working WITHOUT
buffering the body, which it does by peeking exactly one chunk: DeepSeek signals failures in
a small JSON body (content-type application/json) whereas success is an SSE stream, so one
chunk is enough to decide, and the peeked chunk is handed back so nothing is lost.
"""
import logging
import os
import queue
import threading
from typing import Dict, Optional

from src.network.browser_session import BrowserSession, BROWSER_START_TIMEOUT
from src.network.pow_pool import PoWPool

logger = logging.getLogger(__name__)

# How long the RECOVERY probe waits for the browser thread to answer before concluding the
# session is dead. Deliberately far longer than /health's 2s: a false negative here destroys
# a working browser and drops in-flight work, whereas waiting a few extra seconds costs only
# that. The browser thread can legitimately be busy for this long mid-solve or mid-upload.
RECOVERY_PROBE_TIMEOUT = float(os.getenv("RECOVERY_PROBE_TIMEOUT", "30"))


def _json_error_code(chunk: bytes) -> Optional[int]:
    """
    Read DeepSeek's `code` out of a first chunk that is a JSON error body, else None.

    A successful completion streams SSE (`data: {...}`) so json.loads fails immediately; a
    rejected PoW or bad request returns a small JSON object. This is how the streaming path
    keeps the retry semantics the buffered path had.
    """
    import json as _json

    if not chunk:
        return None
    try:
        obj = _json.loads(chunk.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(obj, dict):
        code = obj.get("code")
        return code if isinstance(code, int) else None
    return None


class PersistentSession:
    """Thread-safe session: all Playwright work runs on a single dedicated thread."""

    def __init__(self, impersonate: str = "chrome99", proxy: Optional[Dict] = None,
                 headless: Optional[bool] = None):
        from src.network.tls import create_tls_session
        self.tls_session = create_tls_session(impersonate)
        self.impersonate = impersonate
        self.proxy = proxy
        self._headless = headless
        self.browser_session = BrowserSession(headless=headless)
        self._worker_ready = threading.Event()
        self._work_q = queue.Queue()
        # Serializes browser RELAUNCH (see ensure_alive). Distinct from _chat_lock: a
        # relaunch must exclude other relaunches, but it must NOT be blocked behind an
        # in-flight chat request that is itself failing on the dead browser.
        self._restart_lock = threading.Lock()
        # Latched by close(); stops a late request from relaunching a browser during
        # shutdown (see close()).
        self._closed = False
        # Set when the browser thread fails to start, so callers get a clear error instead
        # of blocking forever waiting for a session that will never exist.
        self._start_error: Optional[BaseException] = None
        # Serializes a whole chat request's browser work (PoW solve / CDP intercept).
        # The CDP-intercept fallback NAVIGATES the shared page; if two chat requests
        # interleave, one navigation destroys the other's JS execution context
        # ("Execution context was destroyed, most likely because of a navigation").
        # Claude Code fires parallel requests (main loop + background calls), so the
        # browser-PoW phase must be atomic per request.
        self._chat_lock = threading.Lock()
        self._worker = threading.Thread(target=self._browser_worker, daemon=True)
        self._worker.start()
        # Bound the wait: a hung login/CAPTCHA used to block startup forever with no
        # diagnostic. The worker also sets this event on failure (see _browser_worker).
        if not self._worker_ready.wait(timeout=BROWSER_START_TIMEOUT):
            raise TimeoutError(
                f"browser session did not become ready within {BROWSER_START_TIMEOUT}s "
                "(login or anti-bot challenge may need attention in the browser window)")
        if self._start_error is not None:
            raise RuntimeError(f"browser session failed to start: {self._start_error}")
        self._sync_cookies()
        # Pre-solve PoW tokens in the background so most chat requests don't wait 2-4s.
        # The pool's solve runs the Worker solve on the browser thread, under _chat_lock.
        self._pow_pool = PoWPool(
            solve_fn=lambda: self._run(self.browser_session.solve_pow),
            lock=self._chat_lock,
        )

    def ensure_alive(self) -> bool:
        """
        Guarantee a usable browser page, relaunching Chromium if the old one is gone.

        The browser is a child process we do not supervise: it can exit for reasons entirely
        outside this code (a graceful shutdown triggered by the driver connection dropping,
        an external `pkill`, a user closing the window). Before this existed, the proxy kept
        serving with a dead page and every request failed with `TargetClosedError` FOREVER —
        the HTTP server was healthy, so nothing restarted it, and only a human noticed.

        Recovery, not diagnosis, is the point: whatever killed the browser, a fresh one
        restores service. The persistent profile means the relaunch reuses the existing login,
        so it costs a few seconds rather than a re-authentication.

        Returns True if the session is usable on return. Serialized by `_restart_lock` so
        concurrent requests trigger ONE relaunch, not one per caller.
        """
        if self._closed:
            return False
        if self.page_is_alive(timeout=RECOVERY_PROBE_TIMEOUT):
            return True
        with self._restart_lock:
            # Re-check inside the lock: while we waited, another caller may have already
            # rebuilt the session, and relaunching again would kill the browser it just made.
            # `_closed` is re-read here too — shutdown may have latched it while we waited.
            if self._closed:
                return False
            if self.page_is_alive(timeout=RECOVERY_PROBE_TIMEOUT):
                return True
            logger.warning("browser page is dead — relaunching Chromium")
            try:
                self._restart_browser()
            except Exception as e:
                logger.error("browser relaunch failed: %s", e)
                self._start_error = e
                return False
            self._start_error = None
            logger.info("browser session recovered")
            return True

    def _restart_browser(self):
        """
        Tear down the dead session and stand up a new one on a NEW worker thread.

        A new thread is required, not an optimization: Playwright objects are bound to the
        thread that created them, and the old worker is either dead or wedged on a driver
        connection that no longer answers. Reusing it would rebuild the browser onto a thread
        that cannot drive it.
        """
        # Stop the refiller first so it cannot solve against the session being replaced.
        try:
            self._pow_pool.stop()
        except Exception:
            pass

        # Best-effort teardown of the old session. It is already broken, so failure here is
        # expected and must not prevent the relaunch — but skipping it would leak the
        # Chromium process and its lock on the shared profile.
        old_worker, old_q = self._worker, self._work_q
        try:
            old_q.put((self.browser_session.stop, (), {}, queue.Queue(maxsize=1)))
            old_q.put((None, (), {}, queue.Queue(maxsize=1)))
            old_worker.join(timeout=10.0)
        except Exception as e:
            logger.debug("old browser teardown failed (expected if wedged): %s", e)
        if old_worker.is_alive():
            # A wedged Playwright thread cannot be killed from Python. It is a daemon, so it
            # dies with the process; the orphaned Chromium is reaped below.
            logger.warning("old browser thread did not exit — abandoning it")
        self._kill_orphaned_browser()

        # Fresh state: a new session object, queue, thread and readiness event.
        #
        # _start_error is cleared FIRST. It is sticky by design — `_run` refuses to submit
        # work while it is set — so a relaunch that inherited the previous attempt's error
        # would fail permanently: the new worker starts fine, but every call still reports
        # the OLD failure and each retry re-raises it. One bad login would then be
        # unrecoverable without a process restart, which is the very thing this fixes.
        self._start_error = None
        self.browser_session = BrowserSession(headless=self._headless)
        self._work_q = queue.Queue()
        self._worker_ready = threading.Event()
        self._worker = threading.Thread(target=self._browser_worker, daemon=True)
        self._worker.start()
        if not self._worker_ready.wait(timeout=BROWSER_START_TIMEOUT):
            raise TimeoutError(
                f"browser did not come back within {BROWSER_START_TIMEOUT}s")
        if self._start_error is not None:
            raise RuntimeError(str(self._start_error))
        self._sync_cookies()
        self._pow_pool = PoWPool(
            solve_fn=lambda: self._run(self.browser_session.solve_pow),
            lock=self._chat_lock,
        )

    def _kill_orphaned_browser(self):
        """
        Kill any Chromium still holding our persistent profile.

        If the old Playwright thread wedged, `stop()` never ran and its Chromium survives,
        still holding the profile's singleton lock. Launching a second browser on a locked
        profile is what turns one dead session into a cascade, so the orphan is reaped by the
        `--user-data-dir` that identifies it as ours — never by process name, which would hit
        the user's own Chrome.
        """
        import subprocess
        from src.browser.launcher import PROFILE_DIR

        try:
            subprocess.run(["pkill", "-f", f"--user-data-dir={PROFILE_DIR}"],
                           capture_output=True, timeout=10)
        except Exception as e:
            logger.debug("orphan reap skipped: %s", e)

    def _browser_worker(self):
        """
        Single thread that owns all Playwright calls.

        Each work item carries its OWN reply queue, so a result can only ever reach the
        caller that submitted it (see `_run`).
        """
        try:
            self.browser_session.start()
        except Exception as e:
            # Startup failed (login/CAPTCHA/network). Record it and unblock __init__ instead
            # of hanging forever on _worker_ready.wait().
            self._start_error = e
            self._worker_ready.set()
            logger.error("browser session failed to start: %s", e)
            return
        self._worker_ready.set()
        while True:
            item = self._work_q.get()
            fn, args, kwargs, reply = item
            if fn is None:
                break
            try:
                reply.put(("ok", fn(*args, **kwargs)))
            except Exception as e:
                reply.put(("err", e))

    def _run(self, fn, *args, timeout: Optional[float] = None, **kwargs):
        """
        Execute `fn` on the browser thread and return its result.

        Every call gets a PRIVATE reply queue. A single shared result queue was a real
        correctness bug: results were matched to callers purely by arrival order, so any
        caller that stopped waiting (a timeout, or a dropped request) left its result behind
        and every later caller then read the PREVIOUS caller's result — permanently off by
        one. With concurrent Claude Code requests that meant `create_session()` could hand
        conversation A the session id belonging to conversation B, cross-wiring two chats.
        """
        if self._start_error is not None:
            raise RuntimeError(f"browser session unavailable: {self._start_error}")
        reply: queue.Queue = queue.Queue(maxsize=1)
        self._work_q.put((fn, args, kwargs, reply))
        try:
            status, payload = reply.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(
                f"browser call {getattr(fn, '__name__', fn)} timed out after {timeout}s")
        if status == "err":
            raise payload
        return payload

    def _sync_cookies(self):
        def _do():
            ctx = self.browser_session.get_context()
            if ctx:
                for ck in ctx.cookies():
                    self.tls_session.cookies.set(ck["name"], ck["value"], domain=ck["domain"])
        self._run(_do)

    def page_is_alive(self, timeout: float = 2.0) -> bool:
        """
        Whether the browser page is still usable, without blocking on it.

        Bounded on purpose. `_run` hands work to the browser thread and waits, so an
        unbounded probe would hang for as long as that thread is busy — and a wedged browser
        thread is precisely the condition a readiness check exists to surface. A timeout is
        therefore reported as NOT alive: a session that cannot answer in two seconds cannot
        serve a request either.

        That default suits /health, which must never block. Recovery passes a LONGER timeout
        (see ensure_alive): there, a probe that times out merely because the browser thread
        was busy would tear down a perfectly healthy browser — turning a slow moment into a
        real outage. The two callers want opposite things from an unanswered probe, so the
        deadline is the caller's to choose.
        """
        if self._start_error is not None:
            return False
        try:
            return bool(self._run(self.browser_session.page_is_alive, timeout=timeout))
        except Exception:
            # TimeoutError, a dead browser thread, a torn-down driver — every one of them
            # means "cannot serve a request", which is all the caller needs to know.
            return False

    def create_session(self) -> str:
        """
        Open a new DeepSeek chat session, recovering the browser first if it died.

        This is the entry point for every new conversation and the first thing that touched
        the browser after it died — so it is where a dead session surfaced as
        `TargetClosedError`. Healing here turns a permanent outage into one slow request.
        """
        self.ensure_alive()
        return self._run(self.browser_session.create_session)

    def upload_image(self, b64_data: str, media_type: str = "image/png",
                     filename: str = "image.png", vision: bool = True) -> Dict:
        """Upload one image/file (runs on the browser thread, under the chat lock so it
        doesn't race PoW solves). Returns {file_id, vision, status} or {error}."""
        with self._chat_lock:
            return self._run(self.browser_session.upload_image,
                             b64_data, media_type, filename, vision)

    def get_hif_headers(self) -> Dict:
        return self._run(self.browser_session.get_hif_headers)

    def _get_headers(self, auth_token: str = None, pow_response: str = None) -> Dict:
        from src.anti_detection.headers import build_headers
        headers = build_headers()
        if auth_token:
            headers["Authorization"] = auth_token
        if pow_response:
            headers["x-ds-pow-response"] = pow_response
        return headers

    def request(self, method: str, url: str, **kwargs):
        if "/api/v0/chat/completion" in url:
            return self._chat_request(method, url, **kwargs)
        return self.tls_session.request(method, url, **kwargs)

    def stream_chat(self, url: str, **kwargs):
        """
        POST a chat completion and return (response, first_chunk, chunk_iterator) for
        INCREMENTAL consumption.

        Streaming has to coexist with the PoW-rejection / auth-refresh retries, which need
        to inspect the response body — and reading the body normally would defeat streaming.
        The resolution: DeepSeek signals both failures in a small JSON body (content-type
        application/json) delivered as the first chunk, whereas success is an SSE stream
        (text/event-stream). So we peek exactly ONE chunk, decide from it, and hand the
        peeked chunk back to the caller so nothing is lost.

        Returns (response, first_chunk_bytes, iterator_over_remaining_chunks). On a failure
        that could not be recovered, `first_chunk` holds the error body and the iterator is
        empty — the caller surfaces it as an error.
        """
        attempt_headers, pow_resp, auth = self._prepare_chat_headers(kwargs)

        def _open(headers):
            k = dict(kwargs)
            k.setdefault("timeout", 300)
            # Ask for an UNCOMPRESSED body. DeepSeek honours gzip/br on the completion
            # stream, and a compressed stream cannot be decoded incrementally — the
            # decompressor only yields once it has a complete block, so ~7s of generated
            # tokens all surface at once and the stream stops being a stream. Measured
            # against the live endpoint: with gzip the deltas bunch into ~0.3s at the end;
            # with identity they arrive spread across the whole generation.
            h = dict(headers)
            h["Accept-Encoding"] = "identity"
            return self.tls_session.request("POST", url, headers=h, stream=True, **k)

        resp = _open(attempt_headers)
        first, it = self._peek(resp)

        # --- Recover from an expired userToken (401/403) ---
        if resp.status_code in (401, 403):
            logger.warning("auth %d (stream) — refreshing token and retrying", resp.status_code)
            resp.close()
            new_auth = self._run(self.browser_session.refresh_auth_token)
            if new_auth:
                auth = new_auth
                self._sync_cookies()
                attempt_headers = self._get_headers(auth_token=auth, pow_response=pow_resp)
                attempt_headers.update(self._extra_headers(kwargs))
                resp = _open(attempt_headers)
                first, it = self._peek(resp)

        # --- Recover from a rejected PoW (small JSON body, not SSE) ---
        err = _json_error_code(first)
        if err in (40301, 40003):
            logger.warning("PoW rejected (stream, code %s); re-solving fresh", err)
            resp.close()
            fresh_pow = self._resolve_fresh_pow(kwargs)
            if fresh_pow:
                self._sync_cookies()
                attempt_headers = self._get_headers(auth_token=auth, pow_response=fresh_pow)
                attempt_headers.update(self._extra_headers(kwargs))
                resp = _open(attempt_headers)
                first, it = self._peek(resp)

        return resp, first, it

    @staticmethod
    def _peek(resp):
        """Pull the first chunk off a streamed response; return (first_chunk, iterator)."""
        it = resp.iter_content()
        try:
            first = next(it)
        except StopIteration:
            first = b""
        return first, it

    @staticmethod
    def _extra_headers(kwargs) -> Dict:
        """Caller-supplied headers (e.g. vision HIF) preserved across a retry."""
        return dict(kwargs.get("headers") or {})

    def _prepare_chat_headers(self, kwargs):
        """Acquire auth + a PoW token and build the request headers for a chat call."""
        # Every chat needs the browser (PoW solve, and the auth token it holds), so a dead
        # page must be recovered here too — not just on create_session. A resumed
        # conversation skips create_session entirely and would otherwise still fail.
        self.ensure_alive()
        auth = self.browser_session.get_auth_token()
        pow_resp = self._pow_pool.take()
        if pow_resp:
            logger.info("PoW from pre-solved pool")
        else:
            with self._chat_lock:
                try:
                    pow_resp = self._run(self.browser_session.solve_pow)
                    logger.info("PoW solved via Worker (pool empty)")
                except Exception as e:
                    logger.warning("Worker PoW failed (%s), falling back to CDP intercept", e)
            if not pow_resp:
                for attempt in range(2):
                    try:
                        captured = self._run(self.browser_session.intercept_pow)
                        auth = captured.get("auth", auth)
                        pow_resp = captured.get("pow")
                        if captured.get("session_id") and "json" in kwargs:
                            kwargs["json"]["chat_session_id"] = captured["session_id"]
                        logger.info("PoW captured via CDP intercept")
                        break
                    except Exception as e:
                        logger.warning("CDP intercept attempt %d failed: %s", attempt + 1, e)
                        if attempt == 1:
                            raise
        headers = self._get_headers(auth_token=auth, pow_response=pow_resp)
        headers.update(kwargs.pop("headers", {}))
        return headers, pow_resp, auth

    def _resolve_fresh_pow(self, kwargs) -> Optional[str]:
        """Re-solve a PoW after rejection: fast Worker solve, else CDP intercept."""
        with self._chat_lock:
            try:
                tok = self._run(self.browser_session.solve_pow)
                logger.info("PoW re-solved via Worker after rejection")
                return tok
            except Exception as e:
                logger.warning("Worker re-solve failed (%s); trying CDP intercept", e)
                try:
                    captured = self._run(self.browser_session.intercept_pow)
                    if "json" in kwargs and captured.get("session_id"):
                        kwargs["json"]["chat_session_id"] = captured["session_id"]
                    return captured.get("pow")
                except Exception as e2:
                    logger.error("PoW recovery failed entirely: %s", e2)
        return None

    def _chat_request(self, method: str, url: str, **kwargs):
        """
        Make a buffered chat request with auth + fresh PoW (browser calls run on the browser
        thread). Shares the PoW acquisition and recovery helpers with `stream_chat`.
        """
        extra = self._extra_headers(kwargs)
        headers, pow_resp, auth = self._prepare_chat_headers(kwargs)

        # Large prompts (Claude Code sends 100KB+ system prompts) take DeepSeek well over
        # the curl_cffi default 30s. Give the chat request generous headroom.
        kwargs.setdefault("timeout", 180)
        response = self.tls_session.request(method, url, headers=headers, **kwargs)

        # Recover from an expired userToken (401/403): refresh it from the live browser
        # localStorage and retry once, instead of surfacing a mystifying auth error.
        if response.status_code in (401, 403):
            logger.warning("auth %d — refreshing token from browser and retrying", response.status_code)
            new_auth = self._run(self.browser_session.refresh_auth_token)
            if new_auth and new_auth != auth:
                auth = new_auth
                self._sync_cookies()
                headers = self._get_headers(auth_token=auth, pow_response=pow_resp)
                headers.update(extra)
                response = self.tls_session.request(method, url, headers=headers, **kwargs)

        # Retry on INVALID_POW_RESPONSE. A pooled token can occasionally be stale/rejected;
        # recover with a FRESH Worker solve first (fast, reliable), and only fall back to
        # the slow page-navigating CDP intercept if the Worker solve itself fails.
        try:
            resp_data = response.json()
        except Exception:
            resp_data = None
        if isinstance(resp_data, dict) and resp_data.get("code") in (40301, 40003):
            logger.warning("PoW rejected (%s); re-solving fresh", resp_data.get("msg"))
            fresh_pow = self._resolve_fresh_pow(kwargs)
            if fresh_pow:
                self._sync_cookies()
                headers = self._get_headers(auth_token=auth, pow_response=fresh_pow)
                headers.update(extra)
                response = self.tls_session.request(method, url, headers=headers, **kwargs)

        return response

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def close(self, timeout: float = 15.0):
        """
        Shut the session down cleanly: stop the PoW refiller, close Playwright ON the browser
        thread, then join that thread.

        Playwright objects are bound to the thread that created them, so calling
        `browser_session.stop()` from the caller's thread (as this used to) raised a greenlet
        error and left the Chromium process running — every restart orphaned another browser
        holding the shared profile lock. The teardown is therefore submitted as normal work
        to the browser thread, then the sentinel stops its loop.
        """
        # Claim the restart lock and latch _closed BEFORE tearing anything down. Without
        # this, a request arriving mid-shutdown sees a dying page, calls ensure_alive(), and
        # launches a browser we then never close — a resurrected Chromium outliving the
        # process that owned it.
        with self._restart_lock:
            self._closed = True

        try:
            self._pow_pool.stop()
        except Exception:
            pass

        # Close Playwright on the thread that owns it.
        try:
            self._run(self.browser_session.stop, timeout=timeout)
        except Exception as e:
            logger.warning("browser stop failed: %s", e)

        # Ask the worker loop to exit and wait briefly for it.
        self._work_q.put((None, (), {}, queue.Queue()))
        self._worker.join(timeout=5.0)
        if self._worker.is_alive():
            logger.warning("browser worker did not exit within timeout")

        try:
            self.tls_session.close()
        except Exception:
            pass


