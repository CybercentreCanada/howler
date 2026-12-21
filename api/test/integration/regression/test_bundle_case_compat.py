"""Legacy Bundle contracts exercised through the Case-backed compatibility API."""

import base64
import json
from collections.abc import Callable
from typing import Any, cast
from uuid import uuid4

import pytest
import requests

from howler.datastore.howler_store import HowlerDatastore
from howler.odm import random_data
from howler.odm.models.case import Case
from howler.odm.models.hit import Hit
from test import conftest
from test.utils.polling import poll_until

LoginSession = tuple[Any, str]
create_hits: Callable[..., Any] = cast(Any, random_data.create_hits)
get_api_data: Callable[..., Any] = cast(Any, conftest.get_api_data)
wipe_cases: Callable[..., Any] = cast(Any, random_data.wipe_cases)
wipe_hits: Callable[..., Any] = cast(Any, random_data.wipe_hits)


def _make_hit(analytic: str = "compat-analytic", detection: str = "compat-detection") -> dict[str, Any]:
    """Return a minimal hit with a unique ID."""
    return {
        "howler": {
            "id": str(uuid4()),
            "analytic": analytic,
            "detection": detection,
            "hash": "ab" * 32,
            "score": "0",
        },
    }


def _post_children(session: Any, host: str, count: int = 2, refresh: str | None = None) -> list[str]:
    """Create standalone Hits through the public API and return their IDs."""
    params = {"refresh": refresh} if refresh is not None else None
    response = get_api_data(
        session,
        f"{host}/api/v1/hit/",
        params=params,
        method="POST",
        data=json.dumps([_make_hit(analytic=f"child-{i}") for i in range(count)]),
    )
    return [str(hit["howler"]["id"]) for hit in response["valid"]]


def _post_bundle(
    session: Any,
    host: str,
    bundle_data: dict[str, Any] | None = None,
    child_ids: list[str] | None = None,
    refresh: str | None = None,
) -> Any:
    """Call the deprecated create endpoint and return its raw response."""
    params = {"refresh": refresh} if refresh is not None else None
    return get_api_data(
        session,
        f"{host}/api/v1/hit/bundle",
        params=params,
        method="POST",
        data=json.dumps({"bundle": bundle_data or _make_hit(), "hits": child_ids or []}),
        raw=True,
    )


def _post_bundle_via_tool(session: Any, host: str, child_count: int = 2) -> Any:
    """Ingest one legacy bundle and its children through the public tool API."""
    field_map = {
        "analytic": ["howler.analytic"],
        "detection": ["howler.detection"],
        "hash": ["howler.hash"],
        "is_bundle": ["howler.is_bundle"],
    }
    bundle_row = {
        "analytic": "tool-bundle-analytic",
        "detection": "tool-bundle-detection",
        "hash": uuid4().hex * 2,
        "is_bundle": True,
    }
    children = [
        {
            "analytic": f"tool-child-{i}",
            "detection": f"tool-child-detection-{i}",
            "hash": uuid4().hex * 2,
        }
        for i in range(child_count)
    ]
    return get_api_data(
        session,
        f"{host}/api/v1/tools/bundle-compat-test-tool/hits",
        method="POST",
        data=json.dumps({"map": field_map, "hits": [bundle_row, *children]}),
        raw=True,
    )


def _execute_bundle_action(session: Any, host: str, operation_id: str, query: str, bundle_id: str) -> dict[str, Any]:
    """Execute a deprecated Bundle action through the public action endpoint."""
    request = {
        "request_id": str(uuid4()),
        "query": query,
        "operations": [
            {
                "operation_id": operation_id,
                "data_json": json.dumps({"bundle_id": bundle_id}),
            }
        ],
    }
    return get_api_data(
        session,
        f"{host}/api/v1/action/execute",
        method="POST",
        data=json.dumps(request),
    )


def _case_has_hits(datastore: HowlerDatastore, case_id: str, hit_ids: set[str]) -> bool:
    case = _get_case(datastore, case_id)
    if case is None:
        return False
    case_hit_ids = {item.value for item in case.items if item.type == "hit"}
    return hit_ids.issubset(case_hit_ids)


