"""Shared validation for optional HTTP If-Match headers."""

from howler.common.exceptions import VersionConflict


def validate_if_match(version: str, if_match: str | None, resource: str = "Resource") -> None:
    """Reject a stale optional If-Match value before mutating a versioned resource.

    Args:
        version: Current datastore version.
        if_match: Optional If-Match header supplied by the caller.
        resource: Resource name used in the conflict message.

    Raises:
        VersionConflict: If the caller supplied a version other than the current one.
    """
    if if_match is not None and if_match != version:
        raise VersionConflict(f"{resource} version conflict")
