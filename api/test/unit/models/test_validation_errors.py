"""Howler wrappers for Pydantic model validation errors."""

from __future__ import annotations

import pytest
from pydantic import Field, ValidationError

from howler.common.exceptions import HowlerModelValidationError
from howler.models import HowlerBaseModel
from howler.models.event import Event
from howler.models.hit import Hit

VALID_HASH = "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bc"


class AliasedValidationLeaf(HowlerBaseModel):
    value_: int = Field(alias="wire_value", serialization_alias="value")
    metadata_: dict[str, int] = Field(default_factory=dict, alias="wire_metadata", serialization_alias="metadata")


class AliasedValidationRoot(HowlerBaseModel):
    entries: list[AliasedValidationLeaf] = Field(alias="wire_entries", serialization_alias="records")


def test_hit_missing_analytic_keeps_structured_error_and_original_message() -> None:
    with pytest.raises(HowlerModelValidationError) as raised:
        Hit.model_validate({"howler": {"hash": VALID_HASH}})
    err = raised.value
    assert isinstance(err.cause, ValidationError) and err.__cause__ is err.cause
    assert str(err) == str(err.cause) and err.errors == err.cause.errors(include_url=False)
    assert "howler.analytic" in str(err) and "Field required" in str(err)


def test_hit_invalid_score_passes_through_original_input() -> None:
    invalid_input = "INVALID_SCORE_VALUE"
    with pytest.raises(HowlerModelValidationError) as raised:
        Hit.model_validate({"howler": {"analytic": "test", "hash": VALID_HASH, "score": invalid_input}})
    message = str(raised.value)
    assert isinstance(raised.value.cause, ValidationError) and message == str(raised.value.cause)
    assert "howler.score" in message and invalid_input in message and raised.value.errors[0]["input"] == invalid_input


def test_event_model_validator_and_aliased_paths() -> None:
    with pytest.raises(HowlerModelValidationError) as raised:
        Event.model_validate({"howler": {"hash": VALID_HASH, "log": [{"user": "analyst", "key": "field"}]}})
    assert "howler.log.0" in str(raised.value) and "If no explanation provided" in str(raised.value)

    with pytest.raises(HowlerModelValidationError) as raised:
        AliasedValidationRoot.model_validate(
            {"wire_entries": [{"wire_value": "not-an-integer", "wire_metadata": {"customer": "also-not-an-integer"}}]}
        )
    message = str(raised.value)
    assert all(
        part in message
        for part in ("wire_entries.0.wire_value", "wire_entries.0.wire_metadata.customer", "not-an-integer")
    )
