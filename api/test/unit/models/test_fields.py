from __future__ import annotations

import base64
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import ConfigDict, TypeAdapter, ValidationError

from howler.common.classification import InvalidClassification
from howler.common.exceptions import HowlerModelValidationError
from howler.models import (
    IP,
    MAC,
    MD5,
    SHA1,
    SHA256,
    URI,
    Boolean,
    CaseInsensitiveKeyword,
    Classification,
    ClassificationString,
    ClassificationValue,
    Date,
    Domain,
    DynamicMapping,
    Email,
    EmptyableKeyword,
    Float,
    HowlerBaseModel,
    HowlerESModel,
    HowlerHash,
    IndexText,
    Integer,
    Json,
    Keyword,
    Long,
    LowerKeyword,
    PhoneNumber,
    Platform,
    Processor,
    SSDeepHash,
    StrictKeyword,
    Text,
    UnindexedMapping,
    UpperKeyword,
    URIPath,
    matches,
    metadata,
    model_registry,
    one_of,
    validate_field_value,
)

CONFIG_FOLDER = str(Path(__file__).parents[2])
ADAPTER_CONFIG = ConfigDict(arbitrary_types_allowed=True)


@pytest.fixture(autouse=True)
def _classification_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HWL_CONF_FOLDER", CONFIG_FOLDER)


def _dump_ips(model: Any, ip_format: Any) -> dict[str, Any]:
    return model.model_dump(by_alias=True, exclude_none=True, context={"ip_format": ip_format})


@pytest.mark.parametrize(
    ("annotation", "value", "expected"),
    [
        (Boolean, "value", True),
        (Keyword, 123, "123"),
        (StrictKeyword, "value", "value"),
        (EmptyableKeyword, "", ""),
        (UpperKeyword, "MiXeD", "MIXED"),
        (LowerKeyword, "MiXeD", "mixed"),
        (CaseInsensitiveKeyword, "MiXeD", "MiXeD"),
        (Annotated[str, matches(r"^[a-z]+$")], "valid", "valid"),
        (IP, "127.0.0.1", "127.0.0.1"),
        (Domain, "EXAMPLE.com", "example.com"),
        (Email, "Example@example.com", "example@example.com"),
        (URI, "HTTPS://Example.com/path", "https://example.com/path"),
        (URI, "HTTPS://Example.com/HTTPS://Example.com", "https://example.com/HTTPS://Example.com"),
        (URIPath, "/path?q=1", "/path?q=1"),
        (MAC, "aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff"),
        (PhoneNumber, "613-555-0123", "613-555-0123"),
        (SSDeepHash, "3:abc:def", "3:abc:def"),
        (SHA1, "a" * 40, "a" * 40),
        (SHA256, "a" * 64, "a" * 64),
        (HowlerHash, "a" * 32, "a" * 32),
        (MD5, "a" * 32, "a" * 32),
        (Platform, "Linux", "Linux"),
        (Processor, "x64", "x64"),
        (Annotated[str, one_of(["one", "two"])], "one", "one"),
        (Text, "some text", "some text"),
        (IndexText, 123, "123"),
        (Annotated[Integer, metadata(ge=1, le=3)], "2", 2),
        (Annotated[Long, metadata(ge=1, le=3)], "2", 2),
        (Float, "1.5", 1.5),
        (Date, "2024-01-02T03:04:05.000000Z", datetime.fromisoformat("2024-01-02T03:04:05+00:00")),
        (Json, {"key": "value"}, '{"key": "value"}'),
        (Classification, "U", "UNRESTRICTED"),
        (ClassificationString, "UNRESTRICTED", "UNRESTRICTED"),
    ],
)
def test_field_normalization(annotation: Any, value: Any, expected: Any) -> None:
    result = TypeAdapter(annotation, config=ADAPTER_CONFIG).validate_python(value)
    if isinstance(result, ClassificationValue):
        result = str(result)
    assert result == expected


@pytest.mark.parametrize(
    ("annotation", "value"),
    [
        (Keyword, b"bytes"),
        (StrictKeyword, 123),
        (EmptyableKeyword, b"bytes"),
        (UpperKeyword, b"bytes"),
        (LowerKeyword, b"bytes"),
        (CaseInsensitiveKeyword, b"bytes"),
        (Annotated[str, matches(r"^[a-z]+$")], "INVALID"),
        (IP, "999.0.0.1"),
        (Domain, "invalid!domain"),
        (Email, "not-an-email"),
        (URI, "not a uri"),
        (URIPath, "path"),
        (URIPath, "/path with spaces"),
        (MD5, "a" * 32 + "\n"),
        (MAC, "not-a-mac"),
        (PhoneNumber, "not-a-phone"),
        (SSDeepHash, "invalid"),
        (SHA1, "a" * 39),
        (SHA256, "a" * 63),
        (HowlerHash, "G"),
        (MD5, "a" * 31),
        (Platform, "BSD"),
        (Processor, "arm64"),
        (Annotated[str, one_of(["one", "two"])], "three"),
        (Text, ""),
        (Annotated[Integer, metadata(ge=1, le=3)], 0),
        (Annotated[Integer, metadata(ge=1, le=3)], 4),
        (Annotated[Long, metadata(ge=1, le=3)], 0),
        (Annotated[Long, metadata(ge=1, le=3)], 4),
        (Float, "not-a-float"),
        (Date, "not-a-date"),
        (Json, {"not-json"}),
        (ClassificationString, "D//BOB//REL TO SOUP"),
    ],
)
def test_fields_reject_invalid_values(annotation: Any, value: Any) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(annotation, config=ADAPTER_CONFIG).validate_python(value)


