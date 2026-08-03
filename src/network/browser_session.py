"""
The Playwright browser session: login, auth token, session creation, uploads.

Everything here runs INSIDE the browser page rather than over plain HTTP, because
chat.deepseek.com's endpoints are gated on an anti-bot Proof-of-Work solved by a WASM web
worker, and file upload is multipart (which curl_cffi does not do). Driving the page's own
`fetch` gets both for free, with the site's real cookies and headers.

IMPORTANT: every method here must be called on the single thread that owns the Playwright
objects — Playwright is not thread-safe and cross-thread use raises greenlet errors. That
serialization is Transport's job (see transport.py); this module assumes it.
"""
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

# How long to wait for the browser to log in and become usable. Generous, because a first
# run may require solving an anti-bot challenge by hand in the visible window.
BROWSER_START_TIMEOUT = float(os.getenv("BROWSER_START_TIMEOUT", "300"))

# How long a warm start waits for the profile's existing userToken before falling back to the
# full readiness-and-login path. Sized to absorb a slow page load while still failing over
# quickly on a genuinely logged-out profile: every second here is paid by every start, but
# giving up too early would run the login flow against a session that was merely slow.
TOKEN_FAST_PATH_TIMEOUT = float(os.getenv("TOKEN_FAST_PATH_TIMEOUT", "8"))


def _default_headless() -> bool:
    """
    Whether to run Chromium headless, from DEEPSEEK_HEADLESS.

    Headful is the safer default for a FIRST run: login may present an anti-bot challenge
    that only a human can clear, and you cannot solve what you cannot see. Once the
    persistent profile holds a valid session, headless is fine (and preferable for a daemon,
    since it stops a browser window stealing focus on every restart).
    """
    val = (os.getenv("DEEPSEEK_HEADLESS") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


class BrowserSession:
    """Manages a persistent browser session for auth token and PoW solving."""

    def __init__(self, headless: Optional[bool] = None):
        self._pw = None
        self._context = None
        self._page = None
        self._user_token = None
        self._auth_token = None
        self._headless = _default_headless() if headless is None else headless

    def start(self):
        from src.browser.launcher import launch_browser
        from src.anti_detection.fingerprint import spoof_fingerprints

        self._pw, self._context = launch_browser(headless=self._headless)
        self._page = self._context.new_page()
        spoof_fingerprints(self._page)

        # `domcontentloaded` rather than the default `load`: everything below reads
        # localStorage, which is populated as soon as the document exists. Waiting for `load`
        # means waiting on the chat app's images, fonts and analytics — seconds of work that
        # produce nothing this function needs.
        self._page.goto('https://chat.deepseek.com', timeout=60000,
                        wait_until='domcontentloaded')

        # FAST PATH: a returning user's persistent profile already holds a valid userToken.
        # Poll briefly for it before doing anything else — measured at ~0.5s, against ~8.5s
        # for the old unconditional "wait for the app to render, then sleep(3)" sequence.
        # Only when no token appears do we pay for the full readiness/login path below, which
        # is what a first run or an expired session actually needs.
        token = self._await_token(timeout_sec=TOKEN_FAST_PATH_TIMEOUT)
        if not token:
            self._wait_for_page_ready()
            self._ensure_logged_in()
            # After a login the token is written asynchronously, so poll rather than read once.
            token = self._await_token(timeout_sec=15.0)

        if not token:
            raise Exception("Login failed — no userToken in localStorage")

        self._user_token = token
        self._auth_token = f"Bearer {token}"
        logger.info("Browser session started (auth token captured)")

    def _await_token(self, timeout_sec: float) -> Optional[str]:
        """
        Poll localStorage for a userToken until it appears or `timeout_sec` elapses.

        Polling replaces a fixed `sleep`: the token is usually there within a few hundred
        milliseconds, and a sleep long enough for the slow case wasted that time on every
        single start. Errors are treated as "not yet" — during navigation `evaluate` can
        briefly fail with a destroyed execution context, which is transient, not fatal.
        """
        deadline = time.time() + timeout_sec
        while True:
            try:
                token = self._page.evaluate(
                    "JSON.parse(localStorage.getItem('userToken'))?.value"
                )
                if token:
                    return token
            except Exception:
                pass
            if time.time() >= deadline:
                return None
            time.sleep(0.1)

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
                if self._headless:
                    # Nothing to interact with: tell the user how to actually clear this
                    # instead of silently timing out behind an invisible challenge.
                    raise RuntimeError(
                        "DeepSeek is showing an anti-bot challenge, which cannot be solved "
                        "headless. Re-run once with a visible browser to clear it "
                        "(`deepbridge start --headful`); the persistent profile then keeps "
                        "the session and headless works again."
                    )
                logger.warning("CAPTCHA — solve it in the browser window")
            time.sleep(0.25)

    def _ensure_logged_in(self):
        from src.browser.solver import _automated_login
        token = self._page.evaluate("JSON.parse(localStorage.getItem('userToken'))?.value")
        if token:
            return
        body = self._page.evaluate("document.body?.innerText?.substring(0, 300) || ''")
        if 'log in' in body.lower():
            # No settle-sleep afterwards: `start` polls for the token, which both waits
            # exactly as long as the write actually takes and covers the case where it takes
            # longer than any fixed sleep would have.
            _automated_login(self._page)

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

    def page_is_alive(self) -> bool:
        """
        Whether the page backing this session can still be driven.

        `is_closed()` alone is NOT sufficient, and trusting it is what let a dead browser go
        unnoticed for an hour. It reports Playwright's LOCAL view: when Chromium exits on its
        own — killed, crashed, or shut down gracefully — nothing updates that flag, so it
        keeps answering "open" for a browser that no longer exists. Every request then failed
        with TargetClosedError while the readiness probe insisted the session was fine.

        So the cheap local check runs first (it is authoritative when it says *closed*), and
        is confirmed by a trivial `evaluate` — the only way to learn whether the other end of
        the connection still answers. The round trip is one tiny JS expression against an
        already-open page.

        MUST run on the browser thread (Playwright objects are thread-bound), so callers go
        through `PersistentSession.page_is_alive`, never here directly.
        """
        page = self._page
        if page is None:
            return False
        try:
            if page.is_closed():
                return False
            # Confirm the browser process is actually reachable, not just locally "open".
            page.evaluate("1")
            return True
        except Exception:
            # A closed target, a torn-down driver connection, a dead process — all mean the
            # same thing to a caller: this session cannot serve a request.
            return False

