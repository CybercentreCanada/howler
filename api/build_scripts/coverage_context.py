"""Attribute test API server coverage to the test that sent each request.

Loaded as a pytest plugin, it names the running test in a header on every ``requests`` call. Run as the Flask app, it
switches the server's coverage context to that name. Coverage keeps one context per process, so background work is
attributed to whichever test made the latest request.
"""

import os
from typing import Any
from urllib.parse import quote, unquote

import coverage
import requests
from flask import Flask, request

_HEADER = "X-Howler-Test-Context"
# Maps the phase in PYTEST_CURRENT_TEST to the suffix pytest-cov uses for its contexts
_PHASES = {"(setup)": "setup", "(call)": "run", "(teardown)": "teardown"}


def pytest_configure() -> None:
    """Add the current test's coverage context to every outgoing request."""
    original_send = requests.Session.send

    def send(session: requests.Session, prepared: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        current_test = os.environ.get("PYTEST_CURRENT_TEST")
        if current_test:
            nodeid, phase = current_test.rsplit(" ", 1)
            prepared.headers[_HEADER] = quote(f"{nodeid}|{_PHASES[phase]}")
        return original_send(session, prepared, **kwargs)

    requests.Session.send = send  # type: ignore[method-assign]


def _switch_context() -> None:
    cov = coverage.Coverage.current()
    context = request.headers.get(_HEADER)
    if cov and context:
        cov.switch_context(unquote(context))


def create_app() -> Flask:
    """Build the API app with per-test coverage contexts.

    Returns:
        The Howler Flask application, with a hook that switches the coverage context for each request.
    """
    from howler.app import app

    app.before_request(_switch_context)
    return app
