from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import MagicMock, call, patch
from uuid import uuid4

import pytest

from howler.common.exceptions import HowlerValueError, NotFoundException, ResourceExists
from howler.datastore.collection import ESCollection
from howler.datastore.operations import OdmUpdateOperation
from howler.datastore.store import ESStore
from howler.helper.hit import HitStatusTransition
from howler.helper.workflow import Workflow
from howler.models import construct_partial
from howler.models.hit import Hit
from howler.models.registry import model_registry
from howler.models.user import User
from howler.sample_data.randomizer import random_model_obj
from howler.services import hit_service


def test_status_transitions_workflow():
    """Validate Hit Transition workflow"""
    workflow: Workflow = hit_service.get_hit_workflow()

    assert len(workflow.transitions) == 19


def test_convert_hit_hash():
    obj = {
        "howler.analytic": "test",
        "howler.detection": "test",
        "howler.score": 1234,
        "howler.data": ["blah blah blah"],
    }

    obj2 = {
        "howler.analytic": "test",
        "howler.detection": "test",
        "howler.score": 1234,
        "howler.data": ["blah blah blah"],
    }

    result_1, _ = hit_service.convert_hit(obj, False)
    result_2, _ = hit_service.convert_hit(obj2, False)

    assert result_1.howler.hash == result_2.howler.hash

    obj2["event.id"] = "whatever"

    result_3, _ = hit_service.convert_hit(obj2, False)

    assert result_2.howler.hash == result_3.howler.hash

    obj2["howler.data"].append("more data")  # type: ignore[attr-defined]

    result_4, _ = hit_service.convert_hit(obj2, False)

    assert result_2.howler.hash != result_4.howler.hash


def test_convert_hit_event():
    obj = {
        "howler.analytic": "test",
        "howler.detection": "test",
        "howler.score": 1234,
        "howler.data": ["blah blah blah"],
    }

    result, _ = hit_service.convert_hit(obj, False)

    assert result.event.created

    create_date = datetime.now(tz=timezone.utc).replace(year=2500)

    obj["event"] = {"created": create_date}

    result, _ = hit_service.convert_hit(obj, False)

    assert result.event.created == create_date

    obj["event"] = {"kind": "alert"}

    assert result.event.created


def test_convert_hit_mapping():
    data = {"howler.analytic": "test", "labels": {"category": "example"}}

    hit_service.convert_hit(data, True)


def test_convert_hit_list():
    data: dict[str, Any] = {
        "howler.analytic": "test",
        "howler.comment.id": "test",
        "howler.comment.value": "test",
        "howler.comment.user": "test",
        "howler.comment.reactions.thumbs-up": ["test"],
    }

    hit_service.convert_hit(data, True)

    data = {
        "howler.analytic": "test",
        "howler.comment": {
            "id": "test",
            "value": "test",
            "user": "test",
            "reactions": {"thumbs-up": ["test"]},
        },
    }

    hit_service.convert_hit(data, True)

    data = {
        "howler": {
            "analytic": "test",
            "comment": {
                "id": "test",
                "value": "test",
                "user": "test",
                "reactions.thumbs-up": ["test"],
            },
        }
    }

    hit_service.convert_hit(data, True)

    with pytest.raises(HowlerValueError):
        data = {
            "howler.analytic": "test",
            "howler.comment.id": "test",
            "howler.comment.value": "test",
            "howler.comment.user": "test",
            "howler.comment.reactions.thumbs-up.potato": ["test"],
        }

        hit_service.convert_hit(data, True)

    with pytest.raises(HowlerValueError):
        data = {
            "howler.analytic": "test",
            "howler.comment": {
                "id": "test",
                "value": "test",
                "user": "test",
                "reactions": {"thumbs-up": ["test"]},
                "sneaky": "key",
            },
        }

        hit_service.convert_hit(data, True)

    with pytest.raises(HowlerValueError):
        data = {
            "howler": {
                "analytic": "test",
                "comment": {
                    "id": "test",
                    "value": "test",
                    "user": "test",
                    "reactions.thumbs-up": ["test"],
                    "sneaky": "key",
                },
                "sneaky": "key",
            }
        }

        hit_service.convert_hit(data, True)

    with pytest.raises(HowlerValueError):
        data = {
            "howler": {
                "analytic": "test",
                "comment": {
                    "id": "test",
                    "value": "test",
                    "user": "test",
                    "reactions.thumbs-up": ["test"],
                },
                "sneaky": "key",
            }
        }

        hit_service.convert_hit(data, True)


