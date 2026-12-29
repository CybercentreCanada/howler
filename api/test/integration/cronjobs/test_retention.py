import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from howler.cronjobs import retention as retention_cronjob
from howler.cronjobs.retention import _execute_rules, _find_analytics_with_hits, _remove_analytics_without_hits
from howler.datastore.collection import ESCollection
from howler.datastore.exceptions import DataStoreException
from howler.datastore.howler_store import HowlerDatastore
from howler.odm import random_data
from howler.odm.helper import EXAMPLE_ANALYTICS
from howler.odm.models.analytic import Analytic
from howler.odm.models.case import Case, CaseItemTypes
from howler.odm.models.config import RetentionRule
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj
from howler.services import annotation_service
from howler.utils.uid import get_random_id


@pytest.fixture(scope="function")
def expected_analytics():
    return [*EXAMPLE_ANALYTICS, "SecretAnalytic"]


@pytest.fixture(scope="function")
def orphan_analytic_names():
    return [f"OrphanAnalytic{i}" for i in range(10)]


@pytest.fixture(scope="function")
def rule_analytic_name():
    return "RuleAnalytic"


@pytest.fixture(scope="function")
def rule_analytic(rule_analytic_name):
    a: Analytic = random_model_obj(Analytic)
    a.rule = "some rule"
    a.rule_type = "lucene"
    a.detections = ["Rule"]
    a.name = rule_analytic_name
    return a


@pytest.fixture(scope="function")
def orphan_analytics(orphan_analytic_names):
    analytics = []
    for name in orphan_analytic_names:
        a: Analytic = random_model_obj(Analytic)
        a.rule = None
        a.rule_type = None
        a.name = name
        analytics.append(a)
    return analytics


@pytest.fixture(scope="function")
def datastore_connection_with_hits(datastore_connection_no_extra_analytics, orphan_analytics):
    ds = datastore_connection_no_extra_analytics
    for analytic in orphan_analytics:
        ds.analytic.save(analytic.analytic_id, analytic, refresh="false")
    ds.analytic.refresh_all()
    return ds


def _wipe_collection(
    collection: ESCollection[Any], refresh: str | bool, attempts: int = 10, delay: float = 1.0
) -> None:
    """Delete every document, retrying while background action queue workers keep updating hits."""
    for attempt in range(attempts):
        try:
            collection.delete_by_query("*:*", refresh=refresh)
            return
        except DataStoreException:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


@pytest.fixture(scope="function")
def datastore_connection_no_extra_analytics(datastore_connection: HowlerDatastore, expected_analytics: list[str]):
    ds = datastore_connection
    try:
        _wipe_collection(ds.hit, "true")
        _wipe_collection(ds.analytic, "true")
        for index, name in enumerate(expected_analytics):
            analytic = Analytic({"name": name})
            hit = Hit(
                {
                    "howler": {"analytic": name, "hash": f"{index:064x}"},
                    "event": {"created": "NOW"},
                }
            )
            ds.analytic.save(analytic.analytic_id, analytic, refresh="false")
            ds.hit.save(hit.howler.id, hit, refresh="false")
        ds.hit.refresh_all()
        ds.analytic.refresh_all()
        yield ds
    finally:
        _wipe_collection(ds.hit, False)
        _wipe_collection(ds.analytic, False)


@pytest.fixture(scope="function")
def datastore_connection_with_rule_analytics(datastore_connection_with_hits, rule_analytic):
    try:
        datastore_connection_with_hits.analytic.save(rule_analytic.analytic_id, rule_analytic)
        datastore_connection_with_hits.analytic.commit()
        yield datastore_connection_with_hits
    finally:
        datastore_connection_with_hits.analytic.delete(rule_analytic.analytic_id)
        datastore_connection_with_hits.analytic.commit()


@pytest.fixture(scope="function")
def datastore_connection_no_hits(datastore_connection_with_rule_analytics):
    random_data.wipe_hits(datastore_connection_with_rule_analytics)
    yield datastore_connection_with_rule_analytics


