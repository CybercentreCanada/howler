from datetime import datetime
from pathlib import Path
from typing import Annotated

import pytest
from howler import models as m
from howler.common.exceptions import HowlerValueError
from howler.models import clue, model_extensions
from howler.models.hit import BaseHit, Hit
from pyspark.sql import types as s

from sync.iceberg.build import build_schema
from sync.services import sync_service


@m.register_model(embedded=True)
class Nested(m.HowlerBaseModel):
    value: m.Keyword
    mapping: m.DynamicMapping[m.Text]


@m.register_model(embedded=True)
class Probe(m.HowlerBaseModel):
    keyword: m.Keyword
    boolean: m.Boolean
    integer: m.Integer
    floating: m.Float
    text: m.Text
    date: m.Date
    compound: Nested
    described: Annotated[m.Keyword, m.metadata(description="parent")]
    items: list[Annotated[m.Integer, m.metadata(description="child")]]
    mapped: Annotated[m.DynamicMapping[m.Text], m.metadata(description="parent")]
    optional_items: list[Annotated[m.Integer | None, m.metadata(description="optional", optional=True)]]
    optional: m.Integer | None = None
    default_date: m.Date = "NOW"
    optional_default: Annotated[m.Text | None, m.metadata(optional=True)] = "value"
    optional_list: list[m.Text] | None = None
    nullable_items: list[Annotated[m.Text | None, m.metadata(optional=True, default="value")]] = []
    default_items: list[Annotated[m.Integer, m.metadata(default=0)]]
    optional_map: Annotated[m.DynamicMapping[m.Text] | None, m.metadata(optional=True)] = None
    nullable_values: m.DynamicMapping[m.Text | None] = {}
    generated_values: m.DynamicMapping[m.UUID]
    lists: m.DynamicMapping[list[Annotated[m.Date, m.metadata(default="NOW")]]]
    optional_compound: Nested | None = None
    flattened: m.FlattenedObject
    flattened_list: m.FlattenedListObject
    optional_flattened: Annotated[m.FlattenedObject | None, m.metadata(optional=True)] = None
    flattened_items: list[m.FlattenedObject]
    excluded: Annotated[m.Keyword, m.metadata(sync=False)]


@m.register_model(embedded=True)
class AnyField(m.HowlerBaseModel):
    raw: object


def _struct(field: s.StructField) -> s.StructType:
    assert isinstance(field.dataType, s.StructType)
    return field.dataType


def test_schema_types_and_nullability():
    for model in (Probe, Probe.model_construct()):
        fields = build_schema(model)
        assert fields.fieldNames() == [name for name in Probe.model_fields if name != "excluded"]
        for name, kind in {
            "keyword": s.StringType,
            "boolean": s.BooleanType,
            "integer": s.IntegerType,
            "floating": s.DoubleType,
            "text": s.StringType,
            "date": s.TimestampType,
            "flattened": s.StringType,
            "flattened_list": s.StringType,
            "optional_flattened": s.StringType,
        }.items():
            assert fields[name].dataType == kind()
        assert fields["flattened_items"].dataType == s.ArrayType(s.StringType(), containsNull=True)
        assert _struct(fields["compound"])["mapping"].dataType == s.MapType(s.StringType(), s.StringType())
        assert fields["items"].dataType == s.ArrayType(s.IntegerType(), containsNull=True)
        assert fields["mapped"].dataType == s.MapType(s.StringType(), s.StringType())
        for name, description in {
            "described": "parent",
            "items": "child",
            "mapped": "parent",
            "optional_items": "optional",
        }.items():
            assert fields[name].metadata == {"description": description}
        for name in ("keyword", "optional", "optional_default", "optional_list", "optional_map", "optional_compound"):
            assert fields[name].nullable
        for name in ("default_date", "nullable_items", "nullable_values"):
            assert not fields[name].nullable
        assert fields["nullable_items"].dataType.containsNull
        assert not fields["default_items"].dataType.containsNull
        assert fields["nullable_values"].dataType.valueContainsNull
        assert not fields["generated_values"].dataType.valueContainsNull
        assert fields["lists"].dataType == s.MapType(s.StringType(), s.ArrayType(s.TimestampType(), containsNull=False))
        assert isinstance(fields["optional_compound"].dataType, s.StructType)
    with pytest.raises(HowlerValueError, match="``Any`` type is not supported"):
        build_schema(AnyField)
    assert build_schema(AnyField, allow_any_as_string=True)["raw"].dataType == s.StringType()


