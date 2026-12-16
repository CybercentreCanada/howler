from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from mergedeep.mergedeep import merge

from howler.common.exceptions import ForbiddenException, InvalidDataException, NotFoundException
from howler.datastore.howler_store import HowlerDatastore
from howler.models.dossier import Dossier
from howler.models.hit import Hit
from howler.sample_data.helper import create_users_with_username, generate_useful_dossier
from howler.sample_data.random_data import create_dossiers, wipe_dossiers
from howler.sample_data.randomizer import random_model_obj
from howler.services import dossier_service


@pytest.fixture(scope="module")
def datastore(datastore_connection):
    ds = datastore_connection
    try:
        create_dossiers(ds, num_dossiers=10)

        yield ds
    finally:
        wipe_dossiers(ds)


def test_exists(datastore: HowlerDatastore):
    existing_dossier_id = datastore.dossier.search("dossier_id:*", as_obj=True)["items"][0].dossier_id

    assert dossier_service.exists(existing_dossier_id)


def test_get_dossier(datastore: HowlerDatastore):
    existing_dossier_id = datastore.dossier.search("dossier_id:*", as_obj=True)["items"][0].dossier_id

    assert dossier_service.get_dossier(existing_dossier_id, as_odm=True).dossier_id == existing_dossier_id


def test_create_dossier(datastore: HowlerDatastore):
    users = datastore.user.search("uname:*")["items"]

    result = dossier_service.create_dossier(generate_useful_dossier(users).as_primitives(), username="admin")

    assert len(result.leads) > 0
    assert len(result.leads) < 4


def test_create_dossier_fails(datastore: HowlerDatastore):
    users = datastore.user.search("uname:*")["items"]

    example = generate_useful_dossier(users).as_primitives()

    with pytest.raises(InvalidDataException):
        dossier_service.create_dossier([], username="admin")

    with pytest.raises(InvalidDataException):
        bad_example = merge({}, example)
        del bad_example["title"]
        dossier_service.create_dossier(bad_example, username="admin")

    with pytest.raises(InvalidDataException):
        bad_example = merge({}, example)
        bad_example["query"] = "adjigvq34b895734no787888907089%^&%^&*%^&*%^&*%^&*kmlml,;;l,.[]"
        dossier_service.create_dossier(bad_example, username="admin")


def test_update_dossier_fails(datastore: HowlerDatastore):
    user = datastore.user.search("uname:admin")["items"][0]
    unauthorized_username = "dossier_test_unauthorized"
    create_users_with_username(datastore, [unauthorized_username])

    try:
        unauthorized_user = datastore.user.get(unauthorized_username, as_obj=True)

        with pytest.raises(NotFoundException):
            dossier_service.update_dossier("potatopotatopotato", {"title": "test"}, user).title == "test"

        existing_dossier: Dossier = datastore.dossier.search("type:personal", as_obj=True)["items"][0]

        with pytest.raises(ForbiddenException):
            dossier_service.update_dossier(existing_dossier.dossier_id, {"title": "test"}, unauthorized_user)

        existing_dossier = datastore.dossier.search("type:global", as_obj=True)["items"][0]
        with pytest.raises(ForbiddenException):
            dossier_service.update_dossier(existing_dossier.dossier_id, {"title": "test"}, unauthorized_user)

        user = datastore.user.search(f"uname:{existing_dossier.owner}")["items"][0]
        with pytest.raises(InvalidDataException):
            dossier_service.update_dossier(
                existing_dossier.dossier_id, {"query": "sdklfjnasdvrtvybnuiseybuniosertv897890['['[/]['/]"}, user
            )

        with pytest.raises(InvalidDataException) as exc:
            dossier_service.update_dossier(existing_dossier.dossier_id, {"test": "TEST"}, user)

        with pytest.raises(InvalidDataException):
            dossier_service.update_dossier(
                existing_dossier.dossier_id,
                {
                    "pivots": [
                        {
                            "label": {"en": "Bad Pivot", "fr": "Pivot invalide"},
                            "format": "link",
                            "value": "pivot.value",
                            "mappings": [],
                            "group": "//",
                        }
                    ]
                },
                user,
            )

        assert exc.match("can be updated")
    finally:
        datastore.user.delete(unauthorized_username)


