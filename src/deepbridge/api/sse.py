"""Shared SSE plumbing for the HTTP layer."""

# NB: no "Connection" / "Keep-Alive" here — those are hop-by-hop headers a WSGI app must not
# set (PEP 3333) and waitress rejects them with an AssertionError. The server manages the
# connection. X-Accel-Buffering:no tells any intermediary proxy not to buffer, so deltas
# reach the client as they are produced instead of being held back.
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