def test_extension_field_types():
    with model_extensions.isolated():
        for name, annotation in {
            "native_str": Annotated[str, m.metadata(default="")],
            "native_int": Annotated[int, m.metadata(default=0)],
            "native_float": Annotated[float, m.metadata(default=0.0)],
            "native_bool": Annotated[bool, m.metadata(default=False)],
            "native_date": Annotated[datetime | None, m.metadata(optional=True, default=None)],
            "native_list": Annotated[list[int], m.metadata(default=[])],
            "native_map": Annotated[m.DynamicMapping[int], m.metadata(default={})],
            "native_map_list": Annotated[m.DynamicMapping[list[float]], m.metadata(default={})],
            "index_text": Annotated[m.IndexText, m.metadata(default="")],
        }.items():
            model_extensions.declare(BaseHit, name, annotation, plugin="test")
        fields = build_schema(model_extensions.finalize(BaseHit))

    assert fields["native_str"].dataType == s.StringType()
    assert fields["native_int"].dataType == s.LongType()
    assert fields["native_float"].dataType == s.DoubleType()
    assert fields["native_bool"].dataType == s.BooleanType()
    assert fields["native_date"].dataType == s.TimestampType()
    assert fields["native_list"].dataType == s.ArrayType(s.LongType(), containsNull=True)
    assert fields["native_map"].dataType == s.MapType(s.StringType(), s.LongType())
    assert fields["native_map_list"].dataType == s.MapType(s.StringType(), s.ArrayType(s.DoubleType()))
    assert fields["index_text"].dataType == s.StringType()
    assert not fields["native_int"].nullable
    assert fields["native_date"].nullable


def test_public_hit_schema_matches_legacy_fields():
    fields = build_schema(Hit)
    assert {name: fields[name].jsonValue() for name in ("tags", "labels", "timestamp")} | {
        "related.ip": _struct(fields["related"])["ip"].jsonValue()
    } == {
        "tags": {
            "name": "tags",
            "type": {"type": "array", "elementType": "string", "containsNull": True},
            "nullable": False,
            "metadata": {"description": "List of keywords used to tag each event."},
        },
        "labels": {
            "name": "labels",
            "type": {"type": "map", "keyType": "string", "valueType": "string", "valueContainsNull": True},
            "nullable": False,
            "metadata": {"description": "Custom key/value pairs."},
        },
        "timestamp": {
            "name": "timestamp",
            "type": "timestamp",
            "nullable": False,
            "metadata": {"description": "Date/time when the event originated."},
        },
        "related.ip": {
            "name": "ip",
            "type": {"type": "array", "elementType": "binary", "containsNull": True},
            "nullable": False,
            "metadata": {"description": "All of the IPs seen on your event."},
        },
    }
    assert _struct(fields["howler"])["labels"].nullable


def test_hit_plugin_schema_and_null_batches(monkeypatch, test_client):
    plugins = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(plugins / "evidence")
    monkeypatch.syspath_prepend(plugins / "sentinel")
    from evidence.models import hit as evidence
    from sentinel.models import hit as sentinel

    with model_extensions.isolated():
        clue.declare_hit_extension()
        evidence.declare_hit_extension()
        sentinel.declare_hit_extension()
        model_extensions.declare(
            BaseHit, "batch", Annotated[list[m.Keyword] | None, m.metadata(optional=True, default=[])], plugin="test"
        )
        model_extensions.declare(
            BaseHit, "batches", Annotated[list[list[m.Keyword] | None], m.metadata(default=[])], plugin="test"
        )
        model_extensions.declare(
            BaseHit, "flat_obj", Annotated[m.FlattenedObject, m.metadata(default={})], plugin="test"
        )
        model_extensions.declare(
            BaseHit,
            "flat_list_obj",
            Annotated[m.FlattenedListObject | None, m.metadata(optional=True, default=None)],
            plugin="test",
        )
        model = model_extensions.finalize(BaseHit)
    fields = build_schema(model)
    assert fields["flat_obj"].dataType == s.StringType()
    assert fields["flat_list_obj"].dataType == s.StringType()
    evidence_field = fields["evidence"]
    assert not evidence_field.nullable and evidence_field.dataType.containsNull
    assert fields["clue"].nullable and _struct(fields["clue"])["types"].dataType.containsNull
    assert fields["sentinel"].nullable and _struct(fields["sentinel"])["alert_id"].nullable
    row = model(howler={"analytic": "Test", "hash": "ab"}, batch=None, batches=[None, ["abc"]]).model_dump(
        by_alias=True
    )
    assert row["batch"] is None and row["batches"] == [None, ["abc"]]
    s._make_type_verifier(s.StructType([fields["batches"], fields["batch"]]))(row)
    assert not fields["batches"].nullable

    model_schema = sync_service.get_model_struct_schema(model)
    assert model_schema == build_schema(model)
    assert {"evidence", "sentinel", "batch"} <= set(model_schema.fieldNames())

    from sync.routes import sync as sync_routes

    monkeypatch.setattr(sync_routes, "Hit", model)
    response = test_client.get("/api/v1/sync/schema/hit")
    assert response.status_code == 200
    response_schema = response.json["api_response"]
    response_fields = {field["name"]: field for field in response_schema["fields"]}
    assert {"evidence", "sentinel", "batch", "flat_obj", "flat_list_obj"} <= set(response_fields)
    assert response_fields["flat_obj"]["type"] == "string"
    assert response_fields["flat_list_obj"]["type"] == "string"
