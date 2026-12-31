import json
from hashlib import sha256
from typing import Any


def canonical_json(value: Any) -> str:
    """Serialize an identity payload as compact, deterministic ASCII JSON.

    Args:
        value: Payload to serialize, stringifying non-JSON values.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def content_digest(value: Any, *, howler_hash: bool = False) -> str:
    """Return the SHA-256 hex digest of a deterministic JSON payload.

    Args:
        value: Payload to hash.
        howler_hash: Preserve the default JSON spacing and strict encoding used by
            hit and event ``howler.hash`` fields.
    """
    payload = json.dumps(value, sort_keys=True, ensure_ascii=True) if howler_hash else canonical_json(value)
    return sha256(payload.encode("utf-8")).hexdigest()