def test_defaults_and_null_containers() -> None:
    class Probe(HowlerBaseModel):
        kw: Keyword = "fallback"
        txt: Text = "fallback"
        num: Integer = 7
        flt: Float = 1.5
        empty_kw: EmptyableKeyword = ""
        cls_str: ClassificationString = "UNRESTRICTED"
        choice: Annotated[str, one_of(["one", "two"])] = "one"
        required_items: list[Keyword]
        optional_items: list[Keyword] | None = None
        maybe: Keyword | None = None
        nested_items: list[list[Keyword]] = []
        mapped_items: DynamicMapping[list[Keyword]] = {}
        nested_mapping: list[DynamicMapping[list[Keyword]]] = []

    model = Probe.model_validate(
        {
            "kw": "",
            "txt": None,
            "num": "",
            "flt": 0,
            "empty_kw": None,
            "cls_str": "",
            "choice": None,
            "required_items": None,
            "nested_items": [None, ["a"]],
            "mapped_items": {"k": None},
            "nested_mapping": [{"k": None}],
            "maybe": "",
        }
    )
    assert (model.kw, model.txt, model.num, model.flt, model.empty_kw, model.cls_str, model.choice) == (
        "fallback",
        "fallback",
        7,
        1.5,
        "",
        "UNRESTRICTED",
        "one",
    )
    assert (model.required_items, model.optional_items, model.nested_items, model.mapped_items) == (
        [],
        None,
        [[], ["a"]],
        {"k": []},
    )
    assert model.maybe is None and model.nested_mapping == [{"k": []}]
    with pytest.raises(ValidationError):
        TypeAdapter(DynamicMapping[Integer]).validate_python({"Invalid-Key": 1})
    for annotation, value, expected in [
        (Boolean, None, False),
        (IndexText, None, "None"),
        (Date, None, None),
        (IP, None, None),
        (Domain, "", None),
        (Email, "", None),
        (URI, "", None),
    ]:
        assert TypeAdapter(annotation).validate_python(value) == expected


def test_classification_error_and_access_parts() -> None:
    adapter = TypeAdapter(Classification, config=ADAPTER_CONFIG)
    with pytest.raises(InvalidClassification):
        adapter.validate_python("D//BOB//REL TO SOUP")
    value = adapter.validate_python("U//REL TO D1, D2")
    assert str(value) == "UNRESTRICTED//REL TO DEPARTMENT 1, DEPARTMENT 2"
    assert value == adapter.validate_python(str(value))
    assert value != adapter.validate_python("R//GOD//G1")
    assert value.get_access_control_parts()["__access_lvl__"] == 100
    assert str(adapter.validate_python("U//REL TO D1")) == "UNRESTRICTED//ANY"


