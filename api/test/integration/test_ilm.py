"""Integration tests for ILM index lifecycle management.

These tests require a running Elasticsearch instance.
They verify that ILM policies, index templates, and rollover aliases are
correctly set up against a real ES cluster.
"""

import logging
import random
import string
import time
from collections.abc import Callable
from functools import partial
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest

from howler.common.loader import DATASTORE_INDEX_PREFIX
from howler.datastore.collection import ESCollection
from howler.datastore.store import ESStore
from howler.odm.models.case import Case, CaseRule
from howler.odm.models.config import ILMIndexConfig
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.services import aim_service, correlation_service, event_service, hit_service

logger = logging.getLogger(__name__)


def _random_name():
    return "ilmtest_" + "".join(random.choices(string.ascii_lowercase, k=8))


@pytest.fixture(scope="module")
def es_store():
    """Connect to an ES instance, skip if unavailable."""
    try:
        store = ESStore()
        ESCollection.MAX_RETRY_BACKOFF = 0.5
        if not store.ping():
            pytest.skip("Could not connect to Elasticsearch")
        yield store
    except Exception:
        pytest.skip("Could not connect to Elasticsearch")


@pytest.fixture()
def ilm_collection(es_store, request):
    """Create an ILM-managed ESCollection and clean up afterwards."""
    name = _random_name()
    ilm_index_config = ILMIndexConfig(warm="30d", cold="90d")

    es_store.register(name, ilm_config=ilm_index_config)
    collection: ESCollection = getattr(es_store, name)

    def cleanup():
        logger.info("Cleaning up ILM collection %r", name)
        client = es_store.client

        # Delete all indices matching the collection name
        try:
            client.indices.delete(index=f"{DATASTORE_INDEX_PREFIX}-{name}-*", ignore_unavailable=True)
            logger.debug("Deleted indices %s-%s-*", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete indices howler-%s-*", name, exc_info=True)

        try:
            client.indices.delete(index=f"{DATASTORE_INDEX_PREFIX}-{name}_hot", ignore_unavailable=True)
            logger.debug("Deleted index %s-%s_hot", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete index howler-%s_hot", name, exc_info=True)

        # Delete alias if it exists
        try:
            client.indices.delete_alias(index="_all", name=f"{DATASTORE_INDEX_PREFIX}-{name}")
            logger.debug("Deleted alias %s-%s", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete alias howler-%s", name, exc_info=True)

        # Delete ILM policy
        try:
            client.ilm.delete_lifecycle(name=f"{DATASTORE_INDEX_PREFIX}-{name}_policy")
            logger.debug("Deleted ILM policy %s-%s_policy", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete ILM policy howler-%s_policy", name, exc_info=True)

        # Delete index template
        try:
            client.indices.delete_index_template(name=f"{DATASTORE_INDEX_PREFIX}-{name}_template")
            logger.debug("Deleted index template %s-%s_template", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete index template howler-%s_template", name, exc_info=True)

        logger.info("Cleanup complete for ILM collection %r", name)

    request.addfinalizer(cleanup)
    return collection


@pytest.fixture()
def non_ilm_collection(es_store, request):
    """Create a standard (non-ILM) ESCollection and clean up afterwards."""
    name = _random_name()

    es_store.register(name)
    collection: ESCollection = getattr(es_store, name)

    def cleanup():
        logger.info("Cleaning up non-ILM collection %r", name)
        client = es_store.client
        # Delete all indices matching the collection name
        try:
            client.indices.delete(index=f"{DATASTORE_INDEX_PREFIX}-{name}_hot", ignore_unavailable=True)
            logger.debug("Deleted index %s-%s_hot", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete index howler-%s_hot", name, exc_info=True)

        try:
            client.indices.delete_alias(index="_all", name=f"{DATASTORE_INDEX_PREFIX}-{name}")
            logger.debug("Deleted alias %s-%s", DATASTORE_INDEX_PREFIX, name)
        except Exception:
            logger.warning("Failed to delete alias howler-%s", name, exc_info=True)

        logger.info("Cleanup complete for non-ILM collection %r", name)

    request.addfinalizer(cleanup)
    return collection


class TestILMPolicyCreation:
    """Verify ILM policies are created correctly in ES."""

    def test_ilm_policy_exists(self, ilm_collection: ESCollection):
        """ILM policy should be created when collection is initialized."""
        assert ilm_collection._ilm_policy_exists()

    def test_ilm_policy_phases(self, ilm_collection: ESCollection, es_store: ESStore):
        """ILM policy should have hot, warm, and cold phases."""
        policy_name = f"{ilm_collection.name}_policy"
        response = es_store.client.ilm.get_lifecycle(name=policy_name)
        policy = response[policy_name]["policy"]
        phases = policy["phases"]

        assert "hot" in phases
        assert "rollover" in phases["hot"]["actions"]
        assert "warm" in phases
        assert "forcemerge" in phases["warm"]["actions"]
        assert phases["warm"]["min_age"] == "30d"
        assert "cold" in phases
        assert phases["cold"]["min_age"] == "90d"
        # No delete phase — retention cronjob handles deletion
        assert "delete" not in phases

    def test_ilm_policy_rollover_settings(self, ilm_collection: ESCollection, es_store: ESStore):
        """Rollover action should have the default max_age and max_primary_shard_size."""
        policy_name = f"{ilm_collection.name}_policy"
        response = es_store.client.ilm.get_lifecycle(name=policy_name)
        rollover = response[policy_name]["policy"]["phases"]["hot"]["actions"]["rollover"]

        assert rollover["max_age"] == "30d"
        assert rollover["max_primary_shard_size"] == "50gb"

    def test_no_readonly_in_warm_or_cold(self, ilm_collection: ESCollection, es_store: ESStore):
        """Warm and cold phases must NOT have readonly action."""
        policy_name = f"{ilm_collection.name}_policy"
        response = es_store.client.ilm.get_lifecycle(name=policy_name)
        phases = response[policy_name]["policy"]["phases"]

        assert "readonly" not in phases["warm"]["actions"]
        assert "readonly" not in phases["cold"].get("actions", {})


class TestILMIndexTemplateCreation:
    """Verify composable index templates are created correctly."""

    def test_index_template_exists(self, ilm_collection: ESCollection, es_store: ESStore):
        """Index template should exist after collection initialization."""
        template_name = f"{ilm_collection.name}_template"
        response = es_store.client.indices.get_index_template(name=template_name)
        templates = response["index_templates"]
        assert len(templates) == 1
        assert templates[0]["name"] == template_name

    def test_index_template_pattern(self, ilm_collection: ESCollection, es_store: ESStore):
        """Index template should match {name}-* pattern."""
        template_name = f"{ilm_collection.name}_template"
        response = es_store.client.indices.get_index_template(name=template_name)
        template = response["index_templates"][0]["index_template"]

        assert f"{ilm_collection.name}-*" in template["index_patterns"]

    def test_index_template_has_ilm_settings(self, ilm_collection: ESCollection, es_store: ESStore):
        """Index template should include lifecycle settings."""
        template_name = f"{ilm_collection.name}_template"
        response = es_store.client.indices.get_index_template(name=template_name)
        template = response["index_templates"][0]["index_template"]
        settings = template["template"]["settings"]["index"]

        assert settings["lifecycle"]["name"] == f"{ilm_collection.name}_policy"
        assert settings["lifecycle"]["rollover_alias"] == ilm_collection.name

    def test_index_template_has_mappings(self, ilm_collection: ESCollection, es_store: ESStore):
        """Index template should include field mappings."""
        template_name = f"{ilm_collection.name}_template"
        response = es_store.client.indices.get_index_template(name=template_name)
        template = response["index_templates"][0]["index_template"]

        assert "mappings" in template["template"]
        assert "id" in template["template"]["mappings"]["properties"]


class TestILMIndexBootstrap:
    """Verify that ILM indices and aliases are correctly bootstrapped."""

    def test_initial_index_created(self, ilm_collection: ESCollection, es_store: ESStore):
        """On fresh install, {name}-000001 should be created."""
        initial_index = f"{ilm_collection.name}-000001"
        assert es_store.client.indices.exists(index=initial_index)

    def test_alias_exists(self, ilm_collection: ESCollection, es_store: ESStore):
        """The collection alias should exist and point to the initial index."""
        assert es_store.client.indices.exists_alias(name=ilm_collection.name)

    def test_alias_is_write_index(self, ilm_collection: ESCollection, es_store: ESStore):
        """The initial index should be marked as is_write_index in the alias."""
        initial_index = f"{ilm_collection.name}-000001"
        aliases = es_store.client.indices.get_alias(index=initial_index)
        alias_info = aliases[initial_index]["aliases"][ilm_collection.name]
        assert alias_info.get("is_write_index") is True

    def test_index_has_ilm_settings(self, ilm_collection: ESCollection, es_store: ESStore):
        """The initial index should have lifecycle settings applied."""
        initial_index = f"{ilm_collection.name}-000001"
        settings = es_store.client.indices.get_settings(index=initial_index)
        index_settings = settings[initial_index]["settings"]["index"]

        assert index_settings["lifecycle"]["name"] == f"{ilm_collection.name}_policy"
        assert index_settings["lifecycle"]["rollover_alias"] == ilm_collection.name

    def test_no_hot_index_created(self, ilm_collection: ESCollection, es_store: ESStore):
        """The legacy _hot index should NOT be created for ILM collections."""
        hot_index = f"{ilm_collection.name}_hot"
        assert not es_store.client.indices.exists(index=hot_index)

    def test_index_name_updated(self, ilm_collection: ESCollection):
        """The collection's index_name should point to the ILM initial index."""
        assert ilm_collection.index_name == f"{ilm_collection.name}-000001"


class TestNonILMCollection:
    """Verify that non-ILM collections still work normally."""

    def test_hot_index_created(self, non_ilm_collection: ESCollection, es_store: ESStore):
        """Non-ILM collections should still use the _hot index naming."""
        hot_index = f"{non_ilm_collection.name}_hot"
        assert es_store.client.indices.exists(index=hot_index)

    def test_no_ilm_policy_created(self, non_ilm_collection: ESCollection):
        """Non-ILM collections should not have an ILM policy."""
        assert not non_ilm_collection._ilm_policy_exists()

    def test_test_refresh_interval_is_applied(self, non_ilm_collection: ESCollection[Any], es_store: ESStore):
        """Indexes created from the API test config use its short refresh interval."""
        settings = es_store.client.indices.get_settings(index=non_ilm_collection.index_name)
        index_settings = settings[non_ilm_collection.index_name]["settings"]["index"]

        assert index_settings["refresh_interval"] == "100ms"

    def test_refresh_interval_can_be_overridden(
        self, es_store: ESStore, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
    ):
        """A test can restore the Elasticsearch default interval for an index."""
        monkeypatch.setattr(es_store, "refresh_interval", "1s")
        name = _random_name()
        cast(Callable[[str], None], es_store.register)(name)
        collection: ESCollection[Any] = getattr(es_store, name)
        request.addfinalizer(
            lambda: es_store.client.indices.delete(index=collection.index_name, ignore_unavailable=True)
        )

        settings = es_store.client.indices.get_settings(index=collection.index_name)
        index_settings = settings[collection.index_name]["settings"]["index"]

        assert index_settings["refresh_interval"] == "1s"

    def test_alias_exists(self, non_ilm_collection: ESCollection, es_store: ESStore):
        """Non-ILM collections should still have their alias."""
        assert es_store.client.indices.exists_alias(name=non_ilm_collection.name)


class TestILMDataOperations:
    """Verify that data operations work correctly on ILM-managed indices."""

    def test_save_and_get(self, ilm_collection: ESCollection):
        """Documents can be saved and retrieved via the alias."""
        ilm_collection.save("doc1", {"field_s": "value1", "count_i": 42})
        ilm_collection.commit()
        result = ilm_collection.get("doc1")
        assert result["field_s"] == "value1"
        assert result["count_i"] == 42

    def test_search(self, ilm_collection: ESCollection):
        """Search through the alias should find documents."""
        ilm_collection.save("search_doc", {"field_s": "searchable", "count_i": 1})
        ilm_collection.commit()

        # Wait for doc to be visible
        retries = 0
        while retries < 5:
            results = ilm_collection.search("field_s:searchable")
            if results["total"] > 0:
                break
            time.sleep(0.5)
            retries += 1

        assert results["total"] >= 1

    def test_delete_by_query(self, ilm_collection: ESCollection):
        """delete_by_query should work through the alias across ILM indices."""
        ilm_collection.save("del1", {"field_s": "to_delete", "count_i": 1})
        ilm_collection.save("del2", {"field_s": "to_delete", "count_i": 2})
        ilm_collection.save("keep1", {"field_s": "to_keep", "count_i": 3})
        ilm_collection.commit()

        # Wait for docs to be visible
        time.sleep(1)

        ilm_collection.delete_by_query("field_s:to_delete")
        ilm_collection.commit()

        # Wait for deletion to take effect
        time.sleep(1)

        assert ilm_collection.get("del1") is None
        assert ilm_collection.get("del2") is None
        assert ilm_collection.get("keep1") is not None

    def test_update(self, ilm_collection: ESCollection):
        """Update operations should work on ILM-managed indices."""
        ilm_collection.save("upd1", {"field_s": "original", "count_i": 1})
        ilm_collection.commit()

        ilm_collection.update("upd1", [(ilm_collection.UPDATE_SET, "field_s", "updated")])
        ilm_collection.commit()

        result = ilm_collection.get("upd1")
        assert result["field_s"] == "updated"

    def test_stream_search(self, ilm_collection: ESCollection):
        """stream_search should work through the ILM alias."""
        for i in range(5):
            ilm_collection.save(f"stream_{i}", {"field_s": "streamable", "count_i": i})
        ilm_collection.commit()
        time.sleep(1)

        items = list(ilm_collection.stream_search("field_s:streamable"))
        assert len(items) >= 5


class TestILMBulkOverwrite:
    """Verify bulk overwrites across a real rollover keep each ID in one physical index."""

    @pytest.mark.parametrize(
        ("kind", "model", "service", "write"),
        [
            ("hit", Hit, hit_service, partial(hit_service.create_hits, overwrite=True)),
            ("hit", Hit, hit_service, hit_service.overwrite_hits),
            ("event", Event, event_service, partial(event_service.create_events, overwrite=True)),
        ],
        ids=["create_hits", "overwrite_hits", "create_events"],
    )
    def test_each_overwritten_id_exists_in_one_physical_index(
        self, es_store: ESStore, request, kind, model, service, write
    ):
        name = f"{_random_name()}_{kind}"
        es_store.register(name, model_class=model, ilm_config=ILMIndexConfig(warm="30d", cold="90d"))
        collection: ESCollection[Any] = getattr(es_store, name)
        client = es_store.client

        def cleanup():
            client.indices.delete(index=list(client.indices.get(index=f"{collection.name}-0*")))
            client.ilm.delete_lifecycle(name=f"{collection.name}_policy")
            client.indices.delete_index_template(name=f"{collection.name}_template")

        request.addfinalizer(cleanup)

        def record(record_id: str, message: str):
            return model(
                {"howler": {"id": record_id, "analytic": kind, "hash": "1234567890abcdef"}, "message": message}
            )

        old_id, new_id = str(uuid4()), str(uuid4())
        old_index = collection.index_name
        collection.save(old_id, record(old_id, "original"), refresh="wait_for")
        client.indices.rollover(alias=collection.name, conditions={"max_docs": 1})
        write_index = next(
            index
            for index, info in client.indices.get_alias(name=collection.name).items()
            if info["aliases"][collection.name].get("is_write_index")
        )
        assert write_index != old_index

        records = [record(old_id, "overwritten"), record(new_id, "overwritten")]
        isolated_datastore = type("IsolatedDatastore", (), {kind: collection})()
        with (
            patch.object(service, "datastore", return_value=isolated_datastore),
            patch("howler.services.post_write_service.records_written", return_value=[]),
        ):
            write(records, refresh="wait_for")

        hits = client.search(index=collection.name, query={"ids": {"values": [old_id, new_id]}})["hits"]["hits"]
        assert sorted((hit["_id"], hit["_index"], hit["_source"]["message"]) for hit in hits) == sorted(
            [(old_id, old_index, "overwritten"), (new_id, write_index, "overwritten")]
        )


class TestILMAimUpdates:
    def test_aim_update_stays_in_the_rolled_over_backing_index(self, es_store: ESStore, request, monkeypatch):
        name = f"{_random_name()}_aim"
        es_store.register(name, model_class=Hit, ilm_config=ILMIndexConfig(warm="30d", cold="90d"))
        collection: ESCollection[Any] = getattr(es_store, name)
        client = es_store.client

        def cleanup():
            indices = list(client.indices.get(index=f"{collection.name}-0*"))
            if indices:
                client.indices.delete(index=indices, ignore_unavailable=True)
            client.ilm.delete_lifecycle(name=f"{collection.name}_policy")
            client.indices.delete_index_template(name=f"{collection.name}_template")

        request.addfinalizer(cleanup)
        monkeypatch.setattr(aim_service.comms_service, "emit", lambda *_args, **_kwargs: None)

        record_id = str(uuid4())
        hit = Hit(
            {
                "howler": {"id": record_id, "analytic": "AIM ILM test", "hash": "1234567890abcdef"},
                "message": "historical record",
            }
        )
        collection.save(record_id, hit, refresh="wait_for")
        historical_index = collection.index_name
        client.indices.rollover(alias=collection.name, conditions={"max_docs": 1})
        collection._refresh_ilm_index_name()
        assert collection.index_name != historical_index

        current_record, version = collection.get(record_id, as_obj=False, version=True)
        assert current_record is not None
        calculated_aim = {
            "concern": 42.0,
            "assurance": 0.0,
            "efficacy": 1.0,
            "score": 42.0,
            "ambiguity": 0.0,
            "score_tier": 3,
            "ambiguity_tier": 0,
            "calculated_tier": 3,
            "tier": 3,
            "count": 1,
            "profile_hash": "aim-profile",
        }

        updated_ids, failed_ids = aim_service.update_records_aim(
            collection,
            "hit",
            [aim_service.AimUpdate(record_id, current_record, version, calculated_aim)],
        )

        assert updated_ids == [record_id]
        assert failed_ids == []
        hits = client.search(index=collection.name, query={"ids": {"values": [record_id]}})["hits"]["hits"]
        assert [(hit["_index"], hit["_source"]["howler"]["aim"]["score"]) for hit in hits] == [(historical_index, 42.0)]


class TestILMCorrelationUpdates:
    """Verify correlation updates keep targeting the physical index returned by a read."""

    def test_process_batch_updates_historical_case_hit_and_event_in_place(self, es_store: ESStore, request):  # noqa: C901
        collection_names = {kind: f"{_random_name()}_{kind}" for kind in ("case", "hit", "event")}
        models = {"case": Case, "hit": Hit, "event": Event}
        ilm_index_config = ILMIndexConfig(warm="30d", cold="90d")

        def cleanup():
            client = es_store.client
            for name in collection_names.values():
                full_name = f"{DATASTORE_INDEX_PREFIX}-{name}"
                try:
                    client.indices.delete(index=f"{full_name}-*", ignore_unavailable=True)
                except Exception:
                    logger.warning("Failed to delete correlation test indexes for %s", name, exc_info=True)
                try:
                    client.indices.delete_alias(index="_all", name=full_name)
                except Exception:
                    logger.debug("Correlation test alias %s was already removed", full_name, exc_info=True)
                try:
                    client.ilm.delete_lifecycle(name=f"{full_name}_policy")
                except Exception:
                    logger.debug("Correlation test policy %s was already removed", full_name, exc_info=True)
                try:
                    client.indices.delete_index_template(name=f"{full_name}_template")
                except Exception:
                    logger.debug("Correlation test template %s was already removed", full_name, exc_info=True)

        request.addfinalizer(cleanup)

        collections = {}
        for kind, name in collection_names.items():
            es_store.register(name, model_class=models[kind], ilm_config=ilm_index_config)
            collections[kind] = getattr(es_store, name)

        case_collection = collections["case"]
        hit_collection = collections["hit"]
        event_collection = collections["event"]

        historical_case_id, historical_hit_id, historical_event_id = str(uuid4()), str(uuid4()), str(uuid4())
        current_case_id, current_hit_id, current_event_id = str(uuid4()), str(uuid4()), str(uuid4())
        historical_case = Case(
            {"case_id": historical_case_id, "title": "Historical case title", "summary": "Preserve this summary"}
        )
        historical_hit = Hit(
            {
                "howler": {
                    "id": historical_hit_id,
                    "analytic": "Historical analytic",
                    "hash": "1234567890abcdef",
                },
                "message": "Preserve historical hit message",
            }
        )
        historical_event = Event(
            {
                "howler": {"id": historical_event_id, "hash": "abcdef1234567890"},
                "message": "Preserve historical event message",
            }
        )
        case_collection.save(historical_case_id, historical_case, refresh="wait_for")
        hit_collection.save(historical_hit_id, historical_hit, refresh="wait_for")
        event_collection.save(historical_event_id, historical_event, refresh="wait_for")

        historical_indexes = {kind: collections[kind].index_name for kind in collection_names}
        for collection in collections.values():
            es_store.client.indices.rollover(alias=collection.name, conditions={"max_docs": 1})
            collection._refresh_ilm_index_name()

        current_case = Case({"case_id": current_case_id, "title": "Newest case sentinel", "summary": "Untouched"})
        current_hit = Hit(
            {
                "howler": {"id": current_hit_id, "analytic": "Newest sentinel", "hash": "1234567890abcdef"},
                "message": "Untouched current hit",
            }
        )
        current_event = Event(
            {"howler": {"id": current_event_id, "hash": "abcdef1234567890"}, "message": "Untouched current event"}
        )
        case_collection.save(current_case_id, current_case, refresh="wait_for")
        hit_collection.save(current_hit_id, current_hit, refresh="wait_for")
        event_collection.save(current_event_id, current_event, refresh="wait_for")
        latest_indexes = {kind: collections[kind].index_name for kind in collection_names}
        assert all(latest_indexes[kind] != historical_indexes[kind] for kind in collection_names)

        rule = CaseRule(
            {
                "rule_id": str(uuid4()),
                "query": "*:*",
                "destination": "correlated/{{howler.id}}",
                "author": "ilm-correlation-test",
                "indexes": ["hit", "event"],
            }
        )
        search_results = {
            "items": [
                {"howler": {"id": historical_hit_id}, "__index": "hit"},
                {"howler": {"id": historical_event_id}, "__index": "event"},
            ]
        }

        class IsolatedDatastore:
            case = case_collection
            hit = hit_collection
            event = event_collection

            def __getitem__(self, item_type):
                return getattr(self, item_type)

        isolated_datastore = IsolatedDatastore()
        with (
            patch("howler.services.correlation_service.datastore", return_value=isolated_datastore),
            patch("howler.services.case_service.datastore", return_value=isolated_datastore),
            patch("howler.services.correlation_service.get_active_rules", return_value=[(historical_case_id, rule)]),
            patch("howler.services.correlation_service.search_service.search", return_value=search_results),
            patch("howler.services.correlation_service.comms_service.emit") as emit,
        ):
            added = correlation_service.process_batch([historical_hit_id, historical_event_id])

        assert added == 2
        emit.assert_called_once()

        # Bulk case writes already wait for refresh; explicitly refresh the concrete
        # historical backing indexes as well before asserting their persisted state.
        for kind in ("case", "hit", "event"):
            es_store.client.indices.refresh(index=historical_indexes[kind])

        stored_case = es_store.client.get(index=historical_indexes["case"], id=historical_case_id)["_source"]
        stored_hit = es_store.client.get(index=historical_indexes["hit"], id=historical_hit_id)["_source"]
        stored_event = es_store.client.get(index=historical_indexes["event"], id=historical_event_id)["_source"]
        case_records = [item for item in stored_case["items"] if item.get("type") in {"hit", "event"}]
        assert sorted((item["type"], item["value"]) for item in case_records) == sorted(
            [("hit", historical_hit_id), ("event", historical_event_id)]
        )
        assert stored_case["title"] == "Historical case title"
        assert stored_case["summary"] == "Preserve this summary"
        assert stored_hit["message"] == "Preserve historical hit message"
        assert stored_hit["howler"]["analytic"] == "Historical analytic"
        assert stored_hit["howler"]["related"] == [historical_case_id]
        assert stored_event["message"] == "Preserve historical event message"
        assert stored_event["howler"]["related"] == [historical_case_id]

        assert not es_store.client.exists(index=latest_indexes["case"], id=historical_case_id)
        assert not es_store.client.exists(index=latest_indexes["hit"], id=historical_hit_id)
        assert not es_store.client.exists(index=latest_indexes["event"], id=historical_event_id)
        newest_case = es_store.client.get(index=latest_indexes["case"], id=current_case_id)["_source"]
        newest_hit = es_store.client.get(index=latest_indexes["hit"], id=current_hit_id)["_source"]
        newest_event = es_store.client.get(index=latest_indexes["event"], id=current_event_id)["_source"]
        assert newest_case["title"] == "Newest case sentinel"
        assert newest_case["items"] == []
        assert newest_hit["message"] == "Untouched current hit"
        assert newest_hit["howler"]["related"] == []
        assert newest_event["message"] == "Untouched current event"
        assert newest_event["howler"]["related"] == []


class TestILMLegacyMigration:
    """Verify migration from legacy _hot index to ILM-managed index."""

    def test_migrate_from_hot_to_ilm(self, es_store: ESStore, request):
        """A legacy _hot index should be migrated to -000001 when ILM is enabled."""
        name = _random_name()
        full_name = f"{DATASTORE_INDEX_PREFIX}-{name}"
        hot_index = f"{full_name}_hot"
        ilm_initial = f"{full_name}-000001"

        def cleanup():
            logger.info("Cleaning up migration test collection %r", full_name)
            client = es_store.client
            for idx in [hot_index, ilm_initial]:
                try:
                    client.indices.delete(index=idx, ignore_unavailable=True)
                    logger.debug("Deleted index %s", idx)
                except Exception:
                    logger.warning("Failed to delete index %s", idx, exc_info=True)
            try:
                client.indices.delete_alias(index="_all", name=full_name)
                logger.debug("Deleted alias %s", full_name)
            except Exception:
                logger.warning("Failed to delete alias %s", full_name, exc_info=True)
            try:
                client.ilm.delete_lifecycle(name=f"{full_name}_policy")
                logger.debug("Deleted ILM policy %s_policy", full_name)
            except Exception:
                logger.warning("Failed to delete ILM policy %s_policy", full_name, exc_info=True)
            try:
                client.indices.delete_index_template(name=f"{full_name}_template")
                logger.debug("Deleted index template %s_template", full_name)
            except Exception:
                logger.warning("Failed to delete index template %s_template", full_name, exc_info=True)
            logger.info("Cleanup complete for migration test collection %r", full_name)

        request.addfinalizer(cleanup)

        # Step 1: Create a legacy _hot index manually with some data
        es_store.client.indices.create(
            index=hot_index,
            settings={"number_of_shards": 1, "number_of_replicas": 0},
        )
        es_store.client.indices.put_alias(index=hot_index, name=full_name)
        es_store.client.index(index=full_name, id="legacy_doc", document={"field_s": "from_hot"}, refresh=True)

        # Verify legacy setup
        assert es_store.client.indices.exists(index=hot_index)
        assert es_store.client.indices.exists_alias(name=full_name)

        # Step 2: Register with ILM config — should trigger migration
        ilm_index_config = ILMIndexConfig(warm="30d", cold="90d")
        es_store.register(name, ilm_config=ilm_index_config)
        collection: ESCollection = getattr(es_store, name)

        # Step 3: Verify migration results
        # The ILM initial index should exist
        assert es_store.client.indices.exists(index=ilm_initial)

        # The alias should point to the new ILM index
        aliases = es_store.client.indices.get_alias(index=ilm_initial)
        assert full_name in aliases[ilm_initial]["aliases"]

        # Data should still be accessible
        doc = collection.get("legacy_doc")
        assert doc is not None
        assert doc["field_s"] == "from_hot"

        # The collection's index_name should be updated
        assert collection.index_name == ilm_initial
