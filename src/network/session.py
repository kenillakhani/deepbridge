import logging
import os
import threading
import queue
import time
import json
import base64
from collections import deque
from typing import Optional, Dict
from curl_cffi.requests import Session as TLSSession

logger = logging.getLogger(__name__)

# How long to wait for the browser to log in and become usable. Generous, because a first
# run may require solving an anti-bot challenge by hand in the visible window.
BROWSER_START_TIMEOUT = float(os.getenv("BROWSER_START_TIMEOUT", "300"))


class BrowserSession:
    """Manages a persistent browser session for auth token and PoW solving."""

    def __init__(self):
        self._pw = None
        self._context = None
        self._page = None
        self._user_token = None
        self._auth_token = None

    def start(self):
        from src.browser.launcher import launch_browser
        from src.anti_detection.fingerprint import spoof_fingerprints

        self._pw, self._context = launch_browser(headless=False)
        self._page = self._context.new_page()
        spoof_fingerprints(self._page)

        self._page.goto('https://chat.deepseek.com', timeout=60000)
        self._wait_for_page_ready()
        time.sleep(3)

        self._ensure_logged_in()
        self._user_token = self._page.evaluate(
            "JSON.parse(localStorage.getItem('userToken'))?.value"
        )
        if not self._user_token:
            raise Exception("Login failed — no userToken in localStorage")

        self._auth_token = f"Bearer {self._user_token}"
        logger.info("Browser session started (auth token captured)")

    def _wait_for_page_ready(self, timeout_sec=180):
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            try:
                body = self._page.evaluate("document.body?.innerText?.substring(0, 200) || ''")
            except Exception:
                time.sleep(2)
                continue
            if "new chat" in body.lower():
                logger.info("App loaded")
                return
            if "log in" in body.lower() or "sign in" in body.lower():
                return
            if "verification" in body.lower() or "human" in body.lower():
                logger.warning("CAPTCHA — solve it in the browser window")
            time.sleep(2)

    def _ensure_logged_in(self):
        from src.browser.solver import _automated_login
        token = self._page.evaluate("JSON.parse(localStorage.getItem('userToken'))?.value")
        if token:
            return
        body = self._page.evaluate("document.body?.innerText?.substring(0, 300) || ''")
        if 'log in' in body.lower():
            _automated_login(self._page)
            time.sleep(5)

    def stop(self):
        try:
            if self._context:
                self._context.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass

    def get_auth_token(self) -> str:
        return self._auth_token

    def refresh_auth_token(self) -> Optional[str]:
        """
        Re-read the userToken from the live browser's localStorage (it rotates over long
        sessions). Runs on the browser thread. Returns the new Bearer token, or None if the
        page has no token (logged out) — caller may then re-login.
        """
        try:
            tok = self._page.evaluate(
                "JSON.parse(localStorage.getItem('userToken'))?.value"
            )
        except Exception as e:
            logger.warning("refresh_auth_token: page.evaluate failed: %s", e)
            return None
        if tok:
            self._user_token = tok
            self._auth_token = f"Bearer {tok}"
            logger.info("auth token refreshed from browser localStorage")
            return self._auth_token
        return None

    def create_session(self) -> str:
        token = self._user_token
        session_id = self._page.evaluate('''
        async (token) => {
            const r = await fetch('/api/v0/chat_session/create', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Authorization': token },
                body: JSON.stringify({})
            });
            const d = await r.json();
            return d.data?.biz_data?.id || null;
        }
        ''', token)
        return session_id

    def solve_pow(self, target_path: str = "/api/v0/chat/completion") -> str:
        from src.network.pow import get_pow_via_browser
        return get_pow_via_browser(self._page, self.get_auth_token(), target_path)

    def intercept_pow(self) -> dict:
        from src.network.pow import get_pow_via_cdp_intercept
        return get_pow_via_cdp_intercept(self._page, self._context)

    def upload_image(self, b64_data: str, media_type: str = "image/png",
                     filename: str = "image.png", vision: bool = True,
                     timeout_ms: int = 60000) -> dict:
        """
        Upload one image/file to chat.deepseek.com and return the ref_file_id to attach.

        Runs entirely inside the browser page: the page's own `fetch` handles multipart
        upload, the PoW challenge (target_path /api/v0/file/upload_file), the vision fork,
        and status polling — sidestepping curl_cffi's lack of multipart support. Returns
        {"file_id": <id>, "vision": bool, "status": "SUCCESS"} or {"error": "..."}.
        """
        token = self._user_token
        result = self._page.evaluate('''
        async ([token, b64, mediaType, filename, wantVision, timeoutMs]) => {
          const log = [];
          try {
            // --- helper: solve a PoW for a given target_path via the WASM Worker ---
            async function solvePow(targetPath) {
              const chResp = await fetch('/api/v0/chat/create_pow_challenge', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Authorization': token },
                body: JSON.stringify({ target_path: targetPath })
              });
              const chData = await chResp.json();
              if (!chData.data) throw new Error('pow challenge: ' + JSON.stringify(chData).slice(0,200));
              const raw = chData.data.biz_data.challenge;
              const ch = { algorithm: raw.algorithm, challenge: raw.challenge, salt: raw.salt,
                           difficulty: raw.difficulty, signature: raw.signature, expireAt: raw.expire_at };
              const answer = await new Promise((resolve, reject) => {
                const w = new Worker('https://fe-static.deepseek.com/chat/static/37627.ebf6d8f55d.js');
                let attempts = 0;
                const tryS = () => { attempts++; w.postMessage({ type: 'pow-challenge', challenge: ch }); };
                const to = setTimeout(() => { w.terminate(); reject(new Error('pow timeout')); }, 15000);
                w.onmessage = (e) => {
                  if (e.data.type === 'pow-answer') { clearTimeout(to); w.terminate(); resolve(e.data.answer); }
                  else if (e.data.type === 'pow-error') {
                    if (attempts < 10) setTimeout(tryS, 1000);
                    else { clearTimeout(to); w.terminate(); reject(new Error('pow-error')); }
                  }
                };
                w.onerror = (e) => { clearTimeout(to); w.terminate(); reject(new Error('worker: ' + e.message)); };
                setTimeout(tryS, 2000);
              });
              return btoa(JSON.stringify(answer));
            }

            // --- 1. base64 -> Blob ---
            const bin = atob(b64);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            const blob = new Blob([bytes], { type: mediaType });

            // --- 2. upload (multipart, field "file") with upload PoW ---
            const uploadPow = await solvePow('/api/v0/file/upload_file');
            const fd = new FormData();
            fd.append('file', blob, filename);
            const upResp = await fetch('/api/v0/file/upload_file', {
              method: 'POST',
              headers: { 'Authorization': token, 'x-ds-pow-response': uploadPow },
              body: fd
            });
            const upData = await upResp.json();
            if (!upData.data || !upData.data.biz_data) throw new Error('upload: ' + JSON.stringify(upData).slice(0,200));
            let fileId = upData.data.biz_data.id;
            log.push('uploaded ' + fileId);

            // --- 3. fork to vision (for true image understanding) ---
            let isVision = false;
            if (wantVision) {
              try {
                const forkResp = await fetch('/api/v0/file/fork_file_task', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json', 'Authorization': token },
                  body: JSON.stringify({ file_id: fileId, to_model_type: 'vision' })
                });
                const forkData = await forkResp.json();
                if (forkData.data && forkData.data.biz_data && forkData.data.biz_data.id) {
                  fileId = forkData.data.biz_data.id; isVision = true; log.push('forked ' + fileId);
                }
              } catch (e) { log.push('fork failed: ' + e.message); }
            }

            // --- 4. poll fetch_files until SUCCESS ---
            const deadline = Date.now() + timeoutMs;
            const PENDING = ['PENDING','PARSING','UPLOADING','QUEUED'];
            while (Date.now() < deadline) {
              const fResp = await fetch('/api/v0/file/fetch_files?file_ids=' + encodeURIComponent(fileId), {
                method: 'GET', headers: { 'Authorization': token }
              });
              const fData = await fResp.json();
              const files = fData.data && fData.data.biz_data && fData.data.biz_data.files;
              const st = files && files[0] && files[0].status;
              if (st === 'SUCCESS') return { file_id: fileId, vision: isVision, status: 'SUCCESS', log };
              if (st && !PENDING.includes(st)) return { error: 'file status ' + st, log };
              await new Promise(r => setTimeout(r, 1500));
            }
            return { error: 'file parse timeout', log };
          } catch (e) {
            return { error: String(e && e.message || e), log };
          }
        }
        ''', [token, b64_data, media_type, filename, vision, timeout_ms])
        return result

    def get_hif_headers(self) -> dict:
        """Fetch the x-hif-leim / x-hif-dliq signed headers required for vision completions."""
        token = self._user_token
        return self._page.evaluate('''
        async (token) => {
          const out = {};
          try {
            const opts = { method: 'GET', headers: { 'Authorization': token } };
            const [a, b] = await Promise.all([
              fetch('https://hif-leim.deepseek.com/query', opts).then(r => r.text()).catch(() => ''),
              fetch('https://hif-dliq.deepseek.com/query', opts).then(r => r.text()).catch(() => ''),
            ]);
            if (a) out['x-hif-leim'] = a.trim();
            if (b) out['x-hif-dliq'] = b.trim();
          } catch (e) {}
          return out;
        }
        ''', token)

    def get_page(self):
        return self._page

    def get_context(self):
        return self._context


