"""Integration tests for the correlation pipeline.

These tests exercise the full path: create case → add rule → ingest hit →
correlate it into the case. They cover both direct processing and the
background worker.
"""

import json
import uuid

import pytest

from howler.datastore.howler_store import HowlerDatastore
from howler.sample_data.random_data import wipe_cases, wipe_hits
from howler.services import correlation_service
from test.conftest import get_api_data
from test.utils.polling import poll_until


def _make_case(title: str = "Correlation Integration Test") -> dict:
    return {
        "title": title,
        "summary": "Integration test case for correlation pipeline.",
    }


def _make_hit(analytic: str = "Test Analytic", kind: str = "alert", provider: str | None = None) -> dict:
    event = {"kind": kind}
    if provider is not None:
        event["provider"] = provider

    return {
        "howler": {
            "analytic": analytic,
            "detection": "Test Detection",
        },
        "event": event,
    }


@pytest.fixture(scope="module")
def datastore(datastore_connection):
    ds: HowlerDatastore = datastore_connection
    try:
        wipe_cases(ds)
        wipe_hits(ds)
        ds.case.commit()
        ds.hit.commit()
        yield ds
    finally:
        wipe_cases(ds)
        wipe_hits(ds)


@pytest.fixture()
def test_case(datastore: HowlerDatastore, login_session):
    """Create a fresh case via the API."""
    session, host = login_session

    resp = get_api_data(
        session,
        f"{host}/api/v2/case",
        method="POST",
        params={"refresh": "wait_for"},
        data=json.dumps(_make_case()),
    )
    case_id = resp["case_id"]

    yield case_id, session, host

    datastore.case.delete(case_id)


