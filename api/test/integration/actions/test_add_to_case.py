import json
from collections.abc import Generator
from typing import Any, cast
from uuid import uuid4

import pytest

from howler.datastore.howler_store import HowlerDatastore
from howler.models.case import Case
from howler.sample_data.random_data import create_hits, wipe_cases, wipe_hits
from test.conftest import get_api_data
from test.utils.polling import poll_until


def _make_case(title: str) -> dict:
    return {
        "title": title,
        "summary": "Integration test case for add_to_case action.",
    }


def _execute(session, host, query: str, case_id: str, destination: str | None = None):
    data: dict = {"case_id": case_id}
    if destination is not None:
        data["destination"] = destination

    req = {
        "request_id": str(uuid4()),
        "query": query,
        "operations": [
            {
                "operation_id": "add_to_case",
                "data_json": json.dumps(data),
            }
        ],
    }
    return get_api_data(
        session,
        f"{host}/api/v1/action/execute",
        method="POST",
        data=json.dumps(req),
    )


def _wait_for_case_items(datastore: HowlerDatastore, case_id: str, hit_ids: list[str]) -> Case:
    """Poll until every expected hit is visible on the case."""
    datastore.case.commit()
    case: Case | None = None

    def all_hits_added() -> bool:
        nonlocal case
        case = datastore.case.get(case_id)  # pyright: ignore[reportUnknownMemberType]
        if case is None:
            return False
        actual_hit_ids = {item.value for item in case.items if item.type == "hit"}
        return set(hit_ids) <= actual_hit_ids

    poll_until(
        all_hits_added,
        timeout=5.0,
        interval=0.1,
        description=f"case {case_id} to contain hits {hit_ids}",
    )
    assert case is not None
    return case


@pytest.fixture(scope="module")
def datastore(datastore_connection):
    ds = datastore_connection

    try:
        wipe_hits(ds)
        wipe_cases(ds)
        create_hits(ds, hit_count=2)

        ds.hit.commit()
        ds.case.commit()

        yield ds
    finally:
        wipe_hits(ds)
        wipe_cases(ds)


@pytest.fixture()
def test_case(datastore: HowlerDatastore, login_session) -> Generator[Case, None, None]:
    """Create a fresh case for each test and clean it up afterward."""
    session, host = login_session

    resp = get_api_data(
        session,
        f"{host}/api/v2/case",
        method="POST",
        data=json.dumps(_make_case("add_to_case integration test case")),
    )
    case_id = resp["case_id"]

    datastore.case.commit()

    yield datastore.case.get(case_id)

    datastore.case.delete(case_id)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_add_to_case_happy_path(datastore: HowlerDatastore, login_session, test_case: Case):
    """Hits matching the query are successfully added to the case."""
    session, host = login_session

    resp = _execute(session, host, query="howler.id:*", case_id=test_case.case_id)

    reports = list(resp.values())
    assert len(reports) == 1
    report: list[dict[str, Any]] = reports[0]

    # At least one success report
    outcomes = {entry["outcome"] for entry in report}
    assert "success" in outcomes, f"Expected at least one success, got: {report}"

    for entry in report:
        assert "query" in entry
        assert "title" in entry
        assert "message" in entry

    successful_ids: list[str] = [
        hit.howler.id
        for entry in report
        if entry["outcome"] == "success"
        for hit in datastore.hit.search(cast(str, entry["query"]), rows=100)["items"]  # pyright: ignore[reportUnknownMemberType]
    ]
    updated = _wait_for_case_items(datastore, test_case.case_id, successful_ids)
    assert len(updated.items) > 0


def test_add_to_case_custom_path_and_template(datastore: HowlerDatastore, login_session, test_case: Case):
    """Items are placed at the specified destination path using the rendered template."""
    session, host = login_session

    # Take only the first hit to keep things deterministic
    first_hit = datastore.hit.search("howler.id:*", rows=1)["items"][0]
    query = f"howler.id:{first_hit.howler.id}"

    resp = _execute(
        session,
        host,
        query=query,
        case_id=test_case.case_id,
        destination="investigations/test/{{howler.id}}",
    )

    reports = list(resp.values())
    assert len(reports) == 1
    report = reports[0]

    success_entries = [e for e in report if e["outcome"] == "success"]
    assert len(success_entries) == 1

    updated = _wait_for_case_items(datastore, test_case.case_id, [first_hit.howler.id])
    matching = [item for item in updated.items if item.value == first_hit.howler.id]
    assert len(matching) == 1

    folders = {item.name: item for item in updated.items if item.type == "folder"}
    assert "investigations" in folders
    assert "test" in folders
    assert matching[0].name == first_hit.howler.id
    assert matching[0].parent == folders["test"].id


# ---------------------------------------------------------------------------
# Missing / invalid case_id
# ---------------------------------------------------------------------------


def test_add_to_case_missing_case_id(datastore: HowlerDatastore, login_session):
    """Omitting case_id returns an error outcome."""
    session, host = login_session

    req = {
        "request_id": str(uuid4()),
        "query": "howler.id:*",
        "operations": [
            {
                "operation_id": "add_to_case",
                "data_json": json.dumps({}),
            }
        ],
    }
    resp = get_api_data(
        session,
        f"{host}/api/v1/action/execute",
        method="POST",
        data=json.dumps(req),
    )

    for report in resp.values():
        assert len(report) == 1
        entry = report[0]
        assert entry["outcome"] == "error"
        assert "case_id" in entry["message"].lower() or "case id" in entry["message"].lower()


def test_add_to_case_invalid_case_id(datastore: HowlerDatastore, login_session):
    """A non-existent case_id returns an error outcome."""
    session, host = login_session

    resp = _execute(session, host, query="howler.id:*", case_id="00000000-0000-0000-0000-000000000000")

    for report in resp.values():
        assert len(report) == 1
        entry = report[0]
        assert entry["outcome"] == "error"
        assert "00000000-0000-0000-0000-000000000000" in entry["message"]


# ---------------------------------------------------------------------------
# Duplicate hit handling
# ---------------------------------------------------------------------------


def test_add_to_case_duplicate_hit(datastore: HowlerDatastore, login_session, test_case: Case):
    """Adding the same hit twice results in a skipped outcome on the second call."""
    session, host = login_session

    first_hit = datastore.hit.search("howler.id:*", rows=1)["items"][0]
    query = f"howler.id:{first_hit.howler.id}"

    # First add — should succeed
    resp1 = _execute(session, host, query=query, case_id=test_case.case_id)
    for report in resp1.values():
        outcomes = {e["outcome"] for e in report}
        assert "success" in outcomes

    _wait_for_case_items(datastore, test_case.case_id, [first_hit.howler.id])

    # Second add — same hit should be skipped
    resp2 = _execute(session, host, query=query, case_id=test_case.case_id)
    for report in resp2.values():
        outcomes = {e["outcome"] for e in report}
        assert "success" not in outcomes
        assert "skipped" in outcomes or "error" in outcomes
