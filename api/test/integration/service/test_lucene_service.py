import json
import time
from pathlib import Path
from typing import cast

import pytest

from howler.common import loader
from howler.common.logging import get_logger
from howler.datastore.howler_store import HowlerDatastore
from howler.odm import Model
from howler.odm.helper import generate_useful_hit
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import ai_service, lucene_service
from test.utils.queries import generate_lucene_query

logger = get_logger(__file__)


@pytest.fixture(scope="module")
def hit(datastore_connection):
    ds = datastore_connection

    hit_file_path = Path(__file__).parent / "hit.json"
    if not hit_file_path.exists():
        lookups = loader.get_lookups()
        users = ds.user.search("*:*")["items"]
        _hit = generate_useful_hit(lookups, [user["uname"] for user in users], prune_hit=False)

        with hit_file_path.open("w") as _file:
            json.dump(_hit.as_primitives(), _file)
    else:
        with hit_file_path.open("r") as _file:
            _hit = Hit(json.load(_file), ignore_extra_values=True)

    return _hit


@pytest.fixture(scope="module")
def queries():
    queries_file_path = Path(__file__).parent / "test_queries.txt"

    _queries = queries_file_path.read_text().strip().split("\n")

    return [query for query in _queries if query and not query.startswith("#")]


@pytest.fixture(scope="module")
def datastore(datastore_connection, hit):
    ds = datastore_connection

    ds.hit.save(hit.howler.id, hit)

    ds.hit.commit()

    yield ds


def test_lucene_match(datastore: HowlerDatastore, hit, queries):
    data = hit.as_primitives()

    logger.info("Executing saved test queries")
    named_queries = {str(idx): query for idx, query in enumerate(queries)}
    matched = lucene_service.match_queries([hit.howler.id], named_queries)[hit.howler.id]
    for idx, query in enumerate(queries):
        expected = datastore.hit.search(f"({query}) AND howler.id:{hit.howler.id}", rows=0)["total"] > 0
        assert (str(idx) in matched) == expected, f"Mismatch for saved query: {query}"

    logger.info("Executing randomly generated test queries")
    for c in range(3):
        query = generate_lucene_query(data, complexity=c * 20)

        if not query:
            continue

        logger.info("\tGenerated query: %s", query)
        matched_random = lucene_service.match_queries([hit.howler.id], {"q": query})[hit.howler.id]
        expected = datastore.hit.search(f"({query}) AND howler.id:{hit.howler.id}", rows=0)["total"] > 0
        assert ("q" in matched_random) == expected


def test_lucene_wildcard_with_spaces(datastore: HowlerDatastore):
    """Regression test for wildcard queries with escaped spaces."""
    powershell_hit: Hit = random_model_obj(cast(Model, Hit))
    powershell_hit.process.name = "powershell.exe"
    powershell_hit.process.command_line = "powershell.exe -EncodedCommand dGVzdA=="

    datastore.hit.save(powershell_hit.howler.id, powershell_hit)
    datastore.hit.commit()

    queries = {
        "name": r"process.name:powershell.exe",
        "or_fields": (
            r"(process.command_line:*\ -E\ * OR process.command_line:*\ -Enc\ *"
            r" OR process.command_line:*\ -EncodedCommand\ *) AND process.name:powershell.exe"
        ),
        "grouped_or": (
            r"process.command_line:(*\ -E\ * OR *\ -Enc\ * OR *\ -EncodedCommand\ *) AND process.name:powershell.exe"
        ),
    }

    matched = lucene_service.match_queries([powershell_hit.howler.id], queries)[powershell_hit.howler.id]
    for key, query in queries.items():
        es_result = datastore.hit.search(f"({query}) AND howler.id:{powershell_hit.howler.id}", rows=0)["total"] > 0
        assert (key in matched) == es_result


def test_lucene_and_not(datastore: HowlerDatastore):
    """Regression test for AND NOT / minus-prefix negation across multiple hits in one batch."""
    example_hit: Hit = random_model_obj(cast(Model, Hit))
    example_hit.howler.labels.assignments = ["example_label"]
    example_hit.howler.analytic = "TEST_ANALYTIC"
    example_hit.threat.technique.id = "T1001"
    example_hit.agent.id = "agent-example_label-001"
    example_hit.organization.name = "Example Corp"

    clean_hit: Hit = random_model_obj(cast(Model, Hit))
    clean_hit.howler.labels.assignments = []
    clean_hit.howler.analytic = "TEST_ANALYTIC"
    clean_hit.threat.technique.id = "T1001"
    clean_hit.agent.id = "agent-clean-002"
    clean_hit.organization.name = "Example Corp"

    datastore.hit.save(example_hit.howler.id, example_hit)
    datastore.hit.save(clean_hit.howler.id, clean_hit)
    datastore.hit.commit()

    queries = {
        "case1": "_exists_:threat.technique.id AND NOT howler.labels.assignments:example_label",
        "case2": "_exists_:agent.id AND _exists_:organization.name AND NOT howler.labels.assignments:example_label",
        "case3": (
            "_exists_:organization.name -howler.analytic:SOME_ANALYTIC"
            ' -organization.name:"GOC" -howler.labels.assignments:example_label'
        ),
    }

    matched_by_hit = lucene_service.match_queries([example_hit.howler.id, clean_hit.howler.id], queries)
    assert matched_by_hit[example_hit.howler.id] == set()
    assert matched_by_hit[clean_hit.howler.id] == {"case1", "case2", "case3"}


