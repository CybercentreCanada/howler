"""Delete the Elasticsearch resources created by test runs.

`poetry run test` calls this with its own index prefix once it finishes. To remove leftovers from runs that were killed
before they could clean up, run it without arguments while no other test run is active.
"""

import re
import sys
from collections.abc import Callable, Iterable

import elasticsearch

from build_scripts.run_tests import TEST_PREFIX
from howler.datastore.store import ESStore


def cleanup(client: elasticsearch.Elasticsearch, prefix: str) -> list[str]:
    """Delete the indices, index templates and ILM policies under a prefix.

    Args:
        client: Connection to the Elasticsearch cluster to clean.
        prefix: Resources named `<prefix>-*` are deleted.

    Returns:
        A message for each resource that could not be listed or deleted.
    """
    pattern = f"{prefix}-*"
    failures: list[str] = []

    def delete(kind: str, delete_one: Callable[[str], object], list_names: Callable[[], Iterable[str]]) -> None:
        # The cluster refuses wildcard deletes, so every resource is deleted by name.
        try:
            names = list_names()
        except elasticsearch.NotFoundError:
            return
        except (elasticsearch.ApiError, elasticsearch.TransportError) as e:
            failures.append(f"Could not list {kind}: {e}")
            return

        for name in names:
            try:
                delete_one(name)
            except elasticsearch.NotFoundError:
                pass  # Already gone, which is the outcome we want.
            except (elasticsearch.ApiError, elasticsearch.TransportError) as e:
                failures.append(f"Could not delete {kind} {name}: {e}")

    delete(
        "index",
        lambda name: client.indices.delete(index=name),
        # The pattern also matches aliases, which can point at indices outside the prefix.
        lambda: [
            name for name in client.indices.get(index=pattern, expand_wildcards="all") if name.startswith(f"{prefix}-")
        ],
    )
    delete(
        "index template",
        lambda name: client.indices.delete_index_template(name=name),
        lambda: [template["name"] for template in client.indices.get_index_template(name=pattern)["index_templates"]],
    )
    # A policy can only be deleted once no index uses it, so these go last.
    delete(
        "ILM policy",
        lambda name: client.ilm.delete_lifecycle(name=name),
        lambda: [name for name in client.ilm.get_lifecycle() if name.startswith(f"{prefix}-")],
    )

    return failures


def main():
    """Clean up the prefix given as the only argument, or every test run's leftovers without one."""
    prefix = sys.argv[1] if len(sys.argv) > 1 else TEST_PREFIX
    # Elasticsearch reads commas and wildcards in a name, so only accept a plain run prefix.
    if not re.fullmatch(rf"{TEST_PREFIX}(-[0-9a-f]+)?", prefix):
        sys.exit(f"Refusing to delete resources outside of {TEST_PREFIX}-*: {prefix}")

    with ESStore() as store:
        failures = cleanup(store.client, prefix)

    if failures:
        sys.exit("\n".join(failures))


if __name__ == "__main__":
    main()
