from datetime import datetime, timezone
from typing import cast

# DO NOT REMOVE!!! THIS IS MAGIC!
# strptime Thread safe fix... yeah ...
datetime.strptime("2000", "%Y")
# END OF MAGIC


DATEFORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def parse_datetime(value: str | datetime, *, require_timezone: bool = False) -> datetime:
    """Normalize an ISO timestamp or datetime to UTC.

    Args:
        value: ISO timestamp (including a trailing Z or offset) or datetime.
        require_timezone: Reject naive values instead of assuming UTC.
    """
    if isinstance(value, str):
        # Python 3.10's fromisoformat does not understand the Z suffix.
        value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if not isinstance(cast("object", value), datetime):
        raise TypeError("Expected an ISO timestamp or datetime")
    if value.tzinfo is None:
        if require_timezone:
            raise ValueError("Timezone required")
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_datetime(value: datetime) -> str:
    """Format a datetime as a Howler UTC ISO timestamp.

    Args:
        value (datetime): The datetime to format. Timezone-aware datetimes are converted to UTC;
            naive datetimes are formatted as-is with a trailing ``Z``.

    Returns:
        str: The formatted ISO 8601 timestamp string.
    """
    return parse_datetime(value).strftime(DATEFORMAT)


def now_as_iso() -> str:
    """Get the current time as an ISO formatted string."""
    return format_datetime(now_as_datetime())


def now_as_datetime() -> datetime:
    """Get the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)
