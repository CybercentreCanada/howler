"""Fast, idempotent Elasticsearch seeding helpers for API integration tests."""
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false, reportUnknownMemberType=false

from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

from howler.common import loader
from howler.config import config
from howler.datastore.howler_store import HowlerDatastore
from howler.models.clue import Clue
from howler.models.constants import Status
from howler.models.event import Event
from howler.models.hit import Hit
from howler.models.howler_data import Assessment, AssessmentEscalationMap, Escalation
from howler.sample_data.helper import generate_useful_event, generate_useful_hit
from howler.sample_data.random_data import (
    create_overviews,
    create_templates,
    wipe_analytics,
    wipe_events,
    wipe_hits,
)
from howler.sample_data.randomizer import get_random_string
from howler.services import analytic_service

_CLASSIFICATION = loader.get_classification()


def _clue_metadata() -> Clue:
    """Build the standard Clue field-type mapping used by seeded hits."""
    return Clue.model_validate(
        {
            "types": [
                {"field": "destination.user.group.id", "type": "domain"},
                {"field": "dns.response_code", "type": "url"},
                {"field": "file.name", "type": "url"},
                {"field": "faas.name", "type": "domain"},
            ]
        }
    )


def _apply_random_assessment(hit: Hit, users: Sequence[Any]) -> None:
    """Apply an in-memory random assessment/assignment mirroring random_data.create_hits."""
    assessment = random.choice(Assessment.list())
    user = random.choice(users)
    hit.howler.assessment = assessment
    hit.howler.escalation = Escalation(AssessmentEscalationMap[Assessment(assessment).name].value)
    hit.howler.rationale = get_random_string()
    hit.howler.triaged = datetime.now(timezone.utc).isoformat()
    hit.howler.assignment = user.uname
    hit.howler.status = Status.RESOLVED


def _total_count(collection: Any, query: str) -> int:
    return int(collection.search(query, rows=0, track_total_hits=True)["total"])


def _build_seeded_hit(
    hit_idx: int,
    hit_count: int,
    lookups: dict[str, Any],
    users: Sequence[Any],
    user_names: list[str],
    created_hit_ids: list[str],
    event_ids: list[str],
    *,
    ensure_analytic: str | None,
    require_detection: bool,
) -> Hit:
    """Construct a single seeded Hit mirroring random_data.create_hits."""
    hit = generate_useful_hit(
        lookups,
        user_names,
        prune_hit=False,
        hit_ids=created_hit_ids,
        event_ids=event_ids,
    )

    # Ensure the first 20 hits have unrestricted classification for test access.
    if hit_idx < 20:
        hit.classification = _CLASSIFICATION.UNRESTRICTED

    if hit_idx == 0 and ensure_analytic is not None:
        hit.howler.analytic = ensure_analytic
        if require_detection and not hit.howler.detection:
            hit.howler.detection = "Detection 1"
    elif hit_idx + 1 == hit_count:
        hit.howler.analytic = "SecretAnalytic"
        hit.howler.detection = None

    if config.core.clue.enabled and "clue" in type(hit).model_fields:
        setattr(hit, "clue", _clue_metadata())

    if users and random.choice([True, False, False, False]):
        _apply_random_assessment(hit, users)

    return hit


