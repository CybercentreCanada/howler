from datetime import datetime, timezone

# DO NOT REMOVE!!! THIS IS MAGIC!
# strptime Thread safe fix... yeah ...
datetime.strptime("2000", "%Y")
# END OF MAGIC


def now_as_iso() -> str:
    """Get the current time as an ISO formatted string"""
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")