class TestCorrelationPipeline:
    """End-to-end tests for case rule correlation."""

    def test_matching_hit_added_to_case(self, test_case, datastore: HowlerDatastore):
        """A hit matching a case rule is added to the case at the rendered path."""
        case_id, session, host = test_case

        # Add a rule targeting event.kind:alert
        rule_data = {
            "query": "event.kind:alert",
            "destination": "alerts/{{howler.analytic}}",
        }
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(rule_data),
        )

        # Ingest a hit that matches the rule
        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(analytic="My Detection", kind="alert")]),
        )
        hit_id = ingest_resp[0]

        # Run the correlation directly.  The background worker may have
        # already processed the hit from the ingestion queue, so we
        # cannot assert on the return value — just ensure the call runs.
        correlation_service.process_batch([hit_id])

        # Verify the case now contains the hit (added by process_batch
        # or the background worker — either is acceptable).
        datastore.case.commit()
        case = datastore.case.get(case_id)
        assert case is not None
        hit_values = [item.value for item in case.items if item.type == "hit"]
        assert hit_id in hit_values

        # Verify the path was rendered
        matching_item = next(item for item in case.items if item.value == hit_id)
        alerts_folder = next(item for item in case.items if item.type == "folder" and item.name == "alerts")
        assert matching_item.name == "My Detection"
        assert matching_item.parent == alerts_folder.id

    def test_deeply_nested_destination_persists_all_folders(self, test_case, datastore: HowlerDatastore):
        """A deeply nested rule destination has every intermediate folder persisted to the case."""
        case_id, session, host = test_case

        parts = ["a", "b", "c", "d", "e", "f", "g", "h"]
        rule_data = {
            "query": "event.kind:alert",
            "destination": "/".join(parts) + "/{{howler.analytic}}",
        }
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(rule_data),
        )
        datastore.case.commit()

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(analytic="Deeply Nested Detection", kind="alert")]),
        )
        hit_id = ingest_resp[0]

        correlation_service.process_batch([hit_id])

        # Re-fetch the case from the datastore to confirm the whole folder chain, not just
        # the in-memory objects mutated by process_batch, was actually persisted.
        datastore.case.commit()
        case = datastore.case.get(case_id)
        assert case is not None

        folders = [item for item in case.items if item.type == "folder"]
        assert len(folders) == len(parts)

        matching_item = next(item for item in case.items if item.value == hit_id)
        assert matching_item.name == "Deeply Nested Detection"

        names_leaf_to_root = []
        current = next((item for item in case.items if item.id == matching_item.parent), None)
        while current is not None:
            names_leaf_to_root.append(current.name)
            current = next((item for item in case.items if item.id == current.parent), None)

        assert names_leaf_to_root == list(reversed(parts))

    def test_non_matching_hit_not_added(self, test_case, datastore: HowlerDatastore):
        """A hit that does not match the rule's query is not added."""
        case_id, session, host = test_case

        rule_data = {
            "query": "event.kind:signal",
            "destination": "signals",
        }
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(rule_data),
        )
        datastore.case.commit()

        # Ingest a hit with event.kind:alert (does NOT match "signal")
        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(analytic="Other", kind="alert")]),
        )
        hit_id = ingest_resp[0]
        datastore.hit.commit()

        added = correlation_service.process_batch([hit_id])

        assert added == 0

        case = datastore.case.get(case_id)
        hit_values = [item.value for item in case.items if item.type == "hit"]
        assert hit_id not in hit_values

    def test_disabled_rule_ignored(self, test_case, datastore: HowlerDatastore):
        """A disabled rule does not trigger correlation."""
        case_id, session, host = test_case

        rule_data = {
            "query": "event.kind:alert",
            "destination": "alerts",
        }
        resp = get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(rule_data),
        )
        rule_id = resp["rules"][-1]["rule_id"]
        datastore.case.commit()

        # Disable the rule
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules/{rule_id}",
            method="PUT",
            params={"refresh": "wait_for"},
            data=json.dumps({"enabled": False}),
        )
        datastore.case.commit()

        # Ingest a matching hit
        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(kind="alert")]),
        )
        hit_id = ingest_resp[0]
        datastore.hit.commit()

        added = correlation_service.process_batch([hit_id])

        assert added == 0

    def test_duplicate_hit_skipped(self, test_case, datastore: HowlerDatastore):
        """Running process_batch twice with the same hit only adds it once."""
        case_id, session, host = test_case

        rule_data = {
            "query": "event.kind:alert",
            "destination": "dup-test",
        }
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(rule_data),
        )

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(kind="alert")]),
        )
        hit_id = ingest_resp[0]

        # The background worker may have already processed the hit from
        # the ingestion queue, so we cannot rely on exact return values.
        first = correlation_service.process_batch([hit_id])
        second = correlation_service.process_batch([hit_id])

        # At most one of the calls (or the worker) should have added the hit.
        assert first + second <= 1

        # The hit must appear exactly once in the case.
        case = datastore.case.get(case_id)
        hit_count = sum(1 for item in case.items if item.type == "hit" and item.value == hit_id)
        assert hit_count == 1