def bulk_create_hits(
    ds: HowlerDatastore,
    hit_count: int,
    *,
    extra_hits: Iterable[dict[str, Any] | Hit] = (),
    with_analytics: bool = True,
    commit: bool = True,
    ensure_analytic: str | None = None,
    require_detection: bool = False,
) -> list[Hit]:
    """Bulk-create random hits (plus optional explicit hits) without per-hit refreshes.

    Mirrors ``howler.sample_data.random_data.create_hits`` semantics while batching index writes
    and analytic creation so integration test setup runs in a fraction of the time.

    Args:
        ds: Active datastore connection.
        hit_count: Number of random hits to generate.
        extra_hits: Optional explicit Hit instances or raw dicts to index alongside random hits.
        with_analytics: When True, save analytic documents for the batch in a single bulk call.
        commit: When True, refresh the hit (and analytic, when written) indices once after bulk indexing.
        ensure_analytic: Optional analytic name guaranteed to be present on at least one generated hit.
        require_detection: When True, guarantee at least one generated hit has a non-empty detection.

    Returns:
        The list of generated Hit objects (excluding ``extra_hits``).
    """
    lookups = loader.get_lookups()
    users = ds.user.search("*:*")["items"]
    user_names = [user.uname for user in users]
    event_ids = [obs["howler"]["id"] for obs in ds.event.search("howler.id:*", rows=200, as_obj=False)["items"]]

    bulk_plan = ds.hit.get_bulk_plan()
    for raw_hit in extra_hits:
        doc_id = raw_hit.howler.id if isinstance(raw_hit, Hit) else raw_hit["howler"]["id"]
        bulk_plan.add_index_operation(doc_id, raw_hit)

    created_hits: list[Hit] = []
    created_hit_ids: list[str] = []
    for hit_idx in range(hit_count):
        hit = _build_seeded_hit(
            hit_idx,
            hit_count,
            lookups,
            users,
            user_names,
            created_hit_ids,
            event_ids,
            ensure_analytic=ensure_analytic,
            require_detection=require_detection,
        )
        bulk_plan.add_index_operation(hit.howler.id, hit)
        created_hits.append(hit)
        created_hit_ids.append(hit.howler.id)

    if bulk_plan.operations:
        ds.hit.bulk(bulk_plan)

    if with_analytics and created_hits and users:
        analytic_service.save_from_hits(created_hits, random.choice(users), refresh="false")

    if commit:
        ds.hit.commit()
        if with_analytics and created_hits and users:
            ds.analytic.commit()

    return created_hits


def bulk_create_events(ds: HowlerDatastore, event_count: int, *, commit: bool = True) -> list[Event]:
    """Bulk-create random events without per-event refreshes.

    Args:
        ds: Active datastore connection.
        event_count: Number of random events to generate.
        commit: When True, refresh the event index once after bulk indexing.

    Returns:
        The list of generated Event objects.
    """
    lookups = loader.get_lookups()
    users = ds.user.search("*:*")["items"]
    user_names = [user.uname for user in users]

    bulk_plan = ds.event.get_bulk_plan()
    created_events: list[Event] = []
    for _ in range(event_count):
        event = generate_useful_event(lookups, user_names, prune=False)
        bulk_plan.add_index_operation(event.howler.id, event)
        created_events.append(event)

    if bulk_plan.operations:
        ds.event.bulk(bulk_plan)

    if commit:
        ds.event.commit()

    return created_events


def ensure_hits(
    ds: HowlerDatastore,
    hit_count: int,
    *,
    exact: bool = False,
    with_analytics: bool = True,
    ensure_analytic: str | None = None,
    require_detection: bool = False,
) -> bool:
    """Ensure the hit index contains the requested seeded records without redundant wipes.

    Args:
        ds: Active datastore connection.
        hit_count: Desired hit count (exact when ``exact=True``, minimum otherwise).
        exact: When True, wipe and reseed if the index count differs from ``hit_count``.
        with_analytics: When True, also ensure analytic docs are created when reseeding.
        ensure_analytic: Optional analytic name that must exist on at least one hit.
        require_detection: When True, at least one hit must have ``howler.detection`` set.

    Returns:
        True if hits were seeded/reseeded, False if existing data satisfied requirements.
    """
    current_total = _total_count(ds.hit, "howler.id:*")
    count_ok = current_total == hit_count if exact else current_total >= hit_count

    analytic_ok = True
    if count_ok and ensure_analytic is not None:
        analytic_ok = _total_count(ds.hit, f'howler.analytic:"{ensure_analytic}"') > 0

    detection_ok = True
    if count_ok and require_detection:
        detection_ok = _total_count(ds.hit, "_exists_:howler.detection") > 0

    if count_ok and analytic_ok and detection_ok:
        return False

    if current_total > 0:
        wipe_hits(ds)
        if with_analytics:
            wipe_analytics(ds)

    bulk_create_hits(
        ds,
        hit_count,
        with_analytics=with_analytics,
        ensure_analytic=ensure_analytic,
        require_detection=require_detection,
    )
    return True


def ensure_events(ds: HowlerDatastore, event_count: int, *, exact: bool = False) -> bool:
    """Ensure the event index contains the requested seeded records without redundant wipes.

    Args:
        ds: Active datastore connection.
        event_count: Desired event count (exact when ``exact=True``, minimum otherwise).
        exact: When True, wipe and reseed if the index count differs from ``event_count``.

    Returns:
        True if events were seeded/reseeded, False if existing data satisfied requirements.
    """
    current_total = _total_count(ds.event, "howler.id:*")
    count_ok = current_total == event_count if exact else current_total >= event_count
    if count_ok:
        return False

    if current_total > 0:
        wipe_events(ds)

    bulk_create_events(ds, event_count)
    return True


