import copy
import threading
import time
from unittest.mock import Mock

import pytest

from howler.common.exceptions import InvalidDataException, RecoverableError
from howler.config import config
from howler.odm.models.config import AITriage
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.services import ai_service

# The real function, before the autouse fixture replaces it
hit_fields = ai_service._hit_fields

FIELDS = (
    {
        "howler.status": "enum[open|resolved]",
        "howler.assignment": "keyword",
        "howler.votes.benign": "keyword",
        "timestamp": "date",
        "labels": "keyword",
    },
    frozenset({"labels"}),
)
ANALYST = User(
    {"uname": "goose", "name": "Mister Goose", "email": "goose@howler.invalid", "password": "x", "type": ["user"]}
)
VALID = '{"query": "howler.status:open", "explanation": "Open hits use howler.status."}'
INVALID = '{"query": "howler.status:(open", "explanation": "Unclosed."}'
MALFORMED = 'The answer must be a JSON object alone, with "query" and "explanation" strings escaped for JSON.'


def explained(query):
    """Elasticsearch's validation of a query, which rejects unclosed parentheses."""
    if query.count("(") > query.count(")"):
        return {"valid": False, "explanations": [{"valid": False, "error": f"Cannot parse '{query}'"}]}
    return {"valid": True, "explanations": [{"valid": True, "explanation": query}]}


@pytest.fixture(autouse=True)
def hit_index(monkeypatch):
    monkeypatch.setattr(ai_service, "_field_lookup", None)
    monkeypatch.setattr(ai_service, "_hit_fields", lambda: FIELDS)
    validate = Mock(side_effect=lambda q, *_: explained(q))
    monkeypatch.setattr(ai_service.lucene_service, "explain_query", validate)
    monkeypatch.setattr(ai_service, "datastore", Mock())
    return validate


def use_settings(monkeypatch, **lucene):
    settings = AITriage(
        endpoint="https://ai.invalid/chat",
        model="triage-model",
        lucene={"enabled": True, "model": "query-model", **lucene},
    )
    monkeypatch.setattr(config.core, "ai", settings)


@pytest.fixture
def provider(monkeypatch):
    """Answer with each reply in turn, recording the settings, prompt, a copy of the data, and deadline of each call."""
    calls: list[tuple[AITriage, str, dict, float]] = []
    replies: list[str] = []

    def generate(settings, token, system_prompt, data, deadline):
        assert token == "token"
        calls.append((settings, system_prompt, copy.deepcopy(data), deadline))
        return replies[min(len(calls), len(replies)) - 1]

    use_settings(monkeypatch)
    monkeypatch.setattr(ai_service, "generate", generate)
    return calls, replies


def test_generate_query_sends_the_request_context_and_instructions(monkeypatch, provider):
    calls, replies = provider
    replies.append(VALID)
    use_settings(monkeypatch, instructions=" Prefer event.created. ")
    monkeypatch.setattr(config.core.ai, "timeout_seconds", 5)

    assert ai_service.generate_lucene_query(" open hits ", "timestamp:[now-1d TO now]", ANALYST, "token") == {
        "query": "howler.status:open",
        "explanation": "Open hits use howler.status.",
    }

    ((settings, system, data, deadline),) = calls
    # The provider's own inactivity timeout applies within the query generation deadline
    assert (settings.model, settings.timeout_seconds) == ("query-model", 5)
    assert deadline == pytest.approx(time.monotonic() + 60, abs=1)
    assert "(top level): labels.*, timestamp (date)\nhowler: assignment, status (enum[open|resolved])" in system
    assert system.endswith("\n\nAdditional instructions:\nPrefer event.created.")
    assert data == {
        "request": "open hits",
        "current_user": {"username": "goose", "email": "goose@howler.invalid"},
        "current_query": "timestamp:[now-1d TO now]",
    }


