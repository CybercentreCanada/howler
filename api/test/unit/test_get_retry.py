"""Unit tests for the retry flag on ESCollection.get."""

from unittest.mock import MagicMock, patch

import elasticsearch
import pytest

from howler.datastore.collection import CREATE_TOKEN, ESCollection


def _make_collection() -> ESCollection:
    with (
        patch.object(ESCollection, "_ensure_collection"),
        patch.object(ESCollection, "_check_fields"),
    ):
        return ESCollection(MagicMock(), "test")


def _not_found() -> elasticsearch.exceptions.NotFoundError:
    return elasticsearch.exceptions.NotFoundError("document missing", MagicMock(status=404), {})


def test_get_retries_missing_document_once_by_default():
    collection = _make_collection()
    collection.datastore.client.get.side_effect = _not_found()

    with patch("howler.datastore.collection.time.sleep") as sleep:
        assert collection.get("missing") is None

    assert collection.datastore.client.get.call_count == 2
    sleep.assert_called_once()


def test_get_without_retry_makes_a_single_attempt():
    collection = _make_collection()
    collection.datastore.client.get.side_effect = _not_found()

    with patch("howler.datastore.collection.time.sleep") as sleep:
        assert collection.get("missing", as_obj=False, version=True, retry=False) == (None, CREATE_TOKEN)

    assert collection.datastore.client.get.call_count == 1
    sleep.assert_not_called()


def test_with_retries_retries_recovering_shard_state():
    collection = _make_collection()
    recovering = elasticsearch.exceptions.NotFoundError(
        "NotFoundError(404, 'illegal_index_shard_state_exception', 'CurrentState[RECOVERING]')",
        MagicMock(status=404),
        {},
    )
    func = MagicMock(side_effect=[recovering, "ok"], __name__="field_caps")

    with patch("howler.datastore.collection.time.sleep") as sleep:
        assert collection.with_retries(func) == "ok"

    assert func.call_count == 2
    sleep.assert_called_once()
    collection.datastore.connection_reset.assert_called_once()


def test_with_retries_reraises_plain_not_found():
    collection = _make_collection()
    func = MagicMock(side_effect=_not_found(), __name__="get")

    with (
        patch("howler.datastore.collection.time.sleep") as sleep,
        pytest.raises(elasticsearch.exceptions.NotFoundError),
    ):
        collection.with_retries(func)

    assert func.call_count == 1
    sleep.assert_not_called()