def test_update_dossier(datastore: HowlerDatastore):
    user = datastore.user.search("uname:admin")["items"][0]
    existing_dossier_id = datastore.dossier.search("type:global", as_obj=True)["items"][0].dossier_id

    assert dossier_service.update_dossier(existing_dossier_id, {"title": "test"}, user).title == "test"


def test_update_dossier_allows_visibility_change_for_shared_dossier(datastore: HowlerDatastore):
    owner = datastore.user.search("uname:user")["items"][0]
    dossier = Dossier.model_validate(
        {
            "title": "Shared visibility test",
            "query": "howler.hash:*",
            "type": "global",
            "owner": owner.uname,
            "admins": ["huey"],
            "leads": [],
            "pivots": [],
        }
    )
    datastore.dossier.save(dossier.dossier_id, dossier)
    datastore.dossier.commit()

    try:
        updated_dossier = dossier_service.update_dossier(dossier.dossier_id, {"type": "personal"}, owner)

        assert updated_dossier.type == "personal"
        assert datastore.dossier.get(dossier.dossier_id, as_obj=True).type == "personal"
    finally:
        datastore.dossier.delete(dossier.dossier_id)
        datastore.dossier.commit()


def test_pivot_with_duplicates(datastore: HowlerDatastore):
    users = datastore.user.search("uname:*")["items"]

    dossier_odm = generate_useful_dossier(users)
    dossier_odm.pivots[0].mappings.append(dossier_odm.pivots[0].mappings[0])

    dossier = dossier_odm.as_primitives()

    with pytest.raises(InvalidDataException):
        dossier_service.create_dossier(dossier, username="admin")


def _index_test_hit(datastore: HowlerDatastore, **overrides: Any) -> dict[str, Any]:
    hit: Hit = random_model_obj(Hit)
    data = hit.as_primitives()
    data.pop("__index", None)
    merge(data, overrides)
    indexed_hit = Hit.model_validate(data)
    datastore.hit.save(indexed_hit.howler.id, indexed_hit)
    datastore.hit.commit()
    return indexed_hit.as_primitives()


def test_get_matching_dossiers_with_provided_dossiers(datastore: HowlerDatastore):
    """Test get_matching_dossiers when dossiers are explicitly provided."""
    # Create and index test hit data
    test_hit = _index_test_hit(
        datastore,
        howler={"analytic": "test_analytic", "detection": "test_detection", "id": "test_hit_123"},
        event={"action": "network_connection", "dataset": "security_logs"},
    )

    # Create test dossiers with different query scenarios
    test_dossiers: list[dict[str, Any]] = [
        {
            "dossier_id": "dossier_1",
            "title": "Catch-all Dossier",
            "query": None,  # Should match all hits
            "type": "global",
        },
        {
            "dossier_id": "dossier_2",
            "title": "Specific Analytic Dossier",
            "query": "howler.analytic:test_analytic",  # Should match our test hit
            "type": "personal",
        },
        {
            "dossier_id": "dossier_3",
            "title": "Different Analytic Dossier",
            "query": "howler.analytic:different_analytic",  # Should NOT match
            "type": "global",
        },
        {
            "dossier_id": "dossier_4",
            "title": "Network Events Dossier",
            "query": "event.action:network_connection",  # Should match our test hit
            "type": "personal",
        },
        {
            "dossier_id": "dossier_5",
            "title": "Missing Query Dossier",
            # No query field - should match all hits
            "type": "global",
        },
    ]

    try:
        # Test the function
        matching_dossiers = dossier_service.get_matching_dossiers(test_hit, test_dossiers)

        # Verify results
        assert len(matching_dossiers) == 4  # Should match dossiers 1, 2, 4, and 5

        matching_ids = [d["dossier_id"] for d in matching_dossiers]
        assert "dossier_1" in matching_ids  # Catch-all (None query)
        assert "dossier_2" in matching_ids  # Matching analytic query
        assert "dossier_3" not in matching_ids  # Non-matching query
        assert "dossier_4" in matching_ids  # Matching event action query
        assert "dossier_5" in matching_ids  # Missing query field
    finally:
        datastore.hit.delete("test_hit_123")
        datastore.hit.commit()