def test_optional_metadata_preserves_mapping_and_ip_serialization() -> None:
    class Probe(HowlerESModel):
        address: Annotated[
            IP | None,
            metadata(
                optional=True,
                alias="wire",
                es_name="stored",
                index=False,
                store=False,
                copyto="__text__",
                reference="new",
                sync=False,
            ),
        ] = None
        values: Annotated[DynamicMapping[Integer] | None, metadata(optional=True, index=True, store=True)] = None

    details = model_registry.fields(Probe)["wire"].metadata
    assert details.kind == "IP" and details.optional and details.index is False and details.store is False
    assert details.sync is False and details.copy_to == ("__text__",) and details.reference == "new"
    assert "validation_regex" in dict(details.options)
    storage = model_registry.mapping(Probe)["properties"]["stored"]
    assert storage["type"] == "ip" and storage["index"] is False and storage["doc_values"] is False
    assert storage["copy_to"] == "__text__"
    values = model_registry.fields(Probe)["values"].metadata
    assert values.index is True and values.store is True
    assert model_registry.mapping(Probe)["properties"]["values"]["type"] == "object"
    probe = Probe.model_validate({"wire": "192.0.2.1"})
    assert _dump_ips(probe, "int") == {"wire": int(ip_address("192.0.2.1"))}
    assert base64.b64decode(_dump_ips(probe, "encoded_bytes")["wire"]) == ip_address("192.0.2.1").packed
    with pytest.raises(HowlerModelValidationError):
        Probe.model_validate({"wire": "invalid"})


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("builder, indexed", [(IP, None), (IP, False), (IP, True), (Text, False)])
def test_optional_index_reaches_storage(builder, indexed, array):
    options = {"index": indexed, "copyto": "__text__"}
    annotation = (
        Annotated[
            list[Annotated[builder, metadata(**options)]] | None,
            metadata(es_name="stored", optional=True, alias="wire"),
        ]
        if array
        else Annotated[builder | None, metadata(optional=True, alias="wire", es_name="stored", **options)]
    )
    probe = type("Probe", (HowlerESModel,), {"__annotations__": {"value": annotation}, "value": None})
    leaf = model_registry.flat_fields(probe)["wire"]
    assert leaf.multivalued is array and leaf.metadata.index is indexed
    storage = {"type": "ip" if builder is IP else "text", "copy_to": "__text__"}
    if indexed is not None:
        storage["index"] = indexed
        if builder is IP:
            storage["doc_values"] = indexed
    assert model_registry.mapping(probe)["properties"] == {"stored": storage}
    value = "192.0.2.1"
    model = probe.model_validate({"wire": [value] if array else value})
    expected = int(ip_address(value)) if builder is IP else value
    assert _dump_ips(model, "int") == {"wire": [expected] if array else expected}


def test_serialization_modes() -> None:
    class Child(HowlerBaseModel):
        address: IP
        created: Date

    class Probe(HowlerESModel):
        address: IP
        addresses: list[IP]
        optional_address: IP | None = None
        text: Keyword
        created: Date
        created_by_key: DynamicMapping[Date]
        child: Child

    timestamp = "2026-01-01T00:00:00.000000Z"
    model = Probe.model_validate(
        {
            "address": "127.0.0.1",
            "addresses": ["1.1.1.1", "ff02::1"],
            "optional_address": "192.168.0.1",
            "text": "192.0.2.1",
            "created": timestamp,
            "created_by_key": {"key": timestamp},
            "child": {"address": "10.0.0.1", "created": timestamp},
        }
    )
    for mode in ("encoded_bytes", "int", "str", "unsupported", None):
        data = _dump_ips(model, mode)

        def convert(value):
            if mode == "encoded_bytes":
                return base64.b64encode(ip_address(value).packed).decode()
            return int(ip_address(value)) if mode == "int" else value

        assert data["address"] == convert("127.0.0.1")
        assert data["addresses"] == [convert("1.1.1.1"), convert("ff02::1")]
        assert data["optional_address"] == convert("192.168.0.1") and data["child"]["address"] == convert("10.0.0.1")
        assert data["text"] == "192.0.2.1"
    data = model.as_primitives()
    assert data["created"] == data["child"]["created"] == timestamp
    assert data["created_by_key"] == {"key": timestamp}


class _StrictKeys(HowlerBaseModel):
    values: DynamicMapping[Integer] = {}


class _StrictKeysDespiteUnindexedMetadata(HowlerBaseModel):
    values: Annotated[DynamicMapping[Integer], metadata(index=False, store=False)] = {}


class _LooseKeys(HowlerBaseModel):
    values: UnindexedMapping[Integer] = {}


class _LooseKeysDespiteIndexedMetadata(HowlerBaseModel):
    values: Annotated[UnindexedMapping[Integer], metadata(index=True, store=True)] = {}


@pytest.mark.parametrize(
    ("model", "accepts_loose_keys"),
    [
        (_StrictKeys, False),
        (_StrictKeysDespiteUnindexedMetadata, False),
        (_LooseKeys, True),
        (_LooseKeysDespiteIndexedMetadata, True),
    ],
)
def test_mapping_key_rules_follow_the_alias_for_validation_and_path_resolution(
    model: type[HowlerBaseModel], accepts_loose_keys: bool
) -> None:
    key = "Loose Key"
    for trailing_newline in ("valid\n", "Loose\n"):
        with pytest.raises(HowlerModelValidationError):
            model.model_validate({"values": {trailing_newline: 1}})
        with pytest.raises(ValueError, match="Invalid field for model"):
            validate_field_value(model, f"values.{trailing_newline}", "1")
    if accepts_loose_keys:
        assert model.model_validate({"values": {key: 1}}).model_dump()["values"] == {key: 1}
        assert validate_field_value(model, f"values.{key}", "1") == 1
        return
    with pytest.raises(HowlerModelValidationError):
        model.model_validate({"values": {key: 1}})
    with pytest.raises(ValueError, match="Invalid field for model"):
        validate_field_value(model, f"values.{key}", "1")