@pytest.fixture(scope="function")
def retention_rule_factory():
    def _build_rule(
        name: str = "test-retention-rule",
        *,
        enabled: bool = True,
        query: str = "howler.id:*",
        limit_unit: str = "days",
        limit_amount: int = 36500,
    ) -> RetentionRule:
        return RetentionRule(
            name=name,
            enabled=enabled,
            query=query,
            limit_unit=limit_unit,
            limit_amount=limit_amount,
        )

    return _build_rule


def lists_equivalent(l1: list[str], l2: list[str]):
    return sorted(s.lower() for s in l1) == sorted(s.lower() for s in l2)


def get_analytic_names(ds: HowlerDatastore):
    search_result = ds.analytic.search("id:*")
    analytic_names = [item["name"] for item in search_result["items"]]
    return analytic_names


def get_hit_count(ds: HowlerDatastore) -> int:
    return ds.hit.search("howler.id:*", rows=0, track_total_hits=True)["total"]


def set_all_hit_created(ds: HowlerDatastore, created_at: str) -> None:
    hits = ds.hit.search("howler.id:*", rows=1000)["items"]

    for hit in hits:
        hit.event.created = created_at
        hit.timestamp = created_at
        ds.hit.save(hit.howler.id, hit, refresh="false")

    ds.hit.commit()


def test_remove_analytics_without_hits(datastore_connection_with_hits: HowlerDatastore, expected_analytics: list[str]):
    """Find hit-backed analytics and remove only those without hits."""

    matched_analytics = _find_analytics_with_hits(datastore_connection_with_hits)
    assert lists_equivalent(matched_analytics, expected_analytics)

    analytic_names = get_analytic_names(datastore_connection_with_hits)
    assert len(analytic_names) > len(expected_analytics), "Test setup failure: not enough analytics without hits"

    _remove_analytics_without_hits(datastore_connection_with_hits)

    analytic_names = get_analytic_names(datastore_connection_with_hits)
    assert lists_equivalent(analytic_names, expected_analytics)


def test_remove_analytics_without_hits_does_not_remove_rule_analytics(
    datastore_connection_with_rule_analytics, expected_analytics, rule_analytic_name
):
    """Test that analytics with rules are not removed even if they have no hits"""

    expected_analytics_with_rule = expected_analytics + [rule_analytic_name]

    analytic_names = get_analytic_names(datastore_connection_with_rule_analytics)
    assert len(analytic_names) > len(expected_analytics_with_rule), (
        "Test setup failure: not enough analytics without hits"
    )

    _remove_analytics_without_hits(datastore_connection_with_rule_analytics)

    analytic_names = get_analytic_names(datastore_connection_with_rule_analytics)
    assert lists_equivalent(analytic_names, expected_analytics_with_rule)


def test_only_valid_remove_analytics_without_hits(datastore_connection_no_extra_analytics):
    """Test that no analytics removed if all analytics are valid"""

    before_delete = get_analytic_names(datastore_connection_no_extra_analytics)

    _remove_analytics_without_hits(datastore_connection_no_extra_analytics)

    after_delete = get_analytic_names(datastore_connection_no_extra_analytics)
    assert lists_equivalent(after_delete, before_delete)


def test_no_hits_remove_analytics_without_hits(datastore_connection_no_hits: HowlerDatastore, rule_analytic_name: str):
    """Test that empty hits index clears all analytics except rule analytics"""
    assert _find_analytics_with_hits(datastore_connection_no_hits) == []

    before_delete = get_analytic_names(datastore_connection_no_hits)
    assert len(before_delete) != 0, "Test setup failure: there should be analytics to delete"

    _remove_analytics_without_hits(datastore_connection_no_hits)

    analytic_names = get_analytic_names(datastore_connection_no_hits)
    assert analytic_names == [rule_analytic_name]