def test_get_matching_dossiers_without_provided_dossiers(datastore: HowlerDatastore):
    """Test get_matching_dossiers when no dossiers are provided (fetches from datastore)."""
    # Create test hit data
    test_hit = {"howler": {"analytic": "existing_analytic", "detection": "existing_detection", "id": "test_hit_456"}}

    # Test without providing dossiers - should fetch from datastore
    matching_dossiers = dossier_service.get_matching_dossiers(test_hit)

    # Verify it returns a list (exact content depends on datastore state)
    assert isinstance(matching_dossiers, list)

    # All returned items should be dictionaries with expected structure
    for dossier in matching_dossiers:
        assert isinstance(dossier, dict)
        assert "dossier_id" in dossier


def test_get_matching_dossiers_empty_dossier_list(datastore: HowlerDatastore):
    """Test get_matching_dossiers with an empty dossier list."""
    test_hit = {"howler": {"analytic": "test_analytic", "id": "test_hit_789"}}

    # Test with empty dossier list
    matching_dossiers = dossier_service.get_matching_dossiers(test_hit, [])

    # Should return empty list
    assert matching_dossiers == []


def test_get_matching_dossiers_complex_queries(datastore: HowlerDatastore):
    """Test get_matching_dossiers with complex Lucene queries."""
    # Create and index test hit with multiple fields
    test_hit = _index_test_hit(
        datastore,
        howler={"analytic": "malware_detection", "detection": "trojan_horse", "id": "complex_hit_001", "score": 85},
        event={"action": "file_creation", "outcome": "success", "category": ["malware"]},
        source={"ip": "192.168.1.100"},
    )

    # Test dossiers with complex queries
    complex_dossiers = [
        {
            "dossier_id": "complex_1",
            "title": "High Score Malware",
            "query": "howler.analytic:malware_detection AND howler.score:[80 TO *]",
            "type": "global",
        },
        {
            "dossier_id": "complex_2",
            "title": "File Operations",
            "query": "event.action:file_* AND event.outcome:success",
            "type": "personal",
        },
        {
            "dossier_id": "complex_3",
            "title": "Internal Network",
            "query": "source.ip:[192.168.0.0 TO 192.168.255.255]",
            "type": "global",
        },
        {
            "dossier_id": "complex_4",
            "title": "Non-matching Query",
            "query": "howler.analytic:phishing AND event.action:email_send",
            "type": "personal",
        },
    ]

    try:
        matching_dossiers = dossier_service.get_matching_dossiers(test_hit, complex_dossiers)

        # Verify complex query matching
        matching_ids = [d["dossier_id"] for d in matching_dossiers]
        assert "complex_1" in matching_ids  # Should match high score malware query
        assert "complex_2" in matching_ids  # Should match file operations query
        assert "complex_3" in matching_ids  # Should match internal network query
        assert "complex_4" not in matching_ids  # Should not match phishing query
    finally:
        datastore.hit.delete("complex_hit_001")
        datastore.hit.commit()


def test_get_matching_dossiers_with_malformed_data(datastore: HowlerDatastore):
    """Test get_matching_dossiers with edge cases and malformed data."""
    # Test hit with minimal data
    minimal_hit = {"howler": {"id": "minimal_hit"}}

    # Test dossiers with various edge cases
    edge_case_dossiers: list[dict[str, Any]] = [
        {"dossier_id": "edge_1", "title": "Null Query Dossier", "query": None, "type": "global"},
        {"dossier_id": "edge_2", "title": "Empty String Query", "query": "", "type": "personal"},
        {
            "dossier_id": "edge_3",
            "title": "Missing Query Field",
            "type": "global",
            # No query field at all
        },
        {"dossier_id": "edge_4", "title": "Whitespace Query", "query": "   ", "type": "personal"},
    ]

    matching_dossiers = dossier_service.get_matching_dossiers(minimal_hit, edge_case_dossiers)

    # Dossiers with None, missing, or empty queries should match
    matching_ids = [d["dossier_id"] for d in matching_dossiers]
    assert "edge_1" in matching_ids  # None query should match
    assert "edge_3" in matching_ids  # Missing query should match

    assert "edge_2" not in matching_ids  # Empty string query should not match
    assert "edge_4" not in matching_ids  # Whitespace query should not match