def test_generate_query_sends_validation_errors_back_until_the_query_is_valid(monkeypatch, provider, hit_index):
    calls, replies = provider
    replies += ["No JSON", INVALID, '{"query": "howler.status:open"}', VALID]
    use_settings(monkeypatch, max_attempts=4)

    assert ai_service.generate_lucene_query("open hits", "*:*", ANALYST, "token")["query"] == "howler.status:open"

    no_json = {"query": "", "error": MALFORMED}
    invalid = {
        "query": "howler.status:(open",
        "error": "Elasticsearch rejected the query: Cannot parse 'howler.status:(open'",
    }
    unexplained = {"query": "howler.status:open", "error": MALFORMED}
    assert [data.get("rejected_attempts") for _, _, data, _ in calls] == [
        None,
        [no_json],
        [no_json, invalid],
        [no_json, invalid, unexplained],
    ]
    assert "current_query" not in calls[0][2]
    # Only answers with a query and an explanation are validated with Elasticsearch
    assert hit_index.call_count == 2


def test_generate_query_gives_up_after_the_configured_attempts(monkeypatch, provider):
    calls, replies = provider
    replies.append(INVALID)
    use_settings(monkeypatch, max_attempts=2, max_error_chars=20)

    with pytest.raises(
        InvalidDataException,
        match=r"after 2 attempts\. Last problem: Elasticsearch reject\. Try rephrasing",
    ):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")

    assert len(calls) == 2


def test_generate_query_does_not_accept_answers_after_the_deadline(monkeypatch, provider):
    calls, replies = provider
    replies += ["No JSON", VALID]
    use_settings(monkeypatch, timeout_seconds=30)
    now = [100.0]
    monkeypatch.setattr(ai_service.time, "monotonic", lambda: now[0])
    answer = ai_service.generate

    def slow_answer(*args, **kwargs):
        reply = answer(*args, **kwargs)
        now[0] += 20
        return reply

    monkeypatch.setattr(ai_service, "generate", slow_answer)

    with pytest.raises(InvalidDataException, match=r"within 30 seconds\. Last problem: The answer"):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")

    assert [deadline for *_, deadline in calls] == [130, 130]


def test_validate_query_reports_elasticsearch_rejections_and_fails_when_it_is_unavailable(hit_index):
    # Searches use the hit alias, whose indexes each report the error
    hit_index.side_effect = [{"valid": False, "explanations": [{"error": "[hit-1] Bad"}, {"error": "[hit-2] Bad"}]}]
    assert ai_service.validate_lucene_query("howler.status:open") == "Elasticsearch rejected the query: [hit-1] Bad"
    hit_index.assert_called_once_with("howler.status:open", ai_service.datastore().hit.name, "__text__", None)

    hit_index.side_effect = ConnectionError("cluster unavailable")
    with pytest.raises(RecoverableError, match="Elasticsearch is unavailable"):
        ai_service.validate_lucene_query("howler.status:open")


def test_generate_query_stops_when_elasticsearch_is_unavailable_unless_time_ran_out(monkeypatch, provider, hit_index):
    calls, replies = provider
    replies.append(VALID)
    hit_index.side_effect = ConnectionError("cluster unavailable")

    with pytest.raises(RecoverableError):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")
    assert len(calls) == 1

    # An Elasticsearch request interrupted by the deadline means the time limit was reached
    now = [100.0]
    monkeypatch.setattr(ai_service.time, "monotonic", lambda: now[0])

    def times_out(*_, **__):
        now[0] += 60
        raise ConnectionError("request timed out")

    hit_index.side_effect = times_out
    with pytest.raises(InvalidDataException, match="within 60 seconds"):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")

    monkeypatch.setattr(ai_service, "_hit_fields", Mock(side_effect=ConnectionError("cluster unavailable")))
    with pytest.raises(RecoverableError):
        ai_service._load_hit_fields(time.monotonic() + 5)


def test_field_lookup_stops_at_the_deadline(monkeypatch, provider):
    use_settings(monkeypatch, timeout_seconds=1)
    monkeypatch.setattr(ai_service, "_hit_fields", lambda: time.sleep(3))
    with pytest.raises(InvalidDataException, match="within 1 seconds"):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")
    assert not provider[0]


