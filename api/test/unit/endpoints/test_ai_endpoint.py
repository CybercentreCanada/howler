from unittest.mock import Mock, patch

import pytest
from flask import Flask

from howler.common.exceptions import RecoverableError
from howler.config import config
from howler.odm.models.config import AITriage
from howler.odm.models.user import User
from howler.services import ai_lucene_service
from howler.services.ai_service import AITransportError


@pytest.fixture
def lucene_enabled(monkeypatch):
    settings = AITriage(endpoint="https://ai.invalid/chat", model="m", lucene={"enabled": True, "max_prompt_chars": 50})
    monkeypatch.setattr(config.core, "ai", settings)


def call_route(body, authorization="Bearer oauth.access.token"):
    user = User({"uname": "analyst", "name": "Analyst", "password": "x", "type": ["user"], "classification": "U"})
    app = Flask("ai_endpoint_test")
    app.config.update(SECRET_KEY="test secret")
    with (
        patch("howler.security.login.auth_service") as login_auth,
        patch("howler.security.login.QUOTA_TRACKER") as login_quota,
        patch("howler.api.QUOTA_TRACKER"),
        app.test_request_context(
            method="POST", path="/api/v2/ai/lucene", headers={"Authorization": authorization}, json=body
        ),
    ):
        login_auth.bearer_auth.return_value = (user, ["R"])
        login_auth.basic_auth.return_value = (user, ["R"])
        login_quota.begin.return_value = True

        from howler.api.v2.ai import generate_lucene

        response = generate_lucene()
        return response.status_code, response.get_json()


def test_route_rejects_when_disabled(monkeypatch):
    monkeypatch.setattr(config.core, "ai", AITriage())

    status, payload = call_route({"prompt": "open hits"})

    assert (status, payload["api_error_message"]) == (400, "AI query generation is not enabled.")


@pytest.mark.usefixtures("lucene_enabled")
@pytest.mark.parametrize(
    ("body", "authorization", "error"),
    [
        ({"prompt": " "}, "Bearer token", "A natural-language prompt is required."),
        ({"prompt": "x" * 51}, "Bearer token", "The prompt cannot exceed 50 characters."),
        ({"prompt": "x", "query": 1}, "Bearer token", "The current query must be a string."),
        ({"prompt": "x"}, "Basic dXNlcjpwYXNz", "AI query generation requires a Bearer authorization token."),
    ],
)
def test_route_rejects_invalid_requests(body, authorization, error):
    status, payload = call_route(body, authorization)

    assert (status, payload["api_error_message"]) == (400, error)


@pytest.mark.usefixtures("lucene_enabled")
@pytest.mark.parametrize(
    ("outcome", "status", "message"),
    [
        ({"query": "howler.status:open", "explanation": "Because"}, 200, ""),
        (ai_lucene_service.InvalidQueryError("Try rephrasing your request."), 400, "Try rephrasing your request."),
        (AITransportError("Provider response timed out"), 502, "Provider response timed out"),
        (RecoverableError("Elasticsearch is unavailable."), 502, "Elasticsearch is unavailable."),
    ],
)
def test_route_returns_the_generated_query_or_a_safe_error(monkeypatch, outcome, status, message):
    generate = Mock(side_effect=outcome) if isinstance(outcome, Exception) else Mock(return_value=outcome)
    monkeypatch.setattr(ai_lucene_service, "generate_query", generate)

    code, payload = call_route({"prompt": "open hits", "query": "a:b"})

    assert (code, payload["api_error_message"]) == (status, message)
    if status == 200:
        assert payload["api_response"] == outcome
    generate.assert_called_once()
    prompt, query, user, token = generate.call_args.args
    assert (prompt, query, user["uname"], token) == ("open hits", "a:b", "analyst", "oauth.access.token")
