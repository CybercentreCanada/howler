import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from howler.datastore.store import ESStore

API_DIR = Path(__file__).resolve().parents[2]


def _cleanup(prefix: str) -> subprocess.CompletedProcess[str]:
    """Run the cleanup command for a prefix."""
    return subprocess.run(
        [sys.executable, "-m", "build_scripts.cleanup_test_resources", prefix],
        capture_output=True,
        check=False,
        cwd=API_DIR,
        text=True,
        timeout=60,
    )


def _create_resources(client, prefix: str) -> None:
    """Create one of each resource a test run can leave behind."""
    client.indices.create(index=f"{prefix}-hit_hot", settings={"number_of_replicas": 0})
    client.indices.create(index=f"{prefix}-hit_hot__reindex", settings={"number_of_replicas": 0})
    client.indices.put_index_template(name=f"{prefix}-hit_template", index_patterns=[f"{prefix}-hit-*"])
    client.ilm.put_lifecycle(name=f"{prefix}-hit_policy", policy={"phases": {"hot": {"actions": {}}}})


def _existing_resources(client, prefix: str) -> set[str]:
    """Return the names of the resources under a prefix."""
    indices = client.indices.get(index=f"{prefix}-*", expand_wildcards="all")
    templates = client.options(ignore_status=404).indices.get_index_template(name=f"{prefix}-*")
    policies = client.ilm.get_lifecycle()

    return {
        *indices,
        *(template["name"] for template in templates.get("index_templates", [])),
        *(name for name in policies if name.startswith(f"{prefix}-")),
    }


def _delete_resources(client, prefix: str) -> None:
    """Remove whatever _create_resources made."""
    ignoring_missing = client.options(ignore_status=404)
    ignoring_missing.indices.delete(index=f"{prefix}-hit_hot")
    ignoring_missing.indices.delete(index=f"{prefix}-hit_hot__reindex")
    ignoring_missing.indices.delete_index_template(name=f"{prefix}-hit_template")
    ignoring_missing.ilm.delete_lifecycle(name=f"{prefix}-hit_policy")


@pytest.fixture()
def client(config):
    store = ESStore(config)
    if not store.ping():
        pytest.skip("Could not connect to Elasticsearch")

    yield store.client
    store.close()


def test_removes_every_resource_under_the_prefix_and_nothing_else(client):
    prefix = f"howler-test-{uuid4().hex}"
    other_prefixes = [f"howler-test-{uuid4().hex}", f"howler-ci-{uuid4().hex}"]

    try:
        for created in [prefix, *other_prefixes]:
            _create_resources(client, created)

        result = _cleanup(prefix)

        assert result.returncode == 0, result.stdout + result.stderr
        assert _existing_resources(client, prefix) == set()
        for other in other_prefixes:
            assert len(_existing_resources(client, other)) == 4
    finally:
        for created in [prefix, *other_prefixes]:
            _delete_resources(client, created)


@pytest.mark.parametrize("argument", ["{prefix}", "howler-test-0000*,{prefix}"], ids=("other-prefix", "name-list"))
def test_refuses_to_remove_non_test_resources(client, argument: str):
    prefix = f"howler-ci-{uuid4().hex}"

    try:
        _create_resources(client, prefix)

        result = _cleanup(argument.format(prefix=prefix))

        assert result.returncode != 0
        assert len(_existing_resources(client, prefix)) == 4
    finally:
        _delete_resources(client, prefix)


def test_keeps_a_non_test_index_that_has_an_alias_under_the_prefix(client):
    prefix = f"howler-test-{uuid4().hex}"
    other_index = f"howler-ci-{uuid4().hex}"

    try:
        client.indices.create(index=other_index, settings={"number_of_replicas": 0})
        client.indices.put_alias(index=other_index, name=f"{prefix}-hit")

        result = _cleanup(prefix)

        assert result.returncode == 0, result.stdout + result.stderr
        assert client.indices.exists(index=other_index).body
    finally:
        client.options(ignore_status=404).indices.delete(index=other_index)