# A basic hit dictionary for testing
SAMPLE_HIT_DATA = {
    "howler.hash": "1234567890abcdef",
    "howler.analytic": "Test Analytic",
    "howler.detection": "Test Detection",
    "howler.data": ["foo: bar"],
    "event.kind": "alert",
}


def test_modifies_prop():
    """Test the _modifies_prop helper function."""
    # Test case 1: Property is modified
    operations = [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.status", "new_status")]
    assert hit_service._modifies_prop("howler.status", operations) is True

    # Test case 2: Property is not modified
    operations = [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.assignment", "new_user")]
    assert hit_service._modifies_prop("howler.status", operations) is False

    # Test case 3: Empty operations list
    operations = []
    assert hit_service._modifies_prop("howler.status", operations) is False


@patch("howler.services.hit_service.exists", return_value=False)
def test_convert_hit_warnings(mock_exists):
    """Test that convert_hit generates warnings for extra and deprecated fields."""
    data = {
        **SAMPLE_HIT_DATA,
        "extra_field": "some_value",
        "howler.is_hidden": True,
        "related.id": "legacy-id",
    }

    _, warnings = hit_service.convert_hit(data, unique=True, ignore_extra_values=True)

    assert "extra_field is not currently used by howler." in warnings
    assert "howler.is_hidden is not currently used by howler." in warnings
    assert "related.id is deprecated." in warnings
    assert "related.id" in [
        name
        for name, definition in model_registry.flat_fields(Hit).items()
        if definition.metadata and definition.metadata.deprecated
    ]


@patch("howler.services.hit_service.get_hit", return_value=None)
def test_transition_hit_not_found(mock_get_hit):
    """Test transition_hit when the hit does not exist."""
    with pytest.raises(NotFoundException, match="Hit does not exist"):
        hit_service.transition_hit(
            "non_existent_id",
            HitStatusTransition.ASSIGN_TO_ME,
            user=User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"}),
        )


@patch(
    "howler.services.hit_service._update_hit",
    return_value=(
        Hit.model_validate({"howler": {"id": "hit-id", "status": "open", "analytic": "example", "hash": "abc123"}}),
        "new-version",
    ),
)
@patch("howler.services.hit_service.get_hit_workflow")
@patch(
    "howler.services.hit_service.get_hit",
    return_value=Hit.model_validate(
        {"howler": {"id": "hit-id", "status": "open", "analytic": "example", "hash": "abc123"}}
    ),
)
def test_transition_hit_returns_new_version(mock_get_hit, mock_get_workflow, mock_update_hit):
    mock_get_workflow.return_value.transition.return_value = [
        OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.status", "in-progress")
    ]
    user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    updated_hit, new_version = hit_service.transition_hit(
        "hit-id",
        HitStatusTransition.ASSIGN_TO_ME,
        user=user,
        version="current-version",
    )

    assert updated_hit
    assert new_version == "new-version"
    mock_update_hit.assert_called_once()
    assert mock_update_hit.call_args.kwargs["version"] == "current-version"


@patch("howler.services.hit_service.exists", return_value=True)
def test_create_hit_already_exists(mock_exists):
    """Test that create_hit raises ResourceExists if the hit exists and skip_exists is False."""
    with pytest.raises(ResourceExists):
        hit, _ = hit_service.convert_hit(SAMPLE_HIT_DATA, unique=False)
        hit_service.create_hit("some_id", hit)


@pytest.mark.parametrize("refresh", [None, "false", "true", "wait_for"])
def test_delete_hits_forwards_refresh_to_each_deletion(refresh):
    storage = MagicMock()
    storage.hit.delete.return_value = True
    hit_ids = {"hit-1", "hit-2"}

    with patch("howler.services.hit_service.datastore", return_value=storage):
        assert hit_service.delete_hits(hit_ids, refresh=refresh) is True

    assert storage.hit.delete.call_count == len(hit_ids)
    for hit_id in hit_ids:
        storage.hit.delete.assert_any_call(hit_id, refresh=refresh)
    storage.hit.update_by_query.assert_called_once()
    assert storage.hit.update_by_query.call_args.kwargs["refresh"] == refresh


def test_delete_hits_refresh_removes_hits_from_search(config):
    store = ESStore(config)
    collection = None
    try:
        if not store.ping():
            pytest.skip("Could not connect to Elasticsearch for deletion refresh integration test")

        name = f"delete_refresh_{uuid4().hex}"
        store.register(name, Hit)
        collection = getattr(store, name)
        # Disable periodic refresh so it cannot conceal a missing deletion refresh.
        store.client.indices.put_settings(index=collection.index_name, settings={"refresh_interval": "-1"})
        hit = Hit.model_validate(
            {"howler": {"id": "deleted-hit", "analytic": "Test delete refresh", "hash": "abc123", "score": 0}}
        )
        collection.save(hit.howler.id, hit, refresh="true")
        query = f"howler.id:{hit.howler.id}"
        assert collection.search(query, as_obj=False)["total"] == 1

        with patch("howler.services.hit_service.datastore", return_value=MagicMock(hit=collection)):
            assert hit_service.delete_hits({hit.howler.id}, refresh="true") is True

        assert not collection.exists(hit.howler.id)
        assert collection.search(query, as_obj=False)["items"] == []
    finally:
        if collection is not None:
            store.client.indices.delete(index=collection.index_name, ignore_unavailable=True)
        store.close()


@patch("howler.services.hit_service._update_hit", return_value=(random_model_obj(cast(Any, Hit)), "version number"))
def test_update_hit_modifies_status(datastore_connection):
    """Test that update_hit raises an error when trying to modify the status directly."""
    with pytest.raises(HowlerValueError, match="Status of a Hit cannot be modified like other properties"):
        hit_service.update_hit(
            "some_id",
            [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.status", "some_status")],
        )


def test_update_hit_fetches_version_when_missing():
    hit = construct_partial(Hit, {"howler": {"id": "test-hit"}})
    version = "hit-index---1---1"
    storage = MagicMock()
    storage.hit.get.side_effect = [(hit, version), (hit, version)]

    with patch("howler.services.hit_service.datastore", return_value=storage):
        hit_service._update_hit(
            hit.howler.id,
            [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.score", 100, silent=True)],
        )

    storage.hit.get.assert_any_call(hit.howler.id, as_obj=True, version=True)
    storage.hit.update.assert_called_once()
    assert storage.hit.update.call_args.args[2] == version


def test_update_hit_preserves_provided_version():
    hit = construct_partial(Hit, {"howler": {"id": "test-hit", "labels": {"generic": []}}})
    version = "hit-index---2---3"
    storage = MagicMock()
    storage.hit.get.side_effect = [hit, (hit, "hit-index---2---4")]

    with patch("howler.services.hit_service.datastore", return_value=storage):
        updated, new_version = hit_service._update_hit(
            hit.howler.id,
            [OdmUpdateOperation(ESCollection.UPDATE_SET, "howler.labels.generic", ["label"], silent=True)],
            version=version,
        )

    assert updated is hit
    assert new_version == "hit-index---2---4"
    assert storage.hit.get.call_args_list == [
        call(key=hit.howler.id, as_obj=True, version=False, retry=True),
        call(hit.howler.id, as_obj=True, version=True),
    ]
    storage.hit.update.assert_called_once()
    assert storage.hit.update.call_args.args[2] == version


@patch("howler.services.template_service.datastore")
@patch("howler.services.hit_service.__match_metadata")
def test_augment_metadata_single_hit_with_template(mock_match_metadata, mock_datastore):
    """Test augment_metadata with a single hit and template metadata."""
    # Setup test data
    test_hit = {"howler": {"analytic": "test_analytic", "detection": "test_detection", "id": "test_hit_1"}}

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock template search response
    mock_template_collection = MagicMock()
    mock_datastore.return_value.template = mock_template_collection
    mock_template_collection.search.return_value = {
        "items": [{"analytic": "test_analytic", "type": "global", "template_data": "some_template"}]
    }

    # Mock the match metadata function
    expected_template = {"analytic": "test_analytic", "type": "global"}
    mock_match_metadata.return_value = expected_template

    # Test the function
    hit_service.augment_metadata(test_hit, ["template"], test_user)

    # Verify the template search was called with correct parameters
    mock_template_collection.search.assert_called_once_with(
        'analytic:("test_analytic") AND (type:global OR owner:test_user)', as_obj=False
    )

    # Verify the hit was augmented with template metadata
    assert "__template" in test_hit
    assert test_hit["__template"] == expected_template

    # Verify match_metadata was called correctly
    mock_match_metadata.assert_called_once()


@patch("howler.services.overview_service.datastore")
@patch("howler.services.hit_service.__match_metadata")
def test_augment_metadata_multiple_hits_with_overview(mock_match_metadata, mock_datastore):
    """Test augment_metadata with multiple hits and overview metadata."""
    # Setup test data
    test_hits = [
        {"howler": {"analytic": "analytic_1", "detection": "detection_1", "id": "hit_1"}},
        {"howler": {"analytic": "analytic_2", "detection": "detection_2", "id": "hit_2"}},
    ]

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock overview search response
    mock_overview_collection = MagicMock()
    mock_datastore.return_value.overview = mock_overview_collection
    mock_overview_collection.search.return_value = {
        "items": [
            {"analytic": "analytic_1", "overview_data": "overview_1"},
            {"analytic": "analytic_2", "overview_data": "overview_2"},
        ]
    }

    # Mock the match metadata function to return different values
    mock_match_metadata.side_effect = [
        {"analytic": "analytic_1", "overview": "overview_1"},
        {"analytic": "analytic_2", "overview": "overview_2"},
    ]

    # Test the function
    hit_service.augment_metadata(test_hits, ["overview"], test_user)

    # Verify the overview search was called with correct parameters
    try:
        mock_overview_collection.search.assert_called_once_with('analytic:("analytic_1" OR "analytic_2")', as_obj=False)
    except AssertionError:
        mock_overview_collection.search.assert_called_once_with('analytic:("analytic_2" OR "analytic_1")', as_obj=False)

    # Verify both hits were augmented with overview metadata
    assert "__overview" in test_hits[0]
    assert "__overview" in test_hits[1]
    assert test_hits[0]["__overview"]["analytic"] == "analytic_1"
    assert test_hits[1]["__overview"]["analytic"] == "analytic_2"


@patch("howler.services.hit_service.datastore")
@patch("howler.services.hit_service.dossier_service.get_matching_dossiers")
def test_augment_metadata_with_dossiers(mock_get_matching_dossiers, mock_datastore):
    """Test augment_metadata with dossiers metadata."""
    # Setup test data
    test_hit = {"howler": {"analytic": "security_analytic", "detection": "threat_detection", "id": "security_hit_1"}}

    test_user = User.model_validate(
        {"uname": "security_analyst", "name": "Security Analyst", "password": "test_password"}
    )

    # Mock dossier search response
    mock_dossier_collection = MagicMock()
    mock_datastore.return_value.dossier = mock_dossier_collection
    mock_dossier_collection.search.return_value = {
        "items": [
            {
                "dossier_id": "dossier_1",
                "title": "Security Investigation",
                "query": "howler.analytic:security_analytic",
            },
            {"dossier_id": "dossier_2", "title": "General Threats", "query": None},
        ]
    }

    # Mock the get_matching_dossiers function
    expected_dossiers = [
        {"dossier_id": "dossier_1", "title": "Security Investigation"},
        {"dossier_id": "dossier_2", "title": "General Threats"},
    ]
    mock_get_matching_dossiers.return_value = [expected_dossiers]

    # Test the function
    hit_service.augment_metadata(test_hit, ["dossiers"], test_user)

    # Verify the dossier search was called with user-scoped query
    mock_dossier_collection.search.assert_called_once_with(
        "type:global OR owner:security_analyst", as_obj=False, rows=1000
    )

    # Verify the hit was augmented with dossier metadata
    assert "__dossiers" in test_hit
    assert test_hit["__dossiers"] == expected_dossiers

    # Verify get_matching_dossiers was called with the hits list and username
    mock_get_matching_dossiers.assert_called_once_with(
        [test_hit], mock_dossier_collection.search.return_value["items"], username="security_analyst"
    )


@patch("howler.services.overview_service.datastore")
@patch("howler.services.template_service.datastore")
@patch("howler.services.hit_service.datastore")
@patch("howler.services.hit_service.__match_metadata")
@patch("howler.services.hit_service.dossier_service.get_matching_dossiers")
def test_augment_metadata_all_metadata_types(
    mock_get_matching_dossiers,
    mock_match_metadata,
    mock_hit_datastore,
    mock_template_datastore,
    mock_overview_datastore,
):
    """Test augment_metadata with all metadata types: template, overview, and dossiers."""
    # Setup test data
    test_hit = {
        "howler": {
            "analytic": "comprehensive_analytic",
            "detection": "comprehensive_detection",
            "id": "comprehensive_hit",
        }
    }

    test_user = User.model_validate({"uname": "comprehensive_user", "name": "Test User", "password": "test_password"})

    # Mock datastore collections
    mock_template_collection = MagicMock()
    mock_overview_collection = MagicMock()
    mock_dossier_collection = MagicMock()

    mock_hit_datastore.return_value.dossier = mock_dossier_collection

    mock_template_datastore.return_value.template = mock_template_collection

    mock_overview_datastore.return_value.overview = mock_overview_collection

    # Mock search responses
    mock_template_collection.search.return_value = {"items": [{"type": "global"}]}
    mock_overview_collection.search.return_value = {"items": [{"analytic": "comprehensive_analytic"}]}
    mock_dossier_collection.search.return_value = {"items": [{"dossier_id": "test_dossier"}]}

    # Mock return values
    mock_match_metadata.side_effect = [
        {"template": "test_template"},  # For template call
        {"overview": "test_overview"},  # For overview call
    ]
    mock_get_matching_dossiers.return_value = [[{"dossier": "test_dossier"}]]

    # Test the function with all metadata types
    hit_service.augment_metadata(test_hit, ["template", "overview", "dossiers"], test_user)

    # Verify all metadata was added
    assert "__template" in test_hit
    assert "__overview" in test_hit
    assert "__dossiers" in test_hit

    # Verify all datastore searches were called
    mock_template_collection.search.assert_called_once()
    mock_overview_collection.search.assert_called_once()
    # Verify dossier search uses user-scoped query
    mock_dossier_collection.search.assert_called_once_with(
        "type:global OR owner:comprehensive_user", as_obj=False, rows=1000
    )

    # Verify match_metadata was called twice (for template and overview)
    assert mock_match_metadata.call_count == 2

    # Verify get_matching_dossiers was called once with the hits list and username
    mock_get_matching_dossiers.assert_called_once_with(
        [test_hit], mock_dossier_collection.search.return_value["items"], username="comprehensive_user"
    )


def test_augment_metadata_empty_metadata_list():
    """Test augment_metadata with empty metadata list (should do nothing)."""
    test_hit = {"howler": {"analytic": "test_analytic", "id": "test_hit"}}

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})
    original_hit = test_hit.copy()

    # Test with empty metadata list
    hit_service.augment_metadata(test_hit, [], test_user)

    # Verify no metadata was added
    assert test_hit == original_hit
    assert "__template" not in test_hit
    assert "__overview" not in test_hit
    assert "__dossiers" not in test_hit


@patch("howler.services.template_service.datastore")
@patch("howler.services.hit_service.__match_metadata")
def test_augment_metadata_no_matching_templates(mock_match_metadata, mock_datastore):
    """Test augment_metadata when no templates match."""
    test_hit = {"howler": {"analytic": "no_match_analytic", "id": "test_hit"}}

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock template search with no results
    mock_template_collection = MagicMock()
    mock_datastore.return_value.template = mock_template_collection
    mock_template_collection.search.return_value = {"items": []}

    # Mock match_metadata to return None (no match)
    mock_match_metadata.return_value = None

    # Test the function
    hit_service.augment_metadata(test_hit, ["template"], test_user)

    # Verify the hit was augmented with None
    assert "__template" in test_hit
    assert test_hit["__template"] is None


@patch("howler.services.template_service.datastore")
@patch("howler.services.hit_service.__match_metadata")
def test_augment_metadata_duplicate_analytics(mock_match_metadata, mock_datastore):
    """Test augment_metadata with multiple hits having the same analytic."""
    test_hits = [
        {"howler": {"analytic": "same_analytic", "detection": "detection_1", "id": "hit_1"}},
        {"howler": {"analytic": "same_analytic", "detection": "detection_2", "id": "hit_2"}},
    ]

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock template search response
    mock_template_collection = MagicMock()
    mock_datastore.return_value.template = mock_template_collection
    mock_template_collection.search.return_value = {"items": [{"analytic": "same_analytic", "type": "global"}]}

    # Mock match_metadata
    mock_match_metadata.return_value = {"analytic": "same_analytic", "type": "global"}

    # Test the function
    hit_service.augment_metadata(test_hits, ["template"], test_user)

    # Verify search was called with deduplicated analytics
    expected_query = 'analytic:("same_analytic") AND (type:global OR owner:test_user)'
    mock_template_collection.search.assert_called_once_with(expected_query, as_obj=False)

    # Verify both hits received the same template
    assert test_hits[0]["__template"] == test_hits[1]["__template"]


@patch("howler.services.template_service.datastore")
def test_augment_metadata_user_permission_filtering(mock_datastore):
    """Test that template search includes proper user permission filtering."""
    test_hit = {"howler": {"analytic": "permission_test_analytic", "id": "permission_hit"}}

    test_user = User.model_validate({"uname": "specific_user", "name": "Test User", "password": "test_password"})

    # Mock template search
    mock_template_collection = MagicMock()
    mock_datastore.return_value.template = mock_template_collection
    mock_template_collection.search.return_value = {"items": []}

    # Test the function
    hit_service.augment_metadata(test_hit, ["template"], test_user)

    # Verify the search query includes user permission filtering
    expected_query = 'analytic:("permission_test_analytic") AND (type:global OR owner:specific_user)'
    mock_template_collection.search.assert_called_once_with(expected_query, as_obj=False)


def test_augment_metadata_single_hit_as_dict():
    """Test augment_metadata properly handles single hit passed as dictionary."""
    test_hit = {"howler": {"analytic": "single_hit_analytic", "id": "single_hit"}}

    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    with patch("howler.services.hit_service.datastore") as mock_datastore:
        # Mock collections to avoid actual datastore calls
        mock_datastore.return_value.template = MagicMock()
        mock_datastore.return_value.template.search.return_value = {"items": []}

        with patch("howler.services.hit_service.__match_metadata", return_value=None):
            # Test with single hit (not in a list)
            hit_service.augment_metadata(test_hit, ["template"], test_user)

            # Verify the hit was processed (metadata field added)
            assert "__template" in test_hit


def test__compare_metadata_priority():
    # personal > readonly > global
    personal = {"type": "personal"}
    readonly = {"type": "readonly"}
    _global = {"type": "global"}
    _none = {}
    # personal > readonly > global == None
    assert hit_service.__compare_metadata(personal, readonly) < 0
    assert hit_service.__compare_metadata(readonly, _global) < 0
    assert hit_service.__compare_metadata(personal, _global) < 0
    assert hit_service.__compare_metadata(readonly, personal) > 0
    assert hit_service.__compare_metadata(_global, readonly) > 0
    assert hit_service.__compare_metadata(_global, personal) > 0

    assert hit_service.__compare_metadata(readonly, _none) < 0
    assert hit_service.__compare_metadata(personal, _none) < 0
    assert hit_service.__compare_metadata(_none, readonly) > 0
    assert hit_service.__compare_metadata(_none, personal) > 0
    assert hit_service.__compare_metadata(_none, _global) == 0
    assert hit_service.__compare_metadata(_global, _none) == 0

    # Same type, detection present
    global_detection = {"type": "global", "detection": "foo"}
    assert hit_service.__compare_metadata(global_detection, _global) < 0
    assert hit_service.__compare_metadata(_global, global_detection) > 0
    # Same type, both have detection
    f = {"type": "global", "detection": "foo"}
    g = {"type": "global", "detection": "bar"}
    assert hit_service.__compare_metadata(f, g) == 0


def test__match_metadata_basic():
    hit = {"howler": {"analytic": "A", "detection": "D"}}
    candidates = [
        {"analytic": "A", "detection": "D", "type": "global"},
        {"analytic": "A", "detection": "X", "type": "readonly"},
        {"analytic": "B", "detection": "D", "type": "personal"},
    ]
    result = hit_service.__match_metadata(candidates, hit)
    assert result == {"analytic": "A", "detection": "D", "type": "global"}


def test__match_metadata_case_insensitive():
    hit = {"howler": {"analytic": "aNALYTIC", "detection": "dEtEctION"}}
    candidates = [
        {"analytic": "analytic", "detection": "detection", "type": "global"},
        {"analytic": "analytic", "detection": "other", "type": "readonly"},
    ]
    result = hit_service.__match_metadata(candidates, hit)
    assert result == {"analytic": "analytic", "detection": "detection", "type": "global"}


def test__match_metadata_no_detection_in_candidate():
    hit = {"howler": {"analytic": "A", "detection": "D"}}
    candidates = [
        {"analytic": "A", "type": "global"},
        {"analytic": "A", "detection": "D", "type": "readonly"},
    ]
    result = hit_service.__match_metadata(candidates, hit)
    assert result == {"analytic": "A", "detection": "D", "type": "readonly"}


def test__match_metadata_no_detection_in_hit():
    hit = {"howler": {"analytic": "A"}}
    candidates = [
        {"analytic": "A", "detection": "D", "type": "global"},
        {"analytic": "A", "type": "readonly"},
    ]
    result = hit_service.__match_metadata(candidates, hit)
    assert result == {"analytic": "A", "type": "readonly"}


def test__match_metadata_no_match():
    hit = {"howler": {"analytic": "A", "detection": "D"}}
    candidates = [
        {"analytic": "B", "detection": "D", "type": "global"},
        {"analytic": "A", "detection": "X", "type": "readonly"},
    ]
    result = hit_service.__match_metadata(candidates, hit)
    assert result is None


@patch("howler.services.hit_service.datastore")
def test_augment_metadata_empty_hit_list(mock_datastore):
    """Test augment_metadata with an empty list of hits."""
    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock datastore collections to ensure they're not called
    mock_template_collection = MagicMock()
    mock_overview_collection = MagicMock()
    mock_dossier_collection = MagicMock()

    mock_datastore.return_value.template = mock_template_collection
    mock_datastore.return_value.overview = mock_overview_collection
    mock_datastore.return_value.dossier = mock_dossier_collection

    # Test with empty list
    empty_hits = []
    hit_service.augment_metadata(empty_hits, ["template", "overview", "dossiers"], test_user)

    # Verify no datastore operations were performed
    mock_template_collection.search.assert_not_called()
    mock_overview_collection.search.assert_not_called()
    mock_dossier_collection.search.assert_not_called()

    # Verify the list remains empty
    assert empty_hits == []


@patch("howler.services.hit_service.datastore")
def test_augment_metadata_none_hit(mock_datastore):
    """Test augment_metadata with a None hit value."""
    test_user = User.model_validate({"uname": "test_user", "name": "Test User", "password": "test_password"})

    # Mock datastore collections to ensure they're not called
    mock_template_collection = MagicMock()
    mock_overview_collection = MagicMock()
    mock_dossier_collection = MagicMock()

    mock_datastore.return_value.template = mock_template_collection
    mock_datastore.return_value.overview = mock_overview_collection
    mock_datastore.return_value.dossier = mock_dossier_collection

    # Test with None hit
    none_hit = None
    hit_service.augment_metadata(none_hit, ["template", "overview", "dossiers"], test_user)

    # Verify no datastore operations were performed
    mock_template_collection.search.assert_not_called()
    mock_overview_collection.search.assert_not_called()
    mock_dossier_collection.search.assert_not_called()

    # Verify the hit remains None
    assert none_hit is None