def test_too_many_analytics_does_not_run_cleanup(monkeypatch, datastore_connection):
    """Test that if the analytics aggregation fails, the cleanup does not run and no analytics are deleted"""

    # simulate large number of analytics
    monkeypatch.setattr(datastore_connection.analytic, "count", lambda *args, **kwargs: {"count": 65537})

    before_delete = get_analytic_names(datastore_connection)

    with pytest.warns(UserWarning, match="size argument higher than the maximum allowed"):
        _remove_analytics_without_hits(datastore_connection)

    after_delete = get_analytic_names(datastore_connection)
    assert lists_equivalent(after_delete, before_delete)


def test_retention_rechecks_eligibility_and_treats_wildcard_id_literally(
    datastore_connection_no_extra_analytics, monkeypatch
):
    ds = datastore_connection_no_extra_analytics
    wildcard, extended = ds.hit.search("howler.id:*", rows=2)["items"]
    wildcard.howler.id = "*"
    for hit in (wildcard, extended):
        hit.event.created = "1900-01-01T00:00:00Z"
        ds.hit.save(hit.howler.id, hit)
    ds.hit.refresh_all()
    before = get_hit_count(ds)
    delete = ds.hit.delete_by_search_object

    def extend_before_delete(query, **kwargs):
        extended.event.created = "2025-01-01T00:00:00Z"
        ds.hit.save(extended.howler.id, extended, refresh="true")
        return delete(query, **kwargs)

    monkeypatch.setattr(ds.hit, "delete_by_search_object", extend_before_delete)
    result = retention_cronjob._delete_matching_hits(ds, "event.created:{* TO 1901-01-01}")
    assert result.status == "ok" and result.deleted == 1
    assert get_hit_count(ds) == before - 1
    assert ds.hit.get("*") is None and ds.hit.get(extended.howler.id) is not None


def test_retention_deletes_annotations_only_for_removed_hits(datastore_connection_no_extra_analytics, monkeypatch):
    ds = datastore_connection_no_extra_analytics
    expired_hit_id = get_random_id()
    live_hit_id = get_random_id()
    expired_hit = Hit(
        {
            "howler": {"id": expired_hit_id, "analytic": "Retention test", "hash": "a"},
            "event": {"created": "1900-01-01T00:00:00Z"},
        }
    )
    live_hit = Hit({"howler": {"id": live_hit_id, "analytic": "Retention test", "hash": "b"}})
    ds.hit.save(expired_hit_id, expired_hit, refresh="wait_for")
    ds.hit.save(live_hit_id, live_hit, refresh="wait_for")

    user = ds.user.get("admin")
    expired_annotation, _ = annotation_service.create_annotation(
        {
            "link": f"$hit:{expired_hit_id}",
            "rationale": "Expired target note",
            "source": {"method": "analyst"},
        },
        user=user,
        ds=ds,
    )
    live_annotation, _ = annotation_service.create_annotation(
        {
            "link": f"$hit:{live_hit_id}",
            "rationale": "Live target note",
            "source": {"method": "analyst"},
        },
        user=user,
        ds=ds,
    )
    deleted_events = []

    def capture_deleted_event(_name, payload):
        if payload["action"] == "deleted":
            deleted_events.append(payload)

    monkeypatch.setattr(annotation_service.comms_service, "emit", capture_deleted_event)

    try:
        outcome = retention_cronjob._delete_matching_hits(ds, "event.created:{* TO 1901-01-01}")

        assert outcome.status == "ok" and outcome.deleted == 1
        assert ds.annotation.get(expired_annotation["annotation_id"]) is None
        assert ds.annotation.get(live_annotation["annotation_id"]) is not None
        assert [event["annotation"]["annotation_id"] for event in deleted_events] == [
            expired_annotation["annotation_id"]
        ]
    finally:
        ds.annotation.delete(expired_annotation["annotation_id"])
        ds.annotation.delete(live_annotation["annotation_id"])
        ds.hit.delete(expired_hit_id)
        ds.hit.delete(live_hit_id)


