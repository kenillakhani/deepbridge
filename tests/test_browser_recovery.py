"""
Self-healing: the proxy must survive the browser dying under it.

The failure this pins down took the proxy out for an hour. Chromium exited (cleanly — not a
crash), and because nothing supervised it, `PersistentSession` kept serving with a dead page:
every request raised `TargetClosedError`, `/health` was the only thing that noticed, and the
only cure was a human running `deepbridge restart`.

These tests drive `ensure_alive` against a fake browser so they exercise the real recovery
logic — lock, re-check, relaunch, pool rebuild — without launching Chromium.
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.network import transport as tr


class FakeBrowserSession:
    """Stands in for BrowserSession: alive until killed, counts starts."""

    instances = []

    def __init__(self, headless=None):
        self.headless = headless
        self.alive = False
        self.started = 0
        self.stopped = 0
        self.start_should_fail = False
        FakeBrowserSession.instances.append(self)

    def start(self):
        self.started += 1
        if self.start_should_fail:
            raise RuntimeError("login failed")
        self.alive = True

    def stop(self):
        self.stopped += 1
        self.alive = False

    def page_is_alive(self):
        return self.alive

    def evaluate_probe(self):
        """Mirrors the real probe: a round trip that fails once the process is gone."""
        if not self.alive:
            raise Exception("Target page, context or browser has been closed")
        return 1

    def get_context(self):
        return None

    def solve_pow(self, target_path="/api/v0/chat/completion"):
        return None

    def create_session(self):
        if not self.alive:
            raise Exception("Target page, context or browser has been closed")
        return "session-id"

    # The browser process dying out from under us.
    def die(self):
        self.alive = False


def _make_session(monkeypatch):
    """Build a PersistentSession wired to fakes — no Chromium, no network."""
    FakeBrowserSession.instances = []
    monkeypatch.setattr(tr, "BrowserSession", FakeBrowserSession)
    monkeypatch.setattr(tr, "create_tls_session", lambda imp: _FakeTLS(), raising=False)
    monkeypatch.setattr("src.network.tls.create_tls_session", lambda imp: _FakeTLS())
    # Reap is a subprocess call against the real profile dir — never run it in tests.
    monkeypatch.setattr(tr.PersistentSession, "_kill_orphaned_browser", lambda self: None)
    return tr.PersistentSession()


class _FakeTLS:
    def __init__(self):
        self.cookies = _FakeCookies()

    def close(self):
        pass


class _FakeCookies:
    def set(self, *a, **k):
        pass


def test_session_starts_alive(monkeypatch):
    s = _make_session(monkeypatch)
    assert s.page_is_alive()
    s.close()


def test_dead_page_is_detected(monkeypatch):
    s = _make_session(monkeypatch)
    s.browser_session.die()
    assert not s.page_is_alive(), "a closed page must not report alive"
    s.close()


def test_ensure_alive_relaunches_a_dead_browser(monkeypatch):
    """The core fix: a dead page is replaced, not surfaced as an error forever."""
    s = _make_session(monkeypatch)
    first = s.browser_session
    first.die()

    assert s.ensure_alive() is True
    assert s.browser_session is not first, "a new session object must replace the dead one"
    assert s.page_is_alive()
    s.close()


def test_ensure_alive_is_a_noop_when_healthy(monkeypatch):
    """Recovery must not restart a working browser — that would be an outage of its own."""
    s = _make_session(monkeypatch)
    before = s.browser_session
    assert s.ensure_alive() is True
    assert s.browser_session is before
    assert before.started == 1, "a healthy browser must not be restarted"
    s.close()


def test_create_session_recovers_instead_of_raising(monkeypatch):
    """
    Regression: this is the exact call that raised TargetClosedError for an hour.

    create_session is the first browser work a NEW conversation does, so it is where a dead
    session surfaced. It must now heal and return a real id.
    """
    s = _make_session(monkeypatch)
    s.browser_session.die()
    assert s.create_session() == "session-id"
    s.close()


def test_concurrent_callers_trigger_only_one_relaunch(monkeypatch):
    """
    Eight parallel requests hitting a dead browser must produce ONE browser, not eight.

    Claude Code fires concurrent requests, so without the double-checked lock every one of
    them would launch Chromium against the same persistent profile.
    """
    s = _make_session(monkeypatch)
    s.browser_session.die()
    before = len(FakeBrowserSession.instances)

    errors = []
    barrier = threading.Barrier(8)

    def worker():
        try:
            barrier.wait(timeout=5)
            s.ensure_alive()
        except Exception as e:      # noqa: BLE001 - surfaced via `errors`
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"concurrent recovery raised: {errors}"
    created = len(FakeBrowserSession.instances) - before
    assert created == 1, f"expected exactly one relaunch, got {created}"
    s.close()


def test_failed_relaunch_reports_false_not_an_exception(monkeypatch):
    """
    A relaunch can fail (no network, login expired). Callers get False, not a crash — and the
    proxy stays up so a LATER request can recover once the cause clears.
    """
    s = _make_session(monkeypatch)
    s.browser_session.die()

    real_init = FakeBrowserSession.__init__

    def failing_init(self, headless=None):
        real_init(self, headless)
        self.start_should_fail = True

    monkeypatch.setattr(FakeBrowserSession, "__init__", failing_init)
    assert s.ensure_alive() is False
    monkeypatch.setattr(FakeBrowserSession, "__init__", real_init)
    # And the proxy can still recover afterwards once the cause is gone.
    assert s.ensure_alive() is True
    s.close()


def test_closed_session_is_never_resurrected(monkeypatch):
    """
    A request arriving during shutdown must not launch a browser the process will never close.

    Without the `_closed` latch, close() and ensure_alive() race: the browser is torn down,
    then immediately relaunched, and the new Chromium outlives the proxy.
    """
    s = _make_session(monkeypatch)
    s.close()
    before = len(FakeBrowserSession.instances)
    assert s.ensure_alive() is False
    assert len(FakeBrowserSession.instances) == before, "shutdown must not spawn a browser"


# ---------------------------------------------------------------------------
# The liveness probe itself: is_closed() is not enough
# ---------------------------------------------------------------------------

class _FakePage:
    """A Playwright page whose local `is_closed` can disagree with reality."""

    def __init__(self, closed=False, reachable=True):
        self._closed = closed
        self.reachable = reachable
        self.evaluated = 0

    def is_closed(self):
        return self._closed

    def evaluate(self, expr, *a):
        self.evaluated += 1
        if not self.reachable:
            raise Exception("Target page, context or browser has been closed")
        return 1


def _session_with_page(page):
    from src.network.browser_session import BrowserSession
    bs = BrowserSession(headless=True)
    bs._page = page
    return bs


def test_probe_reports_dead_when_page_is_locally_closed():
    assert _session_with_page(_FakePage(closed=True)).page_is_alive() is False


def test_probe_reports_alive_for_a_reachable_page():
    page = _FakePage(closed=False, reachable=True)
    assert _session_with_page(page).page_is_alive() is True
    assert page.evaluated == 1, "liveness must be confirmed by a real round trip"


def test_probe_detects_an_externally_killed_browser():
    """
    THE bug that hid the outage: Chromium exits on its own, but Playwright's local
    `is_closed()` still reports the page as open. Only a round trip reveals the truth, and
    without it the proxy reports a healthy session while every request fails.
    """
    page = _FakePage(closed=False, reachable=False)   # killed out from under us
    assert _session_with_page(page).page_is_alive() is False


def test_probe_reports_dead_when_there_is_no_page():
    assert _session_with_page(None).page_is_alive() is False


def test_relaunch_stops_the_old_pow_pool(monkeypatch):
    """
    The old refiller must stop, or it keeps solving against the replaced session forever —
    a thread leak that also spams errors on every 20s tick.
    """
    s = _make_session(monkeypatch)
    old_pool = s._pow_pool
    s.browser_session.die()
    s.ensure_alive()
    assert old_pool._stop is True, "the superseded pool must be stopped"
    assert s._pow_pool is not old_pool, "a fresh pool must back the new session"
    s.close()