def _case_lacks_hits(datastore: HowlerDatastore, case_id: str, hit_ids: set[str]) -> bool:
    case = _get_case(datastore, case_id)
    if case is None:
        return False
    case_hit_ids = {item.value for item in case.items if item.type == "hit"}
    return hit_ids.isdisjoint(case_hit_ids)


def _get_case(datastore: HowlerDatastore, case_id: str) -> Case | None:
    return cast(Any, datastore.case).get(case_id)


def _get_hit(datastore: HowlerDatastore, hit_id: str) -> Hit | None:
    return cast(Any, datastore.hit).get(hit_id, as_obj=True)


def _hit_exists(datastore: HowlerDatastore, hit_id: str) -> bool:
    return cast(Any, datastore.hit).exists(hit_id)


@pytest.fixture(scope="module")
def datastore(datastore_connection: HowlerDatastore):
    datastore = datastore_connection
    try:
        wipe_hits(datastore)
        wipe_cases(datastore)
        create_hits(datastore, hit_count=5)
        datastore.hit.commit()
        datastore.case.commit()
        yield datastore
    finally:
        wipe_hits(datastore)
        wipe_cases(datastore)
        datastore.hit.commit()
        datastore.case.commit()


@pytest.fixture(scope="module")
def shared_bundle(datastore: HowlerDatastore, host: str) -> tuple[dict[str, Any], list[str]]:
    """Create one bundle reused by read-only and non-mutating rejection tests."""
    with requests.Session() as session:
        session.headers.update({"Authorization": f"Basic {base64.b64encode(b'admin:devkey:admin').decode('utf-8')}"})
        children = _post_children(session, host, count=1, refresh="true")
        response = _post_bundle(session, host, child_ids=children, refresh="true")
        assert response.status_code == 201
        return cast(dict[str, Any], response.json()["api_response"]), children


