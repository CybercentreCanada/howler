from typing import Any, cast

from howler.common.classification import Classification as ClassificationEngine
from howler.utils.compat import Self


class ClassificationValue(str):
    """Normalized classification string that remembers its originating classification engine."""

    __slots__ = ("engine", "is_user_classification")

    engine: ClassificationEngine
    is_user_classification: bool

    def __new__(cls, engine: ClassificationEngine, value: Any, is_user_classification: bool = False) -> Self:
        """Normalize the classification with the given engine."""
        source = str(value) if isinstance(value, ClassificationValue) else value
        normalized = engine.normalize_classification(source, skip_auto_select=is_user_classification)
        instance = super().__new__(cls, normalized)
        instance.engine = engine
        instance.is_user_classification = is_user_classification
        return instance

    # Values are immutable, so copies share the instance instead of cloning the classification engine.
    def __copy__(self) -> Self:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (self.engine, str(self), self.is_user_classification))

    def get_access_control_parts(self) -> dict[str, Any]:
        """Return the hidden Elasticsearch access-control fields."""
        engine = cast("Any", self.engine)
        return engine.get_access_control_parts(str(self), user_classification=self.is_user_classification)