class TestCorrelationWorker:
    """End-to-end tests for the background correlation worker."""

    MAX_WAIT = 15
    POLL_INTERVAL = 0.25

    def _worker_event_provider(self, test_name: str) -> str:
        """Create an event provider that cannot match another test's broad rule."""
        return f"correlation_{test_name}"

    def _wait_for_case_items(self, datastore: HowlerDatastore, case_id: str, hit_ids: list[str]) -> list[str]:
        """Wait for expected hits and return those that were added to the case."""
        expected_hit_ids = set(hit_ids)
        seen_hit_ids: list[str] = []

        def all_hits_added() -> bool:
            nonlocal seen_hit_ids
            datastore.case.commit()
            case = datastore.case.get(case_id)
            if case is None:
                return False

            actual_hit_ids = {item.value for item in case.items if item.type == "hit"}
            seen_hit_ids = [hit_id for hit_id in hit_ids if hit_id in actual_hit_ids]
            return expected_hit_ids <= actual_hit_ids

        try:
            poll_until(
                all_hits_added,
                timeout=self.MAX_WAIT,
                interval=self.POLL_INTERVAL,
                description=f"correlated hits in case {case_id}",
            )
        except TimeoutError:
            # Intentionally continue on timeout so callers can assert on
            # whatever hit IDs were observed before the polling deadline.
            pass

        return seen_hit_ids

    def _add_rule(self, session, host: str, case_id: str, query: str, destination: str) -> None:
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps({"query": query, "destination": destination}),
        )

    def test_worker_adds_matching_hit(self, test_case, datastore: HowlerDatastore):
        """The worker adds a newly ingested hit that matches an active rule."""
        case_id, session, host = test_case
        self._add_rule(
            session,
            host,
            case_id,
            f"event.provider:{self._worker_event_provider('test_worker_adds_matching_hit')}",
            "worker",
        )

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([_make_hit(provider=self._worker_event_provider("test_worker_adds_matching_hit"))]),
        )

        seen_hit_ids = self._wait_for_case_items(datastore, case_id, ingest_resp)
        missing_hit_ids = set(ingest_resp) - set(seen_hit_ids)
        assert not missing_hit_ids, (
            f"Worker did not add hits {missing_hit_ids} to case {case_id} within {self.MAX_WAIT}s"
        )

    def test_worker_renders_destination_path(self, test_case, datastore: HowlerDatastore):
        """The worker renders the matching hit's destination path."""
        case_id, session, host = test_case
        self._add_rule(
            session,
            host,
            case_id,
            f"event.provider:{self._worker_event_provider('test_worker_renders_destination_path')}",
            "worker/{{howler.analytic}}",
        )

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(
                [
                    _make_hit(
                        analytic="Worker Detection",
                        provider=self._worker_event_provider("test_worker_renders_destination_path"),
                    )
                ]
            ),
        )

        seen_hit_ids = self._wait_for_case_items(datastore, case_id, ingest_resp)
        missing_hit_ids = set(ingest_resp) - set(seen_hit_ids)
        assert not missing_hit_ids, (
            f"Worker did not add hits {missing_hit_ids} to case {case_id} within {self.MAX_WAIT}s"
        )
        case = datastore.case.get(case_id)
        assert case is not None
        matching_item = next(item for item in case.items if item.value == ingest_resp[0])
        worker_folder = next(item for item in case.items if item.type == "folder" and item.name == "worker")
        assert matching_item.name == "Worker Detection"
        assert matching_item.parent == worker_folder.id

    def test_worker_handles_multiple_hits(self, test_case, datastore: HowlerDatastore):
        """Multiple hits ingested in sequence are each processed by the worker."""
        case_id, session, host = test_case
        self._add_rule(
            session,
            host,
            case_id,
            f"event.provider:{self._worker_event_provider('test_worker_handles_multiple_hits')}",
            "worker-multi/{{howler.analytic}}",
        )

        hit_ids: list[str] = []
        for _ in range(3):
            hits = []
            for index in range(3):
                hits.append(
                    _make_hit(
                        analytic=f"Multi-{index}",
                        provider=self._worker_event_provider("test_worker_handles_multiple_hits"),
                    )
                )

            added = get_api_data(
                session,
                f"{host}/api/v2/ingest/hit",
                method="POST",
                params={"refresh": "wait_for"},
                data=json.dumps(hits),
            )

            hit_ids = [*hit_ids, *added]
        seen_hit_ids = self._wait_for_case_items(datastore, case_id, hit_ids)
        missing_hit_ids = set(hit_ids) - set(seen_hit_ids)
        assert not missing_hit_ids, (
            f"Worker did not add {len(missing_hit_ids)} hits ({missing_hit_ids}) "
            f"to case {case_id} within {self.MAX_WAIT}s"
        )

    def test_worker_processes_v1_hit_ingestion(self, test_case, datastore: HowlerDatastore):
        """Hits created via v1 /hit are queued and processed by the correlation worker."""
        case_id, session, host = test_case
        analytic = f"v1-hit-worker-{uuid.uuid4().hex}"

        self._add_rule(session, host, case_id, f"howler.analytic:{analytic}", "worker-v1-hit")

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v1/hit/",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps([{"howler": {"analytic": analytic, "score": "0.8"}}]),
        )
        hit_ids = [entry["howler"]["id"] for entry in ingest_resp["valid"]]

        seen_hit_ids = self._wait_for_case_items(datastore, case_id, hit_ids)
        missing_hit_ids = set(hit_ids) - set(seen_hit_ids)
        assert not missing_hit_ids, (
            f"Worker did not add v1 ingested hits {missing_hit_ids} to case {case_id} within {self.MAX_WAIT}s"
        )

    def test_worker_processes_v1_tool_ingestion(self, test_case, datastore: HowlerDatastore):
        """Hits created via v1 tool mapping are queued and processed by the worker."""
        case_id, session, host = test_case
        analytic = f"v1-tool-worker-{uuid.uuid4().hex}"

        self._add_rule(session, host, case_id, f"howler.analytic:{analytic}", "worker-v1-tool")

        ingest_resp = get_api_data(
            session,
            f"{host}/api/v1/tools/test/hits",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(
                {
                    "map": {
                        "analytic": ["howler.analytic"],
                        "file.sha256": ["file.hash.sha256", "howler.hash"],
                        "file.name": ["file.name"],
                        "src_ip": ["source.ip", "related.ip"],
                        "dest_ip": ["destination.ip", "related.ip"],
                        "time.created": ["event.start"],
                        "time.completed": ["event.end"],
                        "raw": ["howler.data"],
                        "zone": ["cloud.availability_zone"],
                    },
                    "hits": [
                        {
                            "analytic": analytic,
                            "file": {
                                "name": "worker-tool-hit.bin",
                                "sha256": "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb",
                            },
                            "src_ip": "10.10.10.10",
                            "dest_ip": "10.10.10.11",
                            "time": {
                                "created": "2026-01-01T00:00:00Z",
                                "completed": "2026-01-01T00:01:00Z",
                            },
                            "zone": "test-zone",
                            "raw": {"analytic": analytic},
                        }
                    ],
                }
            ),
        )
        hit_ids = [entry["id"] for entry in ingest_resp]

        seen_hit_ids = self._wait_for_case_items(datastore, case_id, hit_ids)
        missing_hit_ids = set(hit_ids) - set(seen_hit_ids)
        assert not missing_hit_ids, (
            f"Worker did not add v1 tool ingested hits {missing_hit_ids} to case {case_id} within {self.MAX_WAIT}s"
        )