def test_create_bundle_contract_and_deprecation(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    children = _post_children(session, host, count=2, refresh="true")
    bundle_data = _make_hit(analytic="contract-analytic", detection="contract-detection")

    response = _post_bundle(session, host, bundle_data=bundle_data, child_ids=children)

    assert response.status_code == 201
    assert response.headers.get("Deprecation") == "true"
    assert "2027" in response.headers.get("Sunset", "")
    body = response.json()
    assert "api_response" in body
    assert "api_error_message" in body
    assert "api_status_code" in body

    result = body["api_response"]
    howler = result["howler"]
    assert isinstance(howler["id"], str)
    assert howler["analytic"] == "contract-analytic"
    assert howler["detection"] == "contract-detection"
    assert "hash" in howler
    assert "status" in howler
    assert howler["is_bundle"] is True
    assert isinstance(howler["hits"], list)
    assert set(howler["hits"]) == set(children)
    assert isinstance(howler["bundle_size"], int)
    assert howler["bundle_size"] == len(children)
    assert "_deprecation" in result
    assert "_case_id" in result


def test_create_bundle_persists_case_and_related_hits(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    children = _post_children(session, host, count=2, refresh="true")
    bundle_data = _make_hit(analytic="MyAnalytic", detection="MyDetection")

    result = _post_bundle(session, host, bundle_data=bundle_data, child_ids=children, refresh="true").json()[
        "api_response"
    ]
    root_id = result["howler"]["id"]
    case_id = result["_case_id"]

    case = _get_case(datastore, case_id)
    assert case is not None
    assert case.title == "MyAnalytic - MyDetection"
    case_hit_ids = {item.value for item in case.items if item.type == "hit"}
    assert {root_id, *children}.issubset(case_hit_ids)
    root_hit = _get_hit(datastore, root_id)
    assert root_hit is not None
    assert case_id in root_hit.howler.related
    for child_id in children:
        child_hit = _get_hit(datastore, child_id)
        assert child_hit is not None
        assert case_id in child_hit.howler.related
    assert _hit_exists(datastore, root_id)


def test_create_bundle_root_is_fetchable_through_hit_api(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, _ = shared_bundle
    root_id = str(bundle["howler"]["id"])

    hit = get_api_data(session, f"{host}/api/v1/hit/{root_id}")

    assert hit["howler"]["id"] == root_id
    assert "analytic" in hit["howler"]
    assert "detection" in hit["howler"]
    assert "status" in hit["howler"]
    assert hit["howler"]["related"]


def test_create_bundle_rejects_missing_bundle_key(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle",
        method="POST",
        data=json.dumps({"hits": []}),
        raw=True,
    )

    assert response.status_code == 400


def test_create_bundle_rejects_invalid_body(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle",
        method="POST",
        data=json.dumps([1, 2, 3]),
        raw=True,
    )

    assert response.status_code == 400


def test_create_bundle_rejects_zero_children(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    assert _post_bundle(session, host, child_ids=[]).status_code == 400


def test_create_bundle_skips_nonexistent_child(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = _post_bundle(session, host, child_ids=["nonexistent-child-id"])

    assert response.status_code == 201
    howler = response.json()["api_response"]["howler"]
    assert "nonexistent-child-id" not in howler["hits"]
    assert howler["bundle_size"] == 0


def test_create_bundle_rejects_bundle_as_child(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, _ = shared_bundle
    inner_id = str(bundle["howler"]["id"])

    response = _post_bundle(session, host, child_ids=[inner_id])

    assert response.status_code == 400


def test_tool_bundle_ingestion_contract_and_case_link(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = _post_bundle_via_tool(session, host, child_count=2)

    assert response.status_code == 201
    body = cast(dict[str, Any], response.json())
    entries = cast(list[dict[str, Any]], body["api_response"])
    assert isinstance(entries, list)
    assert len(entries) == 3
    for entry in entries:
        assert "id" in entry
        assert isinstance(entry["id"], str)
        assert "error" in entry
        assert entry["error"] is None

    warnings = body.get("api_warning", [])
    assert any("deprecated" in warning.lower() or "bundle" in warning.lower() for warning in warnings), (
        f"Expected a deprecation warning in response, got: {warnings}"
    )
    case_ids: set[str] = {str(entry["_case_id"]) for entry in entries if entry.get("_case_id")}
    assert case_ids
    datastore.hit.commit()
    datastore.case.commit()
    case = _get_case(datastore, next(iter(case_ids)))
    assert case is not None
    assert len(case.items) >= 3


def test_tool_rejects_multiple_bundle_rows(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    payload = {
        "map": {
            "analytic": ["howler.analytic"],
            "hash": ["howler.hash"],
            "is_bundle": ["howler.is_bundle"],
        },
        "hits": [
            {"analytic": "bundle-1", "hash": "ab" * 32, "is_bundle": True},
            {"analytic": "bundle-2", "hash": "cd" * 32, "is_bundle": True},
        ],
    }

    response = get_api_data(
        session,
        f"{host}/api/v1/tools/multi-bundle-compat-test/hits",
        method="POST",
        data=json.dumps(payload),
        raw=True,
    )

    assert response.status_code == 400


def test_add_bundle_hits_contract_and_deprecation(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    initial = _post_children(session, host, count=1, refresh="true")
    bundle_id = _post_bundle(session, host, child_ids=initial, refresh="true").json()["api_response"]["howler"]["id"]
    additional = _post_children(session, host, count=2, refresh="true")

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="PUT",
        data=json.dumps(additional),
        raw=True,
    )

    assert response.status_code == 200
    assert response.headers.get("Deprecation") == "true"
    howler = response.json()["api_response"]["howler"]
    assert howler["is_bundle"] is True
    assert isinstance(howler["hits"], list)
    assert isinstance(howler["bundle_size"], int)
    assert howler["bundle_size"] == 3
    assert set(howler["hits"]) == {*initial, *additional}


def test_add_duplicate_bundle_hit_returns_conflict(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, children = shared_bundle
    bundle_id = str(bundle["howler"]["id"])

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="PUT",
        data=json.dumps(children),
        raw=True,
    )

    assert response.status_code == 409


def test_add_bundle_rejects_invalid_body(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, _ = shared_bundle
    bundle_id = str(bundle["howler"]["id"])

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="PUT",
        data=json.dumps({"not": "a list"}),
        raw=True,
    )

    assert response.status_code == 400


def test_add_to_nonexistent_bundle_returns_not_found(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/does-not-exist",
        method="PUT",
        data=json.dumps(["some-id"]),
        raw=True,
    )

    assert response.status_code == 404


def test_add_bundle_rejects_bundle_as_child(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    nested, _ = shared_bundle
    nested_bundle = str(nested["howler"]["id"])
    parent_children = _post_children(session, host, count=1, refresh="true")
    parent_bundle = _post_bundle(session, host, child_ids=parent_children, refresh="true").json()["api_response"][
        "howler"
    ]["id"]

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{parent_bundle}",
        method="PUT",
        data=json.dumps([nested_bundle]),
        raw=True,
    )

    assert response.status_code == 400


def test_add_to_plain_hit_converts_it_to_bundle(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    plain = _make_hit(analytic="convert-me")
    plain_id = get_api_data(
        session,
        f"{host}/api/v1/hit/",
        params={"refresh": "true"},
        method="POST",
        data=json.dumps([plain]),
    )["valid"][0]["howler"]["id"]
    children = _post_children(session, host, count=1, refresh="true")

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{plain_id}",
        method="PUT",
        data=json.dumps(children),
        raw=True,
    )

    assert response.status_code == 200
    howler = response.json()["api_response"]["howler"]
    assert howler["is_bundle"] is True
    assert set(howler["hits"]) == set(children)


def test_remove_bundle_hit_contract_and_deprecation(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    children = _post_children(session, host, count=3, refresh="true")
    bundle_id = _post_bundle(session, host, child_ids=children, refresh="true").json()["api_response"]["howler"]["id"]
    to_remove = children[:1]

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="DELETE",
        data=json.dumps(to_remove),
        raw=True,
    )

    assert response.status_code == 200
    assert response.headers.get("Deprecation") == "true"
    howler = response.json()["api_response"]["howler"]
    assert isinstance(howler["hits"], list)
    assert set(howler["hits"]) == set(children[1:])
    assert howler["bundle_size"] == 2
    assert howler["is_bundle"] is True


def test_remove_all_bundle_hits_with_wildcard(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    children = _post_children(session, host, count=2, refresh="true")
    bundle_id = _post_bundle(session, host, child_ids=children, refresh="true").json()["api_response"]["howler"]["id"]

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="DELETE",
        data=json.dumps(["*"]),
        raw=True,
    )

    assert response.status_code == 200
    howler = response.json()["api_response"]["howler"]
    assert howler["hits"] == []
    assert howler["bundle_size"] == 0
    assert howler["is_bundle"] is False


def test_remove_bundle_rejects_invalid_body(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, _ = shared_bundle
    bundle_id = str(bundle["howler"]["id"])

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        method="DELETE",
        data=json.dumps("not a list"),
        raw=True,
    )

    assert response.status_code == 400


def test_remove_from_non_bundle_hit_returns_bad_request(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    plain = _make_hit(analytic="plain-hit")
    plain_id = get_api_data(
        session,
        f"{host}/api/v1/hit/",
        params={"refresh": "true"},
        method="POST",
        data=json.dumps([plain]),
    )["valid"][0]["howler"]["id"]

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{plain_id}",
        method="DELETE",
        data=json.dumps(["some-child"]),
        raw=True,
    )

    assert response.status_code == 400


def test_remove_from_nonexistent_bundle_returns_not_found(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/does-not-exist",
        method="DELETE",
        data=json.dumps(["some-id"]),
        raw=True,
    )

    assert response.status_code == 404


def test_add_to_bundle_action_updates_case(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    initial = _post_children(session, host, count=1, refresh="true")
    bundle = _post_bundle(session, host, child_ids=initial, refresh="true").json()["api_response"]
    children = _post_children(session, host, count=2, refresh="true")
    query = f"howler.id:({' OR '.join(children)})"

    response = _execute_bundle_action(session, host, "add_to_bundle", query, bundle["howler"]["id"])

    entries = [entry for report in response.values() for entry in report]
    assert "success" in {entry["outcome"] for entry in entries}
    poll_until(
        lambda: _case_has_hits(datastore, bundle["_case_id"], set(children)),
        description="added child Hits in the backing Case",
    )


@pytest.mark.parametrize("bundle_id", ["", "does-not-exist-bundle"])
def test_add_to_bundle_action_reports_errors(datastore: HowlerDatastore, login_session: LoginSession, bundle_id: str):
    session, host = login_session

    response = _execute_bundle_action(session, host, "add_to_bundle", "howler.id:*", bundle_id)

    entries = [entry for report in response.values() for entry in report]
    assert entries
    assert all(entry["outcome"] == "error" for entry in entries)


def test_remove_from_bundle_action_updates_case(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    children = _post_children(session, host, count=3, refresh="true")
    bundle = _post_bundle(session, host, child_ids=children, refresh="true").json()["api_response"]
    to_remove = children[0]

    response = _execute_bundle_action(
        session,
        host,
        "remove_from_bundle",
        f"howler.id:{to_remove}",
        bundle["howler"]["id"],
    )

    entries = [entry for report in response.values() for entry in report]
    assert "success" in {entry["outcome"] for entry in entries}
    poll_until(
        lambda: _case_lacks_hits(datastore, bundle["_case_id"], {to_remove}),
        description="removed child Hit from the backing Case",
    )


@pytest.mark.parametrize("bundle_id", ["", "does-not-exist-bundle"])
def test_remove_from_bundle_action_reports_errors(
    datastore: HowlerDatastore, login_session: LoginSession, bundle_id: str
):
    session, host = login_session

    response = _execute_bundle_action(session, host, "remove_from_bundle", "howler.id:*", bundle_id)

    entries = [entry for report in response.values() for entry in report]
    assert entries
    assert all(entry["outcome"] == "error" for entry in entries)


def test_bundle_create_add_remove_lifecycle(datastore: HowlerDatastore, login_session: LoginSession):
    session, host = login_session
    initial = _post_children(session, host, count=2, refresh="true")

    response = _post_bundle(session, host, child_ids=initial, refresh="true")
    assert response.status_code == 201
    body = response.json()["api_response"]
    bundle_id = body["howler"]["id"]
    case_id = body["_case_id"]
    assert body["howler"]["is_bundle"] is True
    assert body["howler"]["bundle_size"] == 2
    assert set(body["howler"]["hits"]) == set(initial)

    additional = _post_children(session, host, count=2, refresh="true")
    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        params={"refresh": "true"},
        method="PUT",
        data=json.dumps(additional),
        raw=True,
    )
    assert response.status_code == 200
    all_children = [*initial, *additional]
    body = response.json()["api_response"]["howler"]
    assert body["is_bundle"] is True
    assert body["bundle_size"] == 4
    assert set(body["hits"]) == set(all_children)
    assert _case_has_hits(datastore, case_id, {bundle_id, *all_children})

    to_remove = initial[0]
    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        params={"refresh": "true"},
        method="DELETE",
        data=json.dumps([to_remove]),
        raw=True,
    )
    assert response.status_code == 200
    remaining = set(all_children) - {to_remove}
    body = response.json()["api_response"]["howler"]
    assert body["is_bundle"] is True
    assert body["bundle_size"] == len(remaining)
    assert set(body["hits"]) == remaining
    assert _case_lacks_hits(datastore, case_id, {to_remove})

    response = get_api_data(
        session,
        f"{host}/api/v1/hit/bundle/{bundle_id}",
        params={"refresh": "true"},
        method="DELETE",
        data=json.dumps(["*"]),
        raw=True,
    )
    assert response.status_code == 200
    body = response.json()["api_response"]["howler"]
    assert body["bundle_size"] == 0
    assert body["hits"] == []
    assert _hit_exists(datastore, bundle_id)


@pytest.mark.xfail(
    reason="howler.bundles ODM field was removed; children use howler.related Case back-references",
    strict=False,
)
def test_legacy_children_have_bundles_back_reference(
    shared_bundle: tuple[dict[str, Any], list[str]],
    login_session: LoginSession,
):
    session, host = login_session
    bundle, children = shared_bundle
    bundle_id = str(bundle["howler"]["id"])

    for child_id in children:
        hit = get_api_data(session, f"{host}/api/v1/hit/{child_id}")
        assert bundle_id in hit["howler"]["bundles"]
