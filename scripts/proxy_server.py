#!/usr/bin/env python
"""
DeepBridge entrypoint — run Claude Code against DeepSeek's free web chat.

This script only does process-level work: read configuration, build the service and app,
install signal handlers, warm the browser session, and serve. All behaviour lives in
src/deepbridge/ (see src/deepbridge/core/turn.py for the translation core).

  Claude Code --(POST /v1/messages: system + messages + tools)-->  proxy
  proxy       --(XML tool-teaching prompt + only the NEW turns)-->  DeepSeek web session
  DeepSeek    --(streamed text, possibly an XML tool call)------->  proxy
  proxy       --(SSE text deltas, or a native tool_use block)---->  Claude Code
  Claude Code executes the tool, appends the result, calls the proxy again...

The proxy NEVER executes tools. Three things make that work in practice — real incremental
streaming (text forwarded as DeepSeek writes it, tool calls detected mid-stream), session
mapping so Claude Code's stateless full-history requests ride one stateful DeepSeek chat
(which is also what makes `claude --resume` continue that chat), and local answers for
Claude Code's background housekeeping requests.

Usage:
    PYTHONPATH=. python scripts/proxy_server.py
"""
import atexit
import logging
import os
import signal
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config.settings import settings
from src.deepbridge.app import create_app
from src.deepbridge.service import build_service

logger = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(_ROOT, "data", "conversations.db")

_shutdown_once = threading.Event()


def _install_shutdown(service):
    """
    Release the browser and store before exiting.

    Without this, SIGTERM/SIGINT killed the Python process and left the Playwright Chromium
    running: every restart orphaned another browser holding memory and a lock on the shared
    persistent profile. Registered for both signals and atexit, and guarded to run once.
    """
    def _shutdown(signum=None, _frame=None):
        if _shutdown_once.is_set():
            return
        _shutdown_once.set()
        if signum:
            logger.info("received signal %s — shutting down", signum)
        service.close()
        if signum:
            os._exit(0)          # a signal-initiated stop is a normal shutdown

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    atexit.register(_shutdown)


def main() -> int:
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    service = build_service(DB_PATH, settings=settings)
    app = create_app(service, max_request_bytes=settings.MAX_REQUEST_BYTES)
    _install_shutdown(service)

    host, port = settings.PROXY_HOST, settings.PROXY_PORT
    print(f"\n  DeepBridge proxy → http://{host}:{port}")
    if host not in ("127.0.0.1", "localhost"):
        print("  WARNING: bound to a non-loopback interface. This endpoint has NO auth and\n"
              "           drives your logged-in DeepSeek account — put auth in front of it.")
    print("\n  Warming up browser session (login may open a window)...")

    def warmup():
        try:
            service.get_client()
            print("  [ready] DeepSeek session active\n")
        except Exception as e:
            # Do not die: /health reports 503 until a later request warms up successfully,
            # which is recoverable (e.g. the user solves a challenge and retries).
            print(f"  [error] warmup failed: {e}\n")
            logger.error("warmup failed: %s", e)

    threading.Thread(target=warmup, daemon=True).start()

    # Prefer a real WSGI server (waitress: pure-Python, threaded) over Flask's dev server.
    try:
        from waitress import serve
        print(f"  Serving via waitress (threads={settings.SERVER_THREADS})\n")
        serve(app, host=host, port=port, threads=settings.SERVER_THREADS,
              channel_timeout=300)
    except ImportError:
        print("  waitress not installed — using Flask dev server (pip install waitress)\n")
        app.run(host=host, port=port, debug=False, threaded=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