class TestCorrelationConflicts:
    """Integration coverage for correlation item conflict handling."""

    def _ingest_hits(self, session, host: str, hits: list[dict]) -> list[str]:
        return get_api_data(
            session,
            f"{host}/api/v2/ingest/hit",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps(hits),
        )

    def _add_case_item(self, session, host: str, case_id: str, value: str, name: str) -> None:
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/items",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps({"type": "hit", "value": value, "name": name}),
        )

    def _add_rule(self, session, host: str, case_id: str, destination: str) -> None:
        get_api_data(
            session,
            f"{host}/api/v2/case/{case_id}/rules",
            method="POST",
            params={"refresh": "wait_for"},
            data=json.dumps({"query": "*:*", "destination": destination}),
        )

    def test_matching_name_is_renamed_with_record_id(self, test_case, datastore: HowlerDatastore):
        """A real duplicate name is disambiguated with the correlated hit ID."""
        case_id, session, host = test_case
        hit_ids = self._ingest_hits(
            session,
            host,
            [_make_hit(analytic="Existing"), _make_hit(analytic="Target")],
        )
        self._add_case_item(session, host, case_id, hit_ids[0], "related")

        self._add_rule(session, host, case_id, "related")
        correlation_service.process_batch([hit_ids[1]])

        datastore.case.commit()
        case = datastore.case.get(case_id)
        assert case is not None
        target_item = next(item for item in case.items if item.value == hit_ids[1])
        assert target_item.name == f"related ({hit_ids[1]})"

    def test_duplicate_name_after_renaming_is_skipped(self, test_case, datastore: HowlerDatastore):
        """A real conflict with both candidate names causes correlation to skip the hit."""
        case_id, session, host = test_case
        hit_ids = self._ingest_hits(
            session,
            host,
            [
                _make_hit(analytic="Existing"),
                _make_hit(analytic="Existing Name"),
                _make_hit(analytic="Target"),
            ],
        )
        self._add_case_item(session, host, case_id, hit_ids[0], "related")
        self._add_case_item(session, host, case_id, hit_ids[1], f"related ({hit_ids[2]})")

        self._add_rule(session, host, case_id, "related")
        correlation_service.process_batch([hit_ids[2]])

        datastore.case.commit()
        case = datastore.case.get(case_id)
        assert case is not None
        assert not any(item.value == hit_ids[2] for item in case.items)