def test_retention_related_rule_cleans_case_across_pages(datastore_connection_no_extra_analytics):
    ds = datastore_connection_no_extra_analytics
    hits = ds.hit.search("howler.id:*", rows=3)["items"]
    case = Case(
        {
            "title": "Retention",
            "summary": "Two pages",
            "targets": ["old"],
            "items": [{"type": CaseItemTypes.HIT, "value": hit.howler.id} for hit in hits],
        }
    )
    for hit in hits[:2]:
        hit.event.created = "1900-01-01T00:00:00Z"
        hit.howler.related.append(case.case_id)
        ds.hit.save(hit.howler.id, hit)
    ds.hit.refresh_all()
    ds.case.save(case.case_id, case, refresh="true")
    try:
        outcome = retention_cronjob._delete_matching_hits(
            ds, f"howler.related:{case.case_id} AND event.created:{{* TO 1901-01-01}}", page_size=1
        )
        assert outcome.status == "ok" and outcome.deleted == 2
        saved = ds.case.get(case.case_id)
        assert [item.value for item in saved.items] == [hits[2].howler.id]
        assert saved.targets != ["old"]
    finally:
        ds.case.delete(case.case_id)


def test_execute_rules_deletes_matching_hits(
    datastore_connection_no_extra_analytics: HowlerDatastore, monkeypatch, retention_rule_factory
):
    ds = datastore_connection_no_extra_analytics
    set_all_hit_created(ds, "1900-01-01T00:00:00Z")
    rule = retention_rule_factory(query="howler.id:*", limit_amount=36500)
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", [rule])
    before_count = get_hit_count(ds)

    assert before_count > 0

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert after_count == 0


def test_execute_rules_preserves_non_matching_hits(
    datastore_connection_no_extra_analytics: HowlerDatastore, monkeypatch, retention_rule_factory
):
    ds = datastore_connection_no_extra_analytics
    rule = retention_rule_factory(query="howler.analytic:NonExistentAnalytic99999")
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", [rule])
    before_count = get_hit_count(ds)

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert after_count == before_count

    # A matching query must also preserve records whose timestamps are recent.
    future = (datetime.now(tz=timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    set_all_hit_created(ds, future)
    rule = retention_rule_factory(query="howler.id:*", limit_amount=0)
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", [rule])
    before_count = get_hit_count(ds)

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert after_count == before_count


def test_execute_rules_skips_disabled_rule(
    datastore_connection_no_extra_analytics: HowlerDatastore, monkeypatch, retention_rule_factory
):
    ds = datastore_connection_no_extra_analytics
    set_all_hit_created(ds, "1900-01-01T00:00:00Z")
    rule = retention_rule_factory(enabled=False, query="howler.id:*", limit_amount=36500)
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", [rule])
    before_count = get_hit_count(ds)

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert after_count == before_count


def test_execute_rules_no_rules_is_noop(datastore_connection_no_extra_analytics: HowlerDatastore, monkeypatch):
    ds = datastore_connection_no_extra_analytics
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", [])
    before_count = get_hit_count(ds)

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert after_count == before_count


def test_execute_rules_continues_after_bad_rule(
    datastore_connection_no_extra_analytics: HowlerDatastore, monkeypatch, retention_rule_factory
):
    ds = datastore_connection_no_extra_analytics
    set_all_hit_created(ds, "1900-01-01T00:00:00Z")
    rules = [
        retention_rule_factory(name="bad-rule", query="howler.id:*", limit_amount=36500),
        retention_rule_factory(name="good-rule", query="howler.id:*", limit_amount=36500),
    ]
    monkeypatch.setattr(retention_cronjob.config.system.retention, "rules", rules)

    original_delete_by_query = ds.hit.delete_by_search_object
    call_state = {"count": 0}

    def flaky_delete_by_query(query: dict, *args, **kwargs):
        call_state["count"] += 1

        if call_state["count"] == 1:
            raise Exception("simulated delete failure")

        return original_delete_by_query(query, *args, **kwargs)

    monkeypatch.setattr(ds.hit, "delete_by_search_object", flaky_delete_by_query)
    before_count = get_hit_count(ds)

    assert before_count > 0

    _execute_rules(ds)

    after_count = get_hit_count(ds)
    assert call_state["count"] == 2
    assert after_count == 0
