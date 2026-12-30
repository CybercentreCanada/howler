from typing import Any
from unittest.mock import MagicMock

import pytest

from howler.config import CLASSIFICATION
from howler.odm.models.annotation import Annotation
from howler.odm.models.user import User
from howler.odm.randomizer import random_model_obj
from howler.services import annotation_projection_service
from test.utils.fake_datastore import FakeDatastore


@pytest.mark.parametrize(
    ("requested", "record_fields", "expected_fields"),
    [
        ("howler.id", "howler.id", set()),
        ("howler.id,annotation_id", "howler.id", {"annotation_id"}),
        ("howler.id,__annotations.rationale", "howler.id", {"rationale"}),
        ("annotation_id", "id", {"annotation_id"}),
    ],
)
def test_embedded_annotations_include_only_the_requested_fields(requested, record_fields, expected_fields):
    fields, annotation_fields = annotation_projection_service.split_metadata_fl(requested, {"hit"})

    assert fields == record_fields
    assert set(_embedded_annotation(annotation_fields)) == expected_fields


def test_embedded_annotations_are_complete_when_no_fields_are_requested():
    fields, annotation_fields = annotation_projection_service.split_metadata_fl(None, {"hit"})

    assert fields is None
    assert {"annotation_id", "owner", "rationale", "source"} <= set(_embedded_annotation(annotation_fields))


def _embedded_annotation(fl: str | None) -> dict[str, Any]:
    annotation = Annotation(
        {
            "annotation_id": "ann-1",
            "owner": "analyst",
            "created": "2026-01-01T00:00:00Z",
            "timestamp": "2026-01-01T00:00:00Z",
            "modified_by": "analyst",
            "classification": CLASSIFICATION.UNRESTRICTED,
            "link": {"type": "hit", "id": "hit-1", "ref": "$hit:hit-1"},
            "target": {"timestamp": "2026-01-01T00:00:00Z"},
            "rationale": "Suspicious sender",
            "source": {"method": "analyst", "name": "analyst"},
            "snapshot": {"locked": False},
            "stale_checked": "2026-01-01T00:00:00Z",
        }
    )
    ds = FakeDatastore()
    ds.annotation.stream_search = MagicMock(return_value=iter([annotation]))
    user: User = random_model_obj(User)

    (embedded,) = annotation_projection_service.annotations_by_target([("hit", "hit-1")], user=user, fl=fl, ds=ds)[
        ("hit", "hit-1")
    ]
    return embedded