def test_get_matching_dossiers_query_validation_scenarios(datastore: HowlerDatastore):
    """Test various query validation scenarios with get_matching_dossiers."""
    test_hit = _index_test_hit(
        datastore,
        howler={"analytic": "test_validation", "detection": "test_rule", "id": "validation_hit"},
        tags=["suspicious", "network"],
    )

    validation_dossiers = [
        {
            "dossier_id": "valid_1",
            "title": "Simple Field Match",
            "query": "howler.analytic:test_validation",
            "type": "global",
        },
        {"dossier_id": "valid_2", "title": "Wildcard Query", "query": "howler.analytic:test_*", "type": "personal"},
        {"dossier_id": "valid_3", "title": "Array Field Query", "query": "tags:suspicious", "type": "global"},
        {
            "dossier_id": "valid_4",
            "title": "Boolean AND Query",
            "query": "howler.analytic:test_validation AND tags:network",
            "type": "personal",
        },
        {"dossier_id": "valid_5", "title": "Non-existent Field", "query": "nonexistent.field:value", "type": "global"},
    ]

    try:
        matching_dossiers = dossier_service.get_matching_dossiers(test_hit, validation_dossiers)

        # Verify that valid queries are processed correctly
        matching_ids = [d["dossier_id"] for d in matching_dossiers]
        assert "valid_1" in matching_ids  # Exact field match
        assert "valid_2" in matching_ids  # Wildcard match
        assert "valid_3" in matching_ids  # Array field match
        assert "valid_4" in matching_ids  # Boolean AND match

        assert "valid_5" not in matching_ids  # Invalid field query
    finally:
        datastore.hit.delete("validation_hit")
        datastore.hit.commit()


def test_get_matching_dossiers_with_lucene_service_mock(datastore: HowlerDatastore):
    """Test get_matching_dossiers with mocked lucene_service for controlled testing."""
    test_hit = {"howler": {"analytic": "mock_test_analytic", "id": "mock_test_hit"}}

    test_dossiers: list[dict[str, Any]] = [
        {"dossier_id": "mock_1", "title": "Always Match Dossier", "query": "always_match_query", "type": "global"},
        {"dossier_id": "mock_2", "title": "Never Match Dossier", "query": "never_match_query", "type": "personal"},
        {"dossier_id": "mock_3", "title": "No Query Dossier", "query": None, "type": "global"},
    ]

    with patch("howler.services.dossier_service.lucene_service.match_queries") as mock_match_queries:
        mock_match_queries.return_value = {"mock_test_hit": {"0"}}

        matching_dossiers = dossier_service.get_matching_dossiers(test_hit, test_dossiers)

        matching_ids = [d["dossier_id"] for d in matching_dossiers]
        assert "mock_1" in matching_ids  # Matched via named query key "0"
        assert "mock_2" not in matching_ids  # Not in matched set
        assert "mock_3" in matching_ids  # Should match due to None query

        mock_match_queries.assert_called_once_with(
            ["mock_test_hit"],
            {"0": "always_match_query", "1": "never_match_query"},
        )


@patch("howler.services.dossier_service.datastore")
def test_get_matching_dossiers_datastore_integration(mock_datastore, datastore: HowlerDatastore):
    """Test get_matching_dossiers when it fetches dossiers from datastore."""
    test_hit = {"howler": {"analytic": "datastore_test", "id": "datastore_hit"}}

    # Mock datastore response
    mock_dossier_collection = MagicMock()
    mock_datastore.return_value.dossier = mock_dossier_collection

    # Configure mock search response
    mock_search_response = {
        "items": [
            {"dossier_id": "ds_1", "title": "Datastore Dossier 1", "query": None, "type": "global"},
            {
                "dossier_id": "ds_2",
                "title": "Datastore Dossier 2",
                "query": "howler.analytic:datastore_test",
                "type": "personal",
            },
        ]
    }
    mock_dossier_collection.search.return_value = mock_search_response

    with patch(
        "howler.services.dossier_service.lucene_service.match_queries",
        return_value={"datastore_hit": {"1"}},
    ):
        # Test the function with no dossiers provided (should fetch from datastore)
        matching_dossiers = dossier_service.get_matching_dossiers(test_hit)

        # Verify datastore was called with global-only query when no username provided
        mock_dossier_collection.search.assert_called_once_with("type:global", as_obj=False, rows=1000)

        # Verify results
        assert len(matching_dossiers) == 2
        matching_ids = [d["dossier_id"] for d in matching_dossiers]
        assert "ds_1" in matching_ids
        assert "ds_2" in matching_ids