def test_lucene_case_sensitivity_and_negative_ranges(datastore: HowlerDatastore):
    """Regression test for field case-sensitivity, missing fields, zero values, and negative float ranges."""
    test_hit: Hit = random_model_obj(cast(Model, Hit))
    test_hit.threat.indicator.provider = "To"
    test_hit.howler.analytic = "Exploit Patcher"
    test_hit.labels["env_t"] = "prod"
    test_hit.event.risk_score = -440990.3408391987
    test_hit.event.count = 0
    test_hit.destination.user.name = None
    test_hit.destination.nat.port = None
    datastore.hit.save(test_hit.howler.id, test_hit)
    datastore.hit.commit()

    queries = {
        str(idx): query
        for idx, query in enumerate(
            [
                'threat.indicator.provider:("To" AND "to")',
                'threat.indicator.provider:"To"',
                'threat.indicator.provider:"to"',
                'howler.analytic:("Exploit Patcher" AND "exploit patcher")',
                "labels.env_t:PROD",
                r"event.risk_score:\-440990.3408391987",
                "event.risk_score:[-500000 TO -400000]",
                "event.risk_score:[* TO 0]",
                "event.count:[0 TO 10]",
                "destination.user.name:*",
                "destination.nat.port:[0 TO 100]",
            ]
        )
    }
    matched = lucene_service.match_queries([test_hit.howler.id], queries)[test_hit.howler.id]
    for key, query in queries.items():
        es_result = datastore.hit.search(f"({query}) AND howler.id:{test_hit.howler.id}", rows=0)["total"] > 0
        assert (key in matched) == es_result, f"Mismatch for query: {query}"


def test_lucene_malformed_query_does_not_break_valid_queries(datastore: HowlerDatastore):
    """A malformed query in the same batch must not prevent valid queries from matching."""
    test_hit: Hit = random_model_obj(cast(Model, Hit))
    test_hit.howler.analytic = "MalformedBatchTest"
    datastore.hit.save(test_hit.howler.id, test_hit)
    datastore.hit.commit()

    matched = lucene_service.match_queries(
        [test_hit.howler.id],
        {
            "valid": "howler.analytic:MalformedBatchTest",
            "broken": "howler.analytic:[unclosed",
            "miss": "howler.analytic:SomethingElse",
        },
    )
    assert matched[test_hit.howler.id] == {"valid"}


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ('howler.analytic:"Some Analytic" AND howler.status:open', None),
        ('source.ip:"2001:db8::1" OR source.ip:"10.0.0.1"', None),
        ('source.ip:"not-an-ip"', "'not-an-ip' is not an IP string literal"),
        ('howler.analytic:"Some Analytic" AND howler.status:(open AND', '"Some Analytic" AND howler.status:(open AND'),
        # Elasticsearch only reads a quoted _exists_ pattern as field names
        ('_exists_:"howler.stat*" AND howler.stat\\*:*', None),
        ("_exists_:howler.stat*", "quote field patterns in _exists_"),
        ("howler.stat\\?s:open", "fields that don't exist: howler.stat?s."),
        # Sent in the request body like searches, as Elasticsearch limits URLs to 4 KB
        ("howler.analytic:(" + " OR ".join(f'"Analytic {i}"' for i in range(250)) + ")", None),
        ("id:* AND howler.votes.benign:[aa@example.org TO zz@example.org]", None),
        ("howler.status:closed", "closed in howler.status (not one of its listed values)"),
        ("howler.status:>=open AND howler.votes.benign:/[A-Za-z]+/", None),
    ],
)
def test_validation_error_checks_the_query_as_searched(datastore: HowlerDatastore, query, error):
    deadline = time.monotonic() + 10
    result = ai_service.validate_lucene_query(query, ai_service._load_hit_fields(deadline), deadline)

    assert result is None if error is None else error in result