def test_lucene_generation_can_be_enabled_without_ai_triage():
    assert not AITriage(endpoint="https://ai.invalid/chat", model="m", lucene={"enabled": True}).enabled

    # Query generation can use a model of its own, and doesn't use the AI triage system prompt
    assert AITriage(endpoint="https://ai.invalid/chat", system_prompt=" ", lucene={"enabled": True, "model": "m"})

    # A blank override is unset, so the same model applies when validating and sending requests
    assert (
        AITriage(endpoint="https://ai.invalid/chat", model="m", lucene={"enabled": True, "model": " "}).lucene.model
        is None
    )

    with pytest.raises(ValueError, match="endpoint is required"):
        AITriage(lucene={"enabled": True})
    with pytest.raises(ValueError, match="model is required"):
        AITriage(endpoint="https://ai.invalid/chat", lucene={"enabled": True})


def test_hit_fields_lists_the_indexed_fields_and_every_namespace(monkeypatch):
    # Only one index behind the hit alias is read, which maps no label when it was rolled over before the first one
    fields = {
        "howler.status": {"indexed": True, "type": "keyword", "values": ["resolved", "open"]},
        "howler.dossier.content": {"indexed": False, "type": "keyword", "values": None},
    }
    monkeypatch.setattr(ai_service, "datastore", lambda: Mock(hit=Mock(model_class=Hit, fields=lambda **_: fields)))
    listed, namespaces = hit_fields()
    assert (listed["howler.status"], listed["labels"]) == ("enum[open|resolved]", "keyword")
    assert "howler.dossier.content" not in listed
    assert {"labels", "container.labels", "howler.comment.reactions"} <= namespaces

    # Fields mapped while Howler runs are listed by the next request
    fields["howler.added"] = {"indexed": True, "type": "date", "values": None}
    assert hit_fields()[0]["howler.added"] == "date"


@pytest.mark.parametrize(
    ("answer", "parsed"),
    [
        ('```json\n{"query": "a:\\"b c```\\"", "explanation": " Why. "}\n```', ('a:"b c```"', "Why.")),
        # Other text, such as a corrected object, makes the query the model means unclear
        ('Query:\n```json\n{"query": "a:b", "explanation": "Why."}\n```', ("", "")),
        ('{"query": "a:b", "explanation": "Why."} {"query": "a:c", "explanation": "Fixed."}', ("", "")),
        # Unescaped quotes make the object invalid, so the model is asked again
        ('{"query": "a:"b c"", "explanation": "Why."}', ("", "")),
        ('{"query": ["a:b"]}', ("", "")),
        ('["a:b"]', ("", "")),
        ("No JSON", ("", "")),
    ],
)
def test_parse_answer_reads_one_json_object_alone(answer, parsed):
    assert ai_service._parse_answer(answer) == parsed


def test_requests_share_the_field_lookup_in_progress_instead_of_queueing_another(monkeypatch):
    release = threading.Event()
    lookup = Mock(side_effect=lambda: release.wait(5) and FIELDS)
    monkeypatch.setattr(ai_service, "_hit_fields", lookup)

    with pytest.raises(TimeoutError):
        ai_service._load_hit_fields(time.monotonic() + 0.1)
    threading.Timer(0.1, release.set).start()

    # The next request waits for the lookup the timed out request left running, instead of queueing another
    assert ai_service._load_hit_fields(time.monotonic() + 5) == FIELDS
    assert lookup.call_count == 1


def test_validation_stops_waiting_at_the_deadline(hit_index):
    released = threading.Event()
    # As when Elasticsearch's name resolution hangs, which its request timeout doesn't bound
    hit_index.side_effect = lambda *_: released.wait(5) and {"valid": True}
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            ai_service._validate_in_time("howler.status:open", start + 0.2)
        assert time.monotonic() - start < 2
    finally:
        released.set()
