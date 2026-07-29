"""
Tests for PersistentSession's browser-thread dispatch (`_run`), without a real browser.

These cover a correctness bug that concurrency alone would surface only intermittently: the
original implementation matched results to callers by ARRIVAL ORDER on one shared result
queue. Any caller that stopped waiting (timeout, dropped request) left its result behind,
and every later caller then read the previous caller's result — permanently off by one. In
the proxy that meant `create_session()` could hand conversation A the DeepSeek session id
belonging to conversation B, cross-wiring two different Claude Code chats.
"""
import sys
import os
import queue
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.network.transport import PersistentSession


class _FakeBrowserSession:
    """Stands in for BrowserSession: no Playwright, just recordable work."""

    def __init__(self):
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True

    def get_context(self):
        return None

    def get_auth_token(self):
        return "Bearer test"


def _make_session():
    """A PersistentSession with the browser and PoW pool stubbed out."""
    sess = PersistentSession.__new__(PersistentSession)      # bypass __init__
    sess.browser_session = _FakeBrowserSession()
    sess._worker_ready = threading.Event()
    sess._work_q = queue.Queue()
    sess._start_error = None
    sess._chat_lock = threading.Lock()
    sess._worker = threading.Thread(target=sess._browser_worker, daemon=True)
    sess._worker.start()
    assert sess._worker_ready.wait(timeout=5)
    return sess


def test_concurrent_calls_each_get_their_own_result():
    """Every caller must receive ITS OWN return value, never another caller's."""
    sess = _make_session()

    def work(name, delay):
        time.sleep(delay)
        return f"result-for-{name}"

    results = {}

    def caller(name, delay):
        results[name] = sess._run(work, name, delay)

    # Deliberately varied durations so completion order != submission order.
    delays = {"A": 0.05, "B": 0.01, "C": 0.03, "D": 0.0, "E": 0.02}
    threads = [threading.Thread(target=caller, args=(n, d)) for n, d in delays.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    for name in delays:
        assert results[name] == f"result-for-{name}", \
            f"{name} received {results[name]!r} — results crossed between callers"


def test_abandoned_call_does_not_corrupt_later_calls():
    """
    THE regression: a caller that times out must not leave a result that later callers pick
    up. Previously this desynchronised the shared queue permanently.
    """
    sess = _make_session()

    def slow():
        time.sleep(0.40)
        return "slow-result"

    def quick(tag):
        return f"quick-{tag}"

    # Caller 1 gives up waiting; its result lands after it has walked away.
    try:
        sess._run(slow, timeout=0.05)
        raise AssertionError("expected a timeout")
    except TimeoutError:
        pass

    time.sleep(0.6)   # the abandoned result is now delivered to its own (dead) queue

    # Later callers must still be correct.
    for tag in ("x", "y", "z"):
        assert sess._run(quick, tag, timeout=5) == f"quick-{tag}"


def test_exception_propagates_to_the_right_caller():
    sess = _make_session()

    def boom():
        raise ValueError("kaboom")

    def fine():
        return "ok"

    try:
        sess._run(boom, timeout=5)
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "kaboom" in str(e)

    # The failure must not poison the next call.
    assert sess._run(fine, timeout=5) == "ok"


def test_timeout_raises_timeout_error():
    sess = _make_session()

    def slow():
        time.sleep(1.0)

    try:
        sess._run(slow, timeout=0.05)
        raise AssertionError("expected TimeoutError")
    except TimeoutError as e:
        assert "timed out" in str(e)


def test_start_failure_surfaces_to_callers():
    """A browser that fails to start must raise, not hang or silently no-op."""
    class Failing(_FakeBrowserSession):
        def start(self):
            raise RuntimeError("login failed")

    sess = PersistentSession.__new__(PersistentSession)
    sess.browser_session = Failing()
    sess._worker_ready = threading.Event()
    sess._work_q = queue.Queue()
    sess._start_error = None
    sess._worker = threading.Thread(target=sess._browser_worker, daemon=True)
    sess._worker.start()
    assert sess._worker_ready.wait(timeout=5), "must unblock even when start() fails"
    assert sess._start_error is not None

    try:
        sess._run(lambda: "never", timeout=1)
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "unavailable" in str(e)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")