def _json_error_code(chunk: bytes) -> Optional[int]:
    """
    Read DeepSeek's `code` out of a first chunk that is a JSON error body, else None.

    A successful completion streams SSE (`data: {...}`) so json.loads fails immediately;
    a rejected PoW / bad request returns a small JSON object. This is how the streaming
    path keeps the retry semantics the buffered path had.
    """
    if not chunk:
        return None
    try:
        obj = json.loads(chunk.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(obj, dict):
        code = obj.get("code")
        return code if isinstance(code, int) else None
    return None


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

    def _count_valid(self) -> int:
        with self._pool_lock:
            # Drop expired while counting.
            self._pool = deque(e for e in self._pool if self._valid(e))
            return len(self._pool)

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


class PersistentSession:
    """Thread-safe session: all Playwright work runs on a single dedicated thread."""

    def __init__(self, impersonate: str = "chrome99", proxy: Optional[Dict] = None):
        from src.network.tls import create_tls_session
        self.tls_session = create_tls_session(impersonate)
        self.impersonate = impersonate
        self.proxy = proxy
        self.browser_session = BrowserSession()
        self._worker_ready = threading.Event()
        self._work_q = queue.Queue()
        # Set when the browser thread fails to start, so callers get a clear error instead
        # of blocking forever waiting for a session that will never exist.
        self._start_error: Optional[BaseException] = None
        # Serializes a whole chat request's browser work (PoW solve / CDP intercept).
        # The CDP-intercept fallback NAVIGATES the shared page; if two chat requests
        # interleave, one navigation destroys the other's JS execution context
        # ("Execution context was destroyed, most likely because of a navigation").
        # Concurrent clients (Claude Code, opencode) fire parallel requests, so the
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

    def create_session(self) -> str:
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