@patch("howler.services.dossier_service.datastore")
def test_get_matching_dossiers_username_scopes_datastore_query(mock_datastore, datastore: HowlerDatastore):
    """Test that the username parameter changes the datastore query to include owner-scoped dossiers."""
    test_hit = {"howler": {"analytic": "scoped_test", "id": "scoped_hit"}}

    mock_dossier_collection = MagicMock()
    mock_datastore.return_value.dossier = mock_dossier_collection
    mock_dossier_collection.search.return_value = {"items": []}

    # Without username: only global dossiers should be fetched
    dossier_service.get_matching_dossiers(test_hit, username=None)
    mock_dossier_collection.search.assert_called_once_with("type:global", as_obj=False, rows=1000)

    mock_dossier_collection.reset_mock()

    # With username: global AND owner-specific dossiers should be fetched
    dossier_service.get_matching_dossiers(test_hit, username="alice")
    mock_dossier_collection.search.assert_called_once_with("type:global OR owner:alice", as_obj=False, rows=1000)


@patch("howler.services.dossier_service.datastore")
def test_get_matching_dossiers_username_filters_personal_dossiers(mock_datastore, datastore: HowlerDatastore):
    """Test that with a username, only the user's own personal dossiers are visible (not others')."""
    test_hit = {"howler": {"analytic": "personal_filter_test", "id": "personal_filter_hit"}}

    mock_dossier_collection = MagicMock()
    mock_datastore.return_value.dossier = mock_dossier_collection

    # Simulate datastore returning dossiers scoped to username="alice" (global + alice's personal)
    mock_dossier_collection.search.return_value = {
        "items": [
            {"dossier_id": "global_1", "title": "Global Dossier", "query": None, "type": "global"},
            {"dossier_id": "alice_1", "title": "Alice Personal Dossier", "query": None, "type": "personal"},
        ]
    }

    matching = dossier_service.get_matching_dossiers(test_hit, username="alice")

    # Verify the query fetched only alice's scope
    mock_dossier_collection.search.assert_called_once_with("type:global OR owner:alice", as_obj=False, rows=1000)

    # Both returned dossiers (None query = match-all) should be in results
    matching_ids = [d["dossier_id"] for d in matching]
    assert "global_1" in matching_ids
    assert "alice_1" in matching_ids


def test_get_matching_dossiers_multiple_hits(datastore: HowlerDatastore):
    """Test get_matching_dossiers when given a list of hits."""
    test_hits = [
        {"howler": {"analytic": "analytic_a", "id": "batch_hit_1"}},
        {"howler": {"analytic": "analytic_b", "id": "batch_hit_2"}},
    ]
    test_dossiers: list[dict[str, Any]] = [
        {"dossier_id": "d_all", "title": "Catch-all", "query": None, "type": "global"},
        {"dossier_id": "d_a", "title": "Analytic A", "query": "howler.analytic:analytic_a", "type": "global"},
        {"dossier_id": "d_b", "title": "Analytic B", "query": "howler.analytic:analytic_b", "type": "personal"},
    ]

    with patch("howler.services.dossier_service.lucene_service.match_queries") as mock_match_queries:
        mock_match_queries.return_value = {
            "batch_hit_1": {"1"},
            "batch_hit_2": {"2"},
        }

        results = dossier_service.get_matching_dossiers(test_hits, test_dossiers)

        assert len(results) == 2
        assert [d["dossier_id"] for d in results[0]] == ["d_all", "d_a"]
        assert [d["dossier_id"] for d in results[1]] == ["d_all", "d_b"]
        mock_match_queries.assert_called_once_with(
            ["batch_hit_1", "batch_hit_2"],
            {"1": "howler.analytic:analytic_a", "2": "howler.analytic:analytic_b"},
        )


def test_get_matching_dossiers_empty_hits_and_empty_dossiers(datastore: HowlerDatastore):
    """Test get_matching_dossiers with empty hits list, empty dossiers, and empty hit dict."""
    assert dossier_service.get_matching_dossiers([], [{"dossier_id": "d_all", "query": None}]) == []
    assert dossier_service.get_matching_dossiers([{"howler": {"id": "h1"}}, {"howler": {"id": "h2"}}], []) == [[], []]
    assert dossier_service.get_matching_dossiers({}, [{"dossier_id": "d_all", "query": None}]) == [
        {"dossier_id": "d_all", "query": None}
    ]
