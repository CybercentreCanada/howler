import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import unquote

import pytest
import requests
from flask import Flask

from build_scripts import coverage_context

HEADER = "X-Howler-Test-Context"
NODEID = "test/integration/test_thing.py::test_thing[a value (call)-é]"


@pytest.fixture
def send(monkeypatch):
    """Replace the real transport, then install the plugin's wrapper around it."""
    transport = MagicMock()
    monkeypatch.setattr(requests.Session, "send", transport)
    coverage_context.pytest_configure()
    return transport


@pytest.fixture
def server(monkeypatch):
    """Build a throwaway app through create_app, with a fake active coverage instance."""
    app = Flask(__name__)
    app.add_url_rule("/", view_func=lambda: "ok")
    monkeypatch.setitem(sys.modules, "howler.app", SimpleNamespace(app=app))

    cov = MagicMock()
    monkeypatch.setattr(coverage_context.coverage.Coverage, "current", lambda: cov)

    return coverage_context.create_app().test_client(), cov


@pytest.mark.parametrize(("phase", "suffix"), [("setup", "setup"), ("call", "run"), ("teardown", "teardown")])
def test_request_names_the_current_test_and_phase(send, monkeypatch, phase, suffix):
    monkeypatch.setenv("PYTEST_CURRENT_TEST", f"{NODEID} ({phase})")

    requests.get("http://howler.invalid/", timeout=1)

    prepared = send.call_args.args[-1]
    assert unquote(prepared.headers[HEADER]) == f"{NODEID}|{suffix}"
    assert prepared.headers[HEADER].isascii()


def test_request_outside_a_test_is_not_tagged(send, monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST")

    requests.get("http://howler.invalid/", timeout=1)

    assert HEADER not in send.call_args.args[-1].headers


def test_server_switches_to_the_requesting_tests_context(server):
    client, cov = server

    client.get("/", headers={HEADER: "test/a.py%3A%3Atest_%C3%A9%7Crun"})

    cov.switch_context.assert_called_once_with("test/a.py::test_é|run")


def test_server_keeps_its_context_for_untagged_requests(server):
    client, cov = server

    client.get("/")

    cov.switch_context.assert_not_called()


def test_server_serves_requests_without_coverage(server, monkeypatch):
    client, _ = server
    monkeypatch.setattr(coverage_context.coverage.Coverage, "current", lambda: None)

    response = client.get("/", headers={HEADER: "test_a%7Crun"})

    assert response.status_code == 200