def _ensure_seeded_records(
    collection: Any,
    create_records: Callable[[], None],
    required_queries: Sequence[str] = ("*:*",),
) -> bool:
    """Create and commit default records when any required record query has no matches."""
    if all(_total_count(collection, query) > 0 for query in required_queries):
        return False

    create_records()
    collection.commit()
    return True


def ensure_templates(ds: HowlerDatastore) -> bool:
    """Ensure default templates exist in the datastore without redundant reseeding.

    Args:
        ds: Active datastore connection.

    Returns:
        True if templates were created, False if already present.
    """
    return _ensure_seeded_records(
        ds.template,
        lambda: create_templates(ds),
        required_queries=(
            'analytic:"Password Checker" AND type:global AND NOT _exists_:detection',
            'analytic:"Bad Guy Finder" AND type:global AND NOT _exists_:detection',
        ),
    )


def ensure_overviews(ds: HowlerDatastore) -> bool:
    """Ensure default overviews exist in the datastore without redundant reseeding.

    Args:
        ds: Active datastore connection.

    Returns:
        True if overviews were created, False if already present.
    """
    return _ensure_seeded_records(
        ds.overview,
        lambda: create_overviews(ds),
        required_queries=(
            'analytic:"Password Checker" AND NOT _exists_:detection',
            'analytic:"Bad Guy Finder" AND NOT _exists_:detection',
        ),
    )


def ensure_readonly_search_data(
    ds: HowlerDatastore,
    *,
    hit_count: int = 40,
    event_count: int = 40,
    with_templates: bool = False,
    with_overviews: bool = False,
    ensure_analytic: str | None = "Password Checker",
    require_detection: bool = True,
) -> None:
    """Ensure shared baseline data for read-only search suites is present.

    Idempotently checks counts before seeding so consecutive read-only modules reuse
    the same hits, events, analytics, templates, and overviews without wiping.

    Args:
        ds: Active datastore connection.
        hit_count: Exact number of hits required (40 satisfies search_service, search, search_v2, and fuzzy_search).
        event_count: Exact number of events required.
        with_templates: When True, ensure template records exist.
        with_overviews: When True, ensure overview records exist.
        ensure_analytic: Optional analytic name guaranteed on at least one hit.
        require_detection: When True, guarantee at least one hit has ``howler.detection``.
    """
    ensure_events(ds, event_count, exact=True)
    ensure_hits(
        ds,
        hit_count,
        exact=True,
        with_analytics=True,
        ensure_analytic=ensure_analytic,
        require_detection=require_detection,
    )
    if with_templates:
        ensure_templates(ds)
    if with_overviews:
        ensure_overviews(ds)


def add_cloned_users(ds: HowlerDatastore, specs: Sequence[tuple[str, str, str | None]]) -> list[str]:
    """Bulk-add temporary users cloned from the base ``user`` record, skipping any that exist.

    Args:
        ds: Active datastore connection.
        specs: Sequence of ``(doc_id, display_name, uname_override)`` tuples. When
            ``uname_override`` is None, the template user's ``uname`` is preserved.

    Returns:
        List of document IDs newly created so callers can delete only what they added.
    """
    base_user = ds.user.get("user")
    bulk_plan = ds.user.get_bulk_plan()
    created_ids: list[str] = []

    for doc_id, display_name, uname_override in specs:
        if ds.user.exists(doc_id):
            continue
        user_data = base_user.as_primitives(hidden_fields=True)
        user_data["name"] = display_name
        if uname_override is not None:
            user_data["uname"] = uname_override
        bulk_plan.add_index_operation(doc_id, user_data)
        created_ids.append(doc_id)

    if created_ids:
        ds.user.bulk(bulk_plan)
        ds.user.commit()

    return created_ids


def delete_docs(collection: Any, doc_ids: Sequence[str]) -> None:
    """Bulk-delete specific document IDs from a collection and refresh once.

    Args:
        collection: Target ESCollection instance.
        doc_ids: Document IDs to remove.
    """
    if not doc_ids:
        return

    bulk_plan = collection.get_bulk_plan()
    for doc_id in doc_ids:
        bulk_plan.add_delete_operation(doc_id)
    collection.bulk(bulk_plan)
    collection.commit()
