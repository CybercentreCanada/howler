"""In-memory stand-in for the datastore, so unit tests can assert on saved state instead of on calls.

``get``, ``multiget``, ``save`` and ``delete`` are implemented, including optimistic-concurrency conflicts
for indexes without ILM. Stub anything else, such as searches, on the collection that needs it.

``test/integration/test_fake_datastore_contract.py`` runs the same expectations against this fake and Elasticsearch.
"""

from collections.abc import Sequence
from copy import deepcopy
from itertools import count
from typing import Any, NamedTuple

from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.exceptions import DataStoreException, MultiKeyError, VersionConflictException
from howler.odm.models.analytic import Analytic
from howler.odm.models.annotation import Annotation
from howler.odm.models.case import Case
from howler.odm.models.event import Event
from howler.odm.models.hit import Hit
from howler.odm.models.notification import Notification


class Write(NamedTuple):
    """One successful save, for the tests where the write options are the behaviour."""

    key: str
    version: str | None
    refresh: str | None


class FakeCollection:
    """In-memory version of the by-ID operations of ``ESCollection``."""

    def __init__(self, model_class: type) -> None:
        """Create an empty collection.

        Args:
            model_class: ODM model that documents are read back as.
        """
        self.model_class = model_class
        self.writes: list[Write] = []
        self._documents: dict[str, tuple[dict[str, Any], str]] = {}
        self._contended: set[str] = set()
        self._sequence = count()

    def save(self, key: str, data: Any, version: str | None = None, refresh: str | None = None) -> str:
        """Store a copy of the document, enforcing the version token.

        Args:
            key: Document ID.
            data: Model instance or dictionary to store.
            version: Expected version token, ``CREATE_TOKEN`` to only create, or None to overwrite.
            refresh: Recorded in ``writes``; every write is immediately visible.

        Returns:
            str: The new version token.

        Raises:
            VersionConflictException: If the document no longer matches ``version``.
        """
        if version:
            self._check_version(key, version)

        if not isinstance(data, self.model_class):
            data = self.model_class(data)

        primitives = data.as_primitives(hidden_fields=True)
        new_version = self._next_version()
        self._documents[key] = (deepcopy(primitives), new_version)
        self.writes.append(Write(key, version, refresh))
        return new_version

    def get(self, key: str, as_obj: bool = True, version: bool = False) -> Any:
        """Return a copy of a document.

        Args:
            key: Document ID.
            as_obj: Return a model instance rather than a dictionary.
            version: Also return the version token.

        Returns:
            The document or None, paired with its version token when ``version`` is True.
        """
        current = self._documents.get(key)
        if current is None:
            return (None, CREATE_TOKEN) if version else None

        primitives, current_version = current
        if key in self._contended:
            self._documents[key] = (primitives, self._next_version())

        document = deepcopy(primitives)
        if as_obj:
            document = self.model_class(document)

        return (document, current_version) if version else document

    def multiget(
        self,
        key_list: Sequence[str],
        as_dictionary: bool = True,
        as_obj: bool = True,
        error_on_missing: bool = True,
        version: bool = False,
    ) -> dict[str, Any] | list[Any]:
        """Fetch distinct documents by ID, matching the datastore multiget options.

        Args:
            key_list: Document IDs; duplicates are removed in first-seen order.
            as_dictionary: Return results keyed by ID rather than as a list.
            as_obj: Return ODM objects rather than dictionaries.
            error_on_missing: Raise when any requested document does not exist.
            version: Include each document's current version token.
        """
        keys = list(dict.fromkeys(key_list))
        output: dict[str, Any] | list[Any] = {} if as_dictionary else []
        missing: list[str] = []

        for key in keys:
            fetched = self.get(key, as_obj=as_obj, version=version)
            document, document_version = fetched if version else (fetched, None)
            if document is None:
                missing.append(key)
                continue

            result = (document, document_version) if version else document
            if isinstance(output, dict):
                output[key] = result
            else:
                output.append(result)

        if missing and error_on_missing:
            raise MultiKeyError(missing, output)

        return output

    def delete(self, key: str, refresh: str | None = None, version: str | None = None) -> bool:
        """Delete a document, enforcing the version token.

        Args:
            key: Document ID.
            refresh: Ignored; every delete is immediately visible.
            version: Expected version token, or None to delete whatever is stored.

        Returns:
            bool: Whether a document was deleted.

        Raises:
            DataStoreException: If ``version`` is ``CREATE_TOKEN``.
            VersionConflictException: If the document no longer matches ``version``.
        """
        if version == CREATE_TOKEN:
            raise DataStoreException("Cannot delete a document using the create version token.")

        if version:
            self._check_version(key, version)

        return self._documents.pop(key, None) is not None

    def contend(self, key: str) -> None:
        """Simulate another writer: every version of this document is stale as soon as it has been read.

        This has no effect on reads of a missing document, so it cannot simulate a race to create one.

        Args:
            key: Document ID.
        """
        self._contended.add(key)

    def _check_version(self, key: str, version: str) -> None:
        """Raise if the stored version, or the absence of a document, does not match the token."""
        current = self._documents.get(key)
        current_version = current[1] if current else CREATE_TOKEN
        if version != current_version:
            raise VersionConflictException(f"Version conflict on {key}: expected {version}, found {current_version}")

    def _next_version(self) -> str:
        """Return an unused version token."""
        return f"{next(self._sequence)}---1"


class FakeDatastore:
    """The collections of ``HowlerDatastore`` that the fake supports."""

    def __init__(self) -> None:
        """Create empty collections."""
        self.case = FakeCollection(Case)
        self.annotation = FakeCollection(Annotation)
        self.hit = FakeCollection(Hit)
        self.event = FakeCollection(Event)
        self.analytic = FakeCollection(Analytic)
        self.notification = FakeCollection(Notification)

    def __getitem__(self, name: str) -> FakeCollection:
        """Return a collection by index name.

        Args:
            name: Index name.

        Returns:
            FakeCollection: The collection.
        """
        return getattr(self, name)
