"""Datastore migration execution record."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

from howler.models import Date, HowlerESModel, Integer, Keyword, export_model, metadata, one_of, register_model


@register_model(
    index=True,
    store=True,
    description="Record of a datastore migration execution.",
    id_field="migration_id",
)
class BaseMigrationRecord(HowlerESModel):
    """Record of a datastore migration execution."""

    migration_id: Keyword
    """The stable identifier of the migration."""
    status: Annotated[str, one_of(["running", "applied"])]
    """The current migration execution status."""
    started_at: Date
    """When execution of the migration started."""
    claim_id: Keyword | None = None
    """Opaque identifier for the execution that owns a running migration claim."""
    applied_at: Date | None = None
    """When the migration completed successfully."""
    affected_documents: Annotated[Integer | None, metadata(ge=0)] = None
    """The number of documents changed by the migration."""


if TYPE_CHECKING:
    MigrationRecord: TypeAlias = BaseMigrationRecord
else:
    MigrationRecord = export_model(BaseMigrationRecord, index="migration")
