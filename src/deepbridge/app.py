"""
Flask application factory.

`create_app(service)` builds a fully wired app around an explicitly-constructed
ProxyService. Nothing is read from module globals and importing this module has no side
effects, so a test can build an app over a temp store with a fake DeepSeek client, and two
differently-configured apps can coexist in one process.

The service is attached to `app.extensions["deepbridge"]`, the standard Flask place for
extension state, and blueprints read it from `current_app`.
"""
import logging

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

from src.deepbridge.api import anthropic as anthropic_bp
from src.deepbridge.api import openai as openai_bp
from src.deepbridge.api import ops as ops_bp

logger = logging.getLogger(__name__)


class CollapseDoubledV1:
    """
    WSGI middleware collapsing a doubled `/v1/v1/` path prefix to `/v1/`.

    Tolerates a base URL written with a trailing /v1: clients append their own /v1/... path,
    so a base of http://host:5051/v1 produces /v1/v1/messages. This must run BEFORE Flask
    routing (a before_request hook is too late — Flask matches the route first), so the
    rewritten path is what gets matched.
    """

    def __init__(self, wsgi_app):
        self._app = wsgi_app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        while path.startswith("/v1/v1/"):
            path = path[len("/v1"):]
        environ["PATH_INFO"] = path
        return self._app(environ, start_response)


def create_app(service, max_request_bytes: int = 32 * 1024 * 1024) -> Flask:
    """Build the Flask app for `service`."""
    app = Flask(__name__)
    app.extensions["deepbridge"] = service

    # The whole body is buffered to translate it, so an unbounded size was a
    # memory-exhaustion path. Claude Code legitimately sends 100-200KB system prompts, so
    # the cap is generous and only stops a runaway client.
    app.config["MAX_CONTENT_LENGTH"] = max_request_bytes

    app.register_blueprint(anthropic_bp.bp)
    app.register_blueprint(openai_bp.bp)
    app.register_blueprint(ops_bp.bp)

    @app.errorhandler(413)
    def _too_large(_e):
        # Read the live config so the message matches the limit actually in force.
        limit = app.config.get("MAX_CONTENT_LENGTH", max_request_bytes)
        return jsonify({"type": "error", "error": {
            "type": "invalid_request_error",
            "message": f"request body exceeds {limit} bytes",
        }}), 413

    @app.errorhandler(Exception)
    def _unhandled(e):
        """
        Convert any unhandled exception into the Anthropic error shape.

        Flask's default HTML 500 page is unparseable to Claude Code, which surfaces it as an
        opaque failure; a JSON error at least says what happened.
        """
        if isinstance(e, HTTPException):
            return e
        logger.exception("unhandled error on %s", request.path)
        service.count("errors")
        return jsonify({"type": "error", "error": {
            "type": "api_error", "message": f"proxy error: {e}",
        }}), 500

    app.wsgi_app = CollapseDoubledV1(app.wsgi_app)
    return app
