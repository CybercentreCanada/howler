import pytest

from howler.common.exceptions import HowlerModelValidationError
from howler.models.event import Event
from howler.models.hit import Hit
from howler.models.log import Log

CHANGE_LOG = {
    "timestamp": "2024-01-02T03:04:05.000000Z",
    "user": "analyst",
    "key": "status",
    "previous_value": "open",
    "new_value": "resolved",
}


@pytest.mark.parametrize(
    ("type_field", "operation"),
    [({}, None), ({"type": None}, None), ({"type": "set"}, "set")],
    ids=["omitted-type", "null-type", "with-type"],
)
@pytest.mark.parametrize(
    ("model", "howler"),
    [(Hit, {"analytic": "test", "hash": "abcd"}), (Event, {"hash": "abcd"})],
)
def test_record_accepts_change_log_with_optional_type(model, howler, type_field, operation):
    record = model.model_validate({"howler": {**howler, "log": [{**CHANGE_LOG, **type_field}]}})
    log = record.howler.log[0]
    assert (log.key, log.previous_value, log.new_value, log.type) == ("status", "open", "resolved", operation)
    serialized = record.as_primitives()["howler"]["log"][0]
    assert serialized == {**CHANGE_LOG, **({"type": operation} if operation is not None else {})}
    assert Log.model_validate(serialized) == log


@pytest.mark.parametrize("missing_key", ["key", "previous_value", "new_value"])
def test_change_log_requires_each_detail_without_explanation(missing_key):
    log_data = {**CHANGE_LOG, "type": "set"}
    del log_data[missing_key]
    with pytest.raises(HowlerModelValidationError, match="If no explanation provided"):
        Log.model_validate(log_data)


def test_log_nullable_explanation_and_invalid_type():
    log = Log.model_validate({**CHANGE_LOG, "previous_value": None, "new_value": None})
    assert log.previous_value is None and log.new_value is None
    with pytest.raises(HowlerModelValidationError):
        Log.model_validate({**CHANGE_LOG, "type": "invalid"})
    assert (
        Log.model_validate(
            {"timestamp": CHANGE_LOG["timestamp"], "user": "analyst", "explanation": "Reviewed"}
        ).explanation
        == "Reviewed"
    )
