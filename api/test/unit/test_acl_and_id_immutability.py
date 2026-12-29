"""Focused regression tests for effective ACL fallback and record identity protection."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, Response

from howler.common.exceptions import HowlerValueError
from howler.datastore.exceptions import VersionConflictException
from howler.datastore.operations import OdmUpdateOperation
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj
from howler.security.utils import validate_bulk_operation_targets
from howler.services import case_service, ingest_service
from test.utils.fake_datastore import FakeDatastore

ACCESS_FILTER = "(__access_lvl__:[0 TO 100])"


@pytest.fixture(scope="module")
def request_context() -> Flask:
    app = Flask("test_acl_and_id_immutability")
    app.config.update(SECRET_KEY="test-secret", TESTING=True)
    return app


def _make_user() -> User:
    user: User = random_model_obj(User)
    user.type = ["user"]
    user.access_control = None
    user.api_quota = 1000
    user.is_active = True
    return user


@contextmanager
def _authorized_request(app: Flask, user: User, method: str, payload: Any) -> Generator[None, None, None]:
    with (
        patch("howler.security.login.auth_service") as auth_service,
        patch("howler.security.login.audit"),
        patch("howler.security.login.QUOTA_TRACKER.begin", return_value=True),
        patch("howler.api.QUOTA_TRACKER.end"),
    ):
        auth_service.bearer_auth.return_value = (user, ["R", "W"])
        with app.test_request_context(
            method=method,
            json=payload,
            headers={"Authorization": "Bearer test-token"},
        ):
            yield


def _bulk_payload(field: str, value: str) -> dict[str, Any]:
    return {"query": "howler.id:*", "operations": [["SET", field, value]]}


def _update_by_query_target(api: str) -> tuple[Any, Callable[[User], Response], Callable[[MagicMock], MagicMock]]:
    """Return the route module, a caller, and the datastore update_by_query mock accessor for an API."""
    if api == "v1_hit":
        from howler.api.v1 import hit as hit_api

        return hit_api, lambda user: hit_api.update_by_query(user=user), lambda ds: ds.return_value.hit.update_by_query
    from howler.api.v2 import ingest as ingest_api

    return (
        ingest_api,
        lambda user: ingest_api.update_by_query(indexes="hit", user=user),
        lambda ds: ds.return_value.__getitem__.return_value.update_by_query,
    )


class TestEffectiveAccessControlFallback:
    """Search/update entry points must use the effective ACL for legacy users."""

    @pytest.mark.parametrize("api", ["v1_hit", "v2_ingest"])
    def test_update_by_query_resolves_missing_access_control(self, monkeypatch, request_context: Flask, api):
        module, call, update_by_query = _update_by_query_target(api)
        user = _make_user()
        resolver = MagicMock(return_value=ACCESS_FILTER)
        datastore = MagicMock()
        update_by_query(datastore).return_value = 1
        monkeypatch.setattr(module.user_service, "resolve_user_access_control", resolver)
        monkeypatch.setattr(module, "datastore", datastore)

        with _authorized_request(request_context, user, "PUT", _bulk_payload("howler.status", "open")):
            response: Response = call(user)

        assert response.status_code == 200
        resolver.assert_called_once_with(user)
        assert update_by_query(datastore).call_args.kwargs["access_control"] == ACCESS_FILTER

    def test_assigned_hits_resolves_missing_access_control(self, monkeypatch, request_context: Flask):
        from howler.api.v1 import hit as hit_api

        user = _make_user()
        resolver = MagicMock(return_value=ACCESS_FILTER)
        search = MagicMock(return_value={"items": [], "next_deep_paging_id": None})
        monkeypatch.setattr(hit_api.user_service, "resolve_user_access_control", resolver)
        monkeypatch.setattr(hit_api.hit_service, "search", search)

        with _authorized_request(request_context, user, "GET", None):
            response: Response = hit_api.get_assigned_hits(user=user)

        assert response.status_code == 200
        resolver.assert_called_once_with(user)
        assert search.call_args.kwargs["filters"] == [ACCESS_FILTER]

    def test_hide_cases_resolves_missing_access_control(self, monkeypatch):
        user = _make_user()
        resolver = MagicMock(return_value=ACCESS_FILTER)
        datastore = MagicMock()
        datastore.return_value.case.stream_search.return_value = iter([])
        datastore.return_value.case.get.return_value = (None, "v1")
        monkeypatch.setattr(case_service.user_service, "resolve_user_access_control", resolver)
        monkeypatch.setattr(case_service, "datastore", datastore)

        case_service.hide_cases({"case-001"}, user=user)

        resolver.assert_called_once_with(user)
        assert datastore.return_value.case.stream_search.call_args.kwargs["access_control"] == ACCESS_FILTER


class TestHowlerIdOperationProtection:
    """Operation-based updates must reject every operation aimed at howler.id."""

    def test_validator_accepts_update_operation_objects(self):
        with pytest.raises(HowlerValueError, match="protected field howler.id"):
            validate_bulk_operation_targets([OdmUpdateOperation("SET", "howler.id", "other-id")])

    @pytest.mark.parametrize(
        "operation",
        [("SET", "howler", {"id": "other-id"}), ("DELETE", "howler", "id"), ("SET", "howler.id.extra", "x")],
    )
    def test_validator_rejects_parent_and_child_paths(self, operation: tuple[str, str, Any]):
        with pytest.raises(HowlerValueError, match="protected field howler.id"):
            validate_bulk_operation_targets([operation])

    def test_validator_allows_sibling_fields(self):
        validate_bulk_operation_targets([("SET", "howler.status", "open"), ("SET", "howler.identifier", "x")])

    def test_single_hit_update_invokes_validator(self, monkeypatch, request_context: Flask):
        from howler.api.v1 import hit as hit_api

        user = _make_user()
        validator = MagicMock(wraps=validate_bulk_operation_targets)
        update_hit = MagicMock()
        monkeypatch.setattr(hit_api, "validate_bulk_operation_targets", validator)
        monkeypatch.setattr(hit_api, "is_classification_accessible", lambda *_args: True)
        monkeypatch.setattr(hit_api.hit_service, "update_hit", update_hit)

        with _authorized_request(request_context, user, "PUT", [["SET", "howler.id", "other-id"]]):
            response: Response = hit_api.update_hit("hit-001", user=user, record=MagicMock(), server_version="v1")

        assert response.status_code == 400
        validator.assert_called_once()
        update_hit.assert_not_called()

    @pytest.mark.parametrize("api", ["v1_hit", "v2_ingest"])
    def test_bulk_update_invokes_validator(self, monkeypatch, request_context: Flask, api):
        module, call, update_by_query = _update_by_query_target(api)
        user = _make_user()
        validator = MagicMock(wraps=validate_bulk_operation_targets)
        datastore = MagicMock()
        monkeypatch.setattr(module, "validate_bulk_operation_targets", validator)
        monkeypatch.setattr(module, "datastore", datastore)

        with _authorized_request(request_context, user, "PUT", _bulk_payload("howler.id", "other-id")):
            response: Response = call(user)

        assert response.status_code == 400
        validator.assert_called_once()
        update_by_query(datastore).assert_not_called()

    @pytest.mark.parametrize("api", ["v1_hit", "v2_ingest"])
    @pytest.mark.parametrize(
        "operation",
        [
            ["SET", "howler.aim.score", 5],
            ["SET", "howler.aim", {"score": 5}],
            ["SET", "howler", {"aim": {"score": 5}}],
            ["SET", "howler", {"assignment": "analyst"}],
            ["DELETE", "howler", "aim"],
        ],
    )
    def test_bulk_update_rejects_aim_in_every_field_form(
        self, monkeypatch, request_context: Flask, api: str, operation: list[Any]
    ):
        module, call, update_by_query = _update_by_query_target(api)
        user = _make_user()
        datastore = MagicMock()
        monkeypatch.setattr(module, "datastore", datastore)
        payload = {"query": "howler.id:*", "operations": [operation]}

        with _authorized_request(request_context, user, "PUT", payload):
            response: Response = call(user)

        assert response.status_code == 400
        update_by_query(datastore).assert_not_called()


@pytest.fixture
def ingest_datastore(monkeypatch):
    ds = FakeDatastore()
    monkeypatch.setattr(ingest_service, "datastore", lambda: ds)
    monkeypatch.setattr(ingest_service.post_write_service, "record_saved", MagicMock())
    return ds


def _stored_version(ds: FakeDatastore, record_type: type, index: str) -> tuple[Any, str]:
    """Store a record at ``path-id`` and return it with its version token."""
    record = random_model_obj(record_type)
    record.howler.id = "path-id"
    version = ds[index].save("path-id", record)
    ds[index].writes.clear()
    return record, version


class TestValidateHowlerIdUnchanged:
    """The shared validator guards routes and overwrite_record alike."""

    @pytest.mark.parametrize(
        "fields",
        [
            {"howler.id": "different-id"},
            {"howler.id.extra": "path-id"},
            {"howler": {"id": "different-id"}},
        ],
    )
    def test_rejects_changed_or_child_howler_id(self, fields: dict[str, Any]):
        with pytest.raises(HowlerValueError, match="Cannot change howler.id during overwrite."):
            ingest_service.validate_howler_id_unchanged(fields, "path-id")

    @pytest.mark.parametrize(
        "fields",
        [
            {},
            {"howler.id": "path-id"},
            {"howler": {"id": "path-id"}},
            {"classification": "U"},
        ],
    )
    def test_accepts_unchanged_howler_id(self, fields: dict[str, Any]):
        ingest_service.validate_howler_id_unchanged(fields, "path-id")


class TestOverwriteRecordIdentity:
    """Overwrite writes must keep the path ID and embedded howler ID aligned."""

    @pytest.mark.parametrize("record_type", [Hit, Event])
    def test_model_overwrite_rejects_mismatched_howler_id(self, record_type, ingest_datastore):
        record = random_model_obj(record_type)
        record.howler.id = "different-id"

        with pytest.raises(HowlerValueError, match="Cannot change howler.id"):
            ingest_service.overwrite_record("hit", "path-id", record, version="v1")

        assert ingest_datastore.hit.writes == []

    @pytest.mark.parametrize(("record_type", "index"), [(Hit, "hit"), (Event, "event")])
    def test_model_overwrite_allows_matching_howler_id(self, record_type, index: str, ingest_datastore):
        record, version = _stored_version(ingest_datastore, record_type, index)
        record.howler.hash = "deadbeef"

        new_version = ingest_service.overwrite_record(index, "path-id", record, version=version)

        saved, saved_version = ingest_datastore[index].get("path-id", version=True)
        assert saved.howler.hash == "deadbeef"
        assert new_version == saved_version

    @pytest.mark.parametrize(
        "record",
        [
            {"howler.id": "different-id"},
            {"howler": {"id": "different-id"}},
            {"howler.id": "path-id", "howler": {"id": "different-id"}},
            {"howler.id.extra": "path-id"},
            {"howler.id": "path-id", "howler.id.extra": "value"},
        ],
    )
    def test_dict_overwrite_rejects_mismatched_howler_id(self, record: dict[str, Any], ingest_datastore):
        with pytest.raises(HowlerValueError, match="Cannot change howler.id"):
            ingest_service.overwrite_record("hit", "path-id", record, version="v1")

        assert ingest_datastore.hit.writes == []

    @pytest.mark.parametrize("id_forms", [("flat",), ("nested",), ("flat", "nested")])
    def test_dict_overwrite_allows_matching_howler_id(self, id_forms: tuple[str, ...], ingest_datastore):
        record, version = _stored_version(ingest_datastore, Hit, "hit")
        data = record.as_primitives(hidden_fields=True)
        del data["howler"]["id"]
        data["howler"]["hash"] = "deadbeef"
        if "flat" in id_forms:
            data["howler.id"] = "path-id"
        if "nested" in id_forms:
            data["howler"]["id"] = "path-id"

        ingest_service.overwrite_record("hit", "path-id", data, version=version)

        assert ingest_datastore.hit.get("path-id").howler.hash == "deadbeef"

    def test_overwrite_does_not_replace_concurrent_changes(self, ingest_datastore):
        record, version = _stored_version(ingest_datastore, Hit, "hit")
        ingest_datastore.hit.save("path-id", record)

        with pytest.raises(VersionConflictException):
            ingest_service.overwrite_record("hit", "path-id", record, version=version)
