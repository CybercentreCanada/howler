from typing import Annotated

import pytest
from howler.models import metadata, model_extensions
from howler.models.azure import Azure
from howler.models.ecs.file import File
from howler.models.hit import BaseHit

from sentinel.actions import azure_emit_hash
from sentinel.models.hit import declare_hit_extension
from sentinel.odm.hit import generate


@pytest.mark.parametrize("azure", [None, Azure(tenant_id="old")])
def test_sentinel_extension(azure):
    with model_extensions.isolated():
        declare_hit_extension()
        hit = model_extensions.finalize(BaseHit).model_construct(azure=azure)
        fields, result = generate(hit)
        assert fields == ["sentinel"] and result is hit
        assert hit.sentinel.id == "example-sentinel-id" and hit.azure.tenant_id == "example-tenant-id"


def test_hash_specification_includes_extensions(monkeypatch):
    with model_extensions.isolated():
        declare_hit_extension()
        model_extensions.declare(BaseHit, "extra_file", Annotated[File | None, metadata(default=None)], plugin="test")
        monkeypatch.setattr(azure_emit_hash, "Hit", BaseHit)
        base_fields = azure_emit_hash.specification()["steps"][0]["options"]["field"]
        assert "extra_file.hash.sha256" not in base_fields

        hit_type = model_extensions.finalize(BaseHit)
        monkeypatch.setattr(azure_emit_hash, "Hit", hit_type)
        monkeypatch.setattr(azure_emit_hash, "datastore", lambda: pytest.fail("Specification opened a datastore"))
        fields = azure_emit_hash.specification()["steps"][0]["options"]["field"]
        assert {"file.hash.sha256", "extra_file.hash.sha256"} <= set(fields)
