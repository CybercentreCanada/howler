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
MADE_UP = '{"query": "howler.made_up:x", "explanation": "Made up."}'
MALFORMED = 'The answer must be a JSON object with "query" and "explanation" strings, escaped as JSON requires.'


def explained(explanation):
    return {"valid": True, "explanations": [{"valid": True, "explanation": explanation}]}


@pytest.fixture(autouse=True)
def hit_index(monkeypatch):
    monkeypatch.setattr(ai_service, "_field_lookup", None)
    monkeypatch.setattr(ai_service, "_hit_fields", lambda: FIELDS)
    # Elasticsearch explains a search of a field that isn't mapped as matching no hit
    validate = Mock(
        side_effect=lambda q, *_: explained(
            'MatchNoDocsQuery("unmapped field:howler.made_up")' if "made_up" in q else q
        )
    )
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
    replies += ["No JSON", MADE_UP, '{"query": "howler.status:open"}', VALID]
    use_settings(monkeypatch, max_attempts=4)

    assert ai_service.generate_lucene_query("open hits", "*:*", ANALYST, "token")["query"] == "howler.status:open"

    no_json = {"query": "", "error": MALFORMED}
    made_up = {
        "query": "howler.made_up:x",
        "error": "The query uses fields that don't exist: howler.made_up. Use only the listed fields.",
    }
    unexplained = {"query": "howler.status:open", "error": MALFORMED}
    assert [data.get("rejected_attempts") for _, _, data, _ in calls] == [
        None,
        [no_json],
        [no_json, made_up],
        [no_json, made_up, unexplained],
    ]
    assert "current_query" not in calls[0][2]
    # Only answers with a query and an explanation are validated with Elasticsearch
    assert hit_index.call_count == 2


def test_generate_query_gives_up_after_the_configured_attempts(monkeypatch, provider):
    calls, replies = provider
    replies.append(MADE_UP)
    use_settings(monkeypatch, max_attempts=2, max_error_chars=20)

    with pytest.raises(
        InvalidDataException,
        match=r"after 2 attempts\. Last problem: The query uses field\. Try rephrasing",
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


@pytest.mark.parametrize(
    ("explanation", "error"),
    [
        ("+howler.status:open +ConstantScore(FieldExistsQuery [field=id])", None),
        (
            '+MatchNoDocsQuery("unmapped fields [howler.made_up, labels.x]") -MatchNoDocsQuery("unmapped field:foo")',
            "The query uses fields that don't exist: foo, howler.made_up, labels.x. Use only the listed fields.",
        ),
    ],
)
def test_validate_query_reports_the_fields_elasticsearch_did_not_find(hit_index, explanation, error):
    hit_index.side_effect = [explained(explanation)]

    assert ai_service.validate_lucene_query("query") == error


def test_validate_query_reports_elasticsearch_rejections_and_fails_when_it_is_unavailable(hit_index):
    hit_index.side_effect = [{"valid": False, "explanations": [{"error": "Cannot parse 'howler.status:(open AND'"}]}]
    assert ai_service.validate_lucene_query("howler.status:open") == (
        "Elasticsearch rejected the query: Cannot parse 'howler.status:(open AND'"
    )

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


def test_hit_fields_lists_the_currently_mapped_indexed_fields_namespaces_and_enum_values(monkeypatch):
    fields = {
        "howler.status": {"indexed": True, "type": "keyword", "values": ["resolved", "open"]},
        "howler.dossier.content": {"indexed": False, "type": "keyword", "values": None},
    }
    monkeypatch.setattr(ai_service, "datastore", lambda: Mock(hit=Mock(model_class=Hit, fields=lambda **_: fields)))
    assert hit_fields() == ({"howler.status": "enum[open|resolved]"}, frozenset())

    # Fields mapped while Howler runs, such as the first labels, are listed by the next request
    fields["labels"] = {"indexed": True, "type": "keyword", "values": None}
    assert hit_fields() == ({"howler.status": "enum[open|resolved]", "labels": "keyword"}, frozenset({"labels"}))


@pytest.mark.parametrize(
    ("answer", "parsed"),
    [
        (
            '{"query": "howler.analytic:tick``` AND howler.status:open", "explanation": "Why."}',
            ("howler.analytic:tick``` AND howler.status:open", "Why."),
        ),
        ('Query:\n```json\n{"query": "a:\\"b c\\"", "explanation": " Why. "}\n``` {x}', ('a:"b c"', "Why.")),
        # Unescaped quotes make the object invalid, so the model is asked again
        ('{"query": "a:"b c"", "explanation": "Why."}', ("", "")),
        ('{"query": ["a:b"]}', ("", "")),
        ("No JSON", ("", "")),
    ],
)
def test_parse_answer_reads_the_first_json_object(answer, parsed):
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
