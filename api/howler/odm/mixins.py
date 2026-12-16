"""Datastore convenience mixins for Howler ODM Model classes.

Provides :class:`DatastoreMixin`, a generic mixin that adds a class-level
``store`` property (returning a typed :class:`ESCollection`) and instance-level
``ds`` / ``save`` helpers so that Model subclasses can interact with the
Elasticsearch datastore without boilerplate.
"""

from __future__ import annotations

from operator import attrgetter
from typing import TYPE_CHECKING, Generic, Literal, TypeVar, cast, overload

from howler.common.exceptions import HowlerRuntimeError
from howler.common.loader import datastore
from howler.datastore.collection import ESCollection
from howler.datastore.write_context import WriteContext
from howler.odm.base import Model
from howler.utils.compat import Self

if TYPE_CHECKING:
    from howler.datastore.write_context import WriteCause
    from howler.odm.models.event import Event
    from howler.odm.models.hit import Hit
    from howler.odm.models.user import User

ModelType = TypeVar("ModelType", bound=Model)


class _ObjectsDescriptor(Generic[ModelType]):
    """Descriptor that provides class-level-only access to the model's ESCollection.

    Intended to be accessed exclusively via the class (e.g. ``Case.store``).
    Raises ``AttributeError`` if accessed from an instance to enforce
    cla  # noqa: D205
    """

    @overload
    def __get__(
        self: Self, obj: None, objtype: type[ModelType]
    ) -> ESCollection[ModelType]: ...  # codeql[py/ineffectual-statement]

    @overload
    def __get__(
        self: Self, obj: ModelType, objtype: type[ModelType]
    ) -> ESCollection[ModelType]: ...  # codeql[py/ineffectual-statement]

    def __get__(self, obj: ModelType | None, objtype: type[ModelType] | None = None) -> ESCollection[ModelType]:
        """Return the ESCollection for the owner class.

        Args:
            obj: The instance the descriptor was accessed from, or ``None``
                when accessed via the class.
            objtype: The owner class (e.g. ``Case``, ``Hit``).
        Returns:
            ESCollection[ModelType]: The datastore collection for *objtype*.
        Raises:
            AttributeError: If accessed from an instance (*obj* is not ``None``)
                or if *objtype* cannot be determined.
        """
        if obj is not None:
            raise HowlerRuntimeError(
                f"'{type(obj).__name__}.store' is a class-level property and cannot be accessed from an instance. "
                f"Use '{type(obj).__name__}.store' instead."
            )

        if objtype is None:  # pragma: no cover
            raise HowlerRuntimeError("Cannot resolve owner class for 'store' descriptor.")

        index_name = objtype.__name__.lower()
        return datastore()[index_name]


class DatastoreMixin(Generic[ModelType]):
    """Mixin that provides convenience datastore access to Model instances.

    Generic over ``ModelType`` so that the ``store`` class property returns a
    correctly-typed ``ESCollection[ModelType]``.  Adds a ``ds`` property for
    retrieving the shared datastore connection, a ``store`` class-only property
    for retrieving the model's ESCollection (raises ``AttributeError`` if accessed
    from an instance), and a ``save`` method that persists the current model
    instance using its class name as the index and its configured ID field as the
    document key.
    """

    store: _ObjectsDescriptor = _ObjectsDescriptor()

    @property
    def ds(self):
        """Return the shared datastore instance.

        Returns:
            The singleton datastore connection used for all persistence operations.
        """
        return datastore()

    def save(
        self: Self,
        refresh: Literal["true", "false", "wait_for"] | None = None,
        version: str | None = None,
        *,
        user: User | None = None,
        cause: WriteCause | None = None,
        version_holder: list[str] | None = None,
    ) -> bool:
        """Persist the current model instance to the datastore.

        Determines the target index from the lowercase class name, extracts the
        model's ID from the configured ID field, and saves the instance.
        Returns:
            bool: True if the save operation succeeded, False otherwise.
        """
        if refresh is None:
            refresh = "wait_for"

        index_name = self.__class__.__name__.lower()
        id_field = self.__class__._Model__id_field  # type: ignore[attr-defined]
        current_id = attrgetter(id_field)(self)
        collection = self.ds[index_name]

        if index_name in ("hit", "event") and cause is None:
            raise TypeError(f"A write cause is required when saving a {index_name}.")

        if version_holder is not None:
            result = collection.save(current_id, self, version=version, refresh=refresh, version_holder=version_holder)
        else:
            result = collection.save(current_id, self, version=version, refresh=refresh)

        if index_name in ("hit", "event") and cause is not None:
            # Deferred import: the services package imports the ODM models that use this mixin.
            from howler.services import post_write_service

            write_context = WriteContext(cause=cause, user=user, records=(cast("Hit | Event", self),), refresh=refresh)
            post_write_service.record_saved(index_name, current_id, write_context)

        return result
