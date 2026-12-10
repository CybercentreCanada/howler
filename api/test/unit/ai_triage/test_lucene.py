import copy
import re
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
USERS = [
    {"uname": "goose", "name": "Mister Goose", "email": "goose@howler.invalid"},
    {"uname": "user", "name": "Dwight Schrute", "email": "user@howler.invalid"},
]
ANALYST = User(
    {"uname": "goose", "name": "Mister Goose", "email": "goose@howler.invalid", "password": "x", "type": ["user"]}
)
VALID = "```lucene howler.status:open```\nOpen hits use howler.status."


@pytest.fixture(autouse=True)
def hit_index(monkeypatch):
    monkeypatch.setattr(ai_service, "_field_lookup", None)
    monkeypatch.setattr(ai_service, "_hit_fields", lambda: FIELDS)
    validate = Mock(return_value={"valid": True})
    monkeypatch.setattr(ai_service.lucene_service, "explain_query", validate)

    def search_users(q, **_):
        if q.startswith("__text__:"):
            # Stand in for Elasticsearch's fuzzy match with a substring match on the username and name
            words = re.findall(r"(\w+)(?:~\d)?", q.removeprefix("__text__:"))
            items = [u for u in USERS if any(w in f"{u['uname']} {u['name']}".lower() for w in words)]
        else:
            attribute, _, value = q.partition(":")
            items = [u for u in USERS if u[attribute] == value.strip('"')]
        return Mock(body={"hits": {"total": {"value": len(items)}, "hits": [{"_source": u} for u in items[:1]]}})

    store = Mock()
    client = store.user.datastore.client
    client.options.return_value = client
    client.search.side_effect = search_users
    monkeypatch.setattr(ai_service, "datastore", lambda: store)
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
    """Answer with each reply in turn, recording the settings, prompt, and a copy of the data of each call."""
    calls: list[tuple[AITriage, str, dict]] = []
    replies: list[str] = []

    def generate(settings, token, system_prompt, data, deadline):
        assert token == "token"
        assert deadline == pytest.approx(time.monotonic() + settings.timeout_seconds, abs=1)
        calls.append((settings, system_prompt, copy.deepcopy(data)))
        return replies[min(len(calls), len(replies)) - 1]

    use_settings(monkeypatch)
    monkeypatch.setattr(ai_service, "generate", generate)
    return calls, replies


def test_generate_query_sends_the_request_context_and_instructions(monkeypatch, provider):
    calls, replies = provider
    replies.append(VALID)
    use_settings(monkeypatch, instructions=" Prefer event.created. ")

    assert ai_service.generate_lucene_query(" open hits ", "timestamp:[now-1d TO now]", ANALYST, "token") == {
        "query": "howler.status:open",
        "explanation": "Open hits use howler.status.",
    }

    ((settings, system, data),) = calls
    assert (settings.model, settings.timeout_seconds) == ("query-model", 60)
    assert "(top level): labels.*, timestamp (date)\nhowler: assignment, status (enum[open|resolved])" in system
    assert system.endswith("\n\nAdditional instructions:\nPrefer event.created.")
    assert data == {
        "request": "open hits",
        "current_user": {"username": "goose", "name": "Mister Goose", "email": "goose@howler.invalid"},
        "current_query": "timestamp:[now-1d TO now]",
    }


def test_generate_query_sends_validation_errors_back_until_the_query_is_valid(provider):
    calls, replies = provider
    replies += ["No code block", "```lucene\nhowler.made_up:x\n```", VALID]

    assert ai_service.generate_lucene_query("open hits", "*:*", ANALYST, "token")["query"] == "howler.status:open"

    no_block = {"query": "", "error": "The answer did not contain a query in a ```lucene code block."}
    made_up = {
        "query": "howler.made_up:x",
        "error": "The query uses fields that don't exist: howler.made_up. Use only the listed fields.",
    }
    assert [data.get("rejected_attempts") for _, _, data in calls] == [None, [no_block], [no_block, made_up]]
    assert "current_query" not in calls[0][2]


def test_generate_query_gives_up_after_the_configured_attempts(monkeypatch, provider):
    calls, replies = provider
    replies.append("```lucene\nhowler.made_up:x\n```")
    use_settings(monkeypatch, max_attempts=2, max_error_chars=20)

    with pytest.raises(
        InvalidDataException,
        match=r"after 2 attempts\. Last problem: The query uses field\. Try rephrasing",
    ):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")

    assert len(calls) == 2


def test_generate_query_does_not_accept_answers_after_the_deadline(monkeypatch, provider):
    calls, replies = provider
    replies += ["No code block", VALID]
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

    assert [settings.timeout_seconds for settings, _, _ in calls] == [30, 10]


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ('howler.status:open AND labels.generic:"a b" AND _exists_:timestamp', None),
        ("*:*", None),
        ("", "The answer did not contain a query"),
        ("howler.status:open AND foo:bar AND label.x:y", "The query uses fields that don't exist: foo, label.x."),
        (
            '_exists_:(howler OR labels OR labels.x OR "howler.*" OR howler.made_up)',
            "fields that don't exist: howler.made_up.",
        ),
        (
            "_exists_:howler.* OR NOT _exists_:(howler.stat?)",
            'fields that don\'t exist: howler.* (quote field patterns in _exists_, as in _exists_:"howler.*", where '
            '* is the only wildcard), howler.stat? (quote field patterns in _exists_, as in _exists_:"howler.*", '
            "where * is the only wildcard).",
        ),
        # Elasticsearch reads anything but * literally in field names
        ('howler.stat\\?s:open AND _exists_:"howler.statu?"', "fields that don't exist: howler.stat?s, howler.statu?."),
        ('NOT howler.status:open AND -foo:"a:b" AND (bar:[1 TO 2] OR baz\\:qux)', "fields that don't exist: bar, foo."),
        (
            'howler.assignment:(goose OR goos~1 OR "goos") AND howler.votes.benign:me',
            "These users don't exist: goos in howler.assignment (the most similar user is goose); "
            "me in howler.votes.benign (no similar user exists).",
        ),
        ("howler.assignment:(goose OR unassigned OR us*) AND howler.votes.benign:user@howler.invalid", None),
        (
            'timestamp:{now-1d TO now] AND timestamp:["a]" TO b} AND howler.made_up:x',
            "fields that don't exist: howler.made_up.",
        ),
        (
            'howler.*:open AND howler.\\*:open AND __text__:x AND howler.assignment:goose^2 AND "a b"~2^3 '
            "AND howler.assignment:/(goos|gander)/",
            None,
        ),
        ("howler.made_up*:x", "fields that don't exist: howler.made_up*."),
        ("NOT howler.assignment:former AND -howler.votes.benign:(nobody) AND !(howler.assignment:ghost)", None),
        (
            "howler.votes.benign:(User@howler.invalid OR User@howler.*) AND NOT howler.votes.\\*:Me@howler.invalid",
            "Me@howler.invalid in howler.votes.* (emails are stored in lowercase, as in me@howler.invalid); "
            "User@howler.* in howler.votes.benign (emails are stored in lowercase, as in user@howler.*); "
            "User@howler.invalid in howler.votes.benign (emails are stored in lowercase, as in user@howler.invalid)",
        ),
        ("howler.assign\\*:goos", "goos in howler.assign* (the most similar user is goose)"),
    ],
)
def test_validate_query_checks_fields_and_users(query, error):
    result = ai_service.validate_lucene_query(query, FIELDS)

    assert result is None if error is None else error in result


def test_similar_user_only_sends_words_to_the_user_search():
    assert ai_service._similar_user('a") OR *:* dwight-schrute', "uname") == "user"
    client = ai_service.datastore().user.datastore.client
    assert client.search.call_args.kwargs["q"] == "__text__:(a OR or OR dwight~2 OR schrute~2)"


def test_validate_query_reports_elasticsearch_rejections_and_fails_when_it_is_unavailable(hit_index):
    hit_index.return_value = {"valid": False, "explanations": [{"error": "Cannot parse 'howler.status:(open AND'"}]}
    assert ai_service.validate_lucene_query("howler.status:open", FIELDS) == (
        "Elasticsearch rejected the query: Cannot parse 'howler.status:(open AND'"
    )

    hit_index.return_value = {"valid": True}
    ai_service.datastore().user.datastore.client.search.side_effect = ConnectionError("cluster unavailable")
    with pytest.raises(RecoverableError, match="Elasticsearch is unavailable"):
        ai_service.validate_lucene_query("howler.assignment:goos", FIELDS)

    hit_index.side_effect = ConnectionError("cluster unavailable")
    with pytest.raises(RecoverableError, match="Elasticsearch is unavailable"):
        ai_service.validate_lucene_query("howler.status:open", FIELDS)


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


def test_lookups_stop_at_the_deadline(monkeypatch, provider):
    client = ai_service.datastore().user.datastore.client
    now = time.monotonic()

    ai_service._unknown_users("howler.assignment:goos", FIELDS[0], deadline=now + 5)
    assert client.options.call_args.kwargs == {"request_timeout": pytest.approx(5, abs=1), "max_retries": 0}
    with pytest.raises(TimeoutError):
        ai_service._unknown_users("howler.assignment:goos", FIELDS[0], deadline=now - 1)

    use_settings(monkeypatch, timeout_seconds=1)
    monkeypatch.setattr(ai_service, "_hit_fields", lambda: time.sleep(3))
    with pytest.raises(InvalidDataException, match="within 1 seconds"):
        ai_service.generate_lucene_query("open hits", None, ANALYST, "token")
    assert not provider[0]


def test_lucene_generation_can_be_enabled_without_ai_triage():
    assert not AITriage(endpoint="https://ai.invalid/chat", model="m", lucene={"enabled": True}).enabled

    with pytest.raises(ValueError, match="endpoint is required"):
        AITriage(lucene={"enabled": True})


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
    ("block", "query"),
    [
        ("```lucene howler.status:open```", "howler.status:open"),
        ("```lucene\nhowler.status:open\n```", "howler.status:open"),
        ("```\nhowler.status:open\n```", "howler.status:open"),
        (
            "```lucene howler.status:open AND\nhowler.escalation:alert```",
            "howler.status:open AND\nhowler.escalation:alert",
        ),
        ("```howler.status:open AND\nhowler.escalation:alert```", "howler.status:open AND\nhowler.escalation:alert"),
    ],
)
def test_parse_answer_keeps_every_line_of_the_query(block, query):
    assert ai_service._parse_answer(f"Query: {block} Why.") == (query, "Query:  Why.")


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
            ai_service._validate_in_time("howler.status:open", FIELDS, start + 0.2)
        assert time.monotonic() - start < 2
    finally:
        released.set()
