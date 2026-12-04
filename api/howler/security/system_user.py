"""Shared system identity used by internal Howler workflows."""

from howler.config import CLASSIFICATION
from howler.odm.models.user import User

SYSTEM_USER = User(
    {
        "uname": "system",
        "name": "system",
        "type": ["admin", "user"],
        "classification": CLASSIFICATION.RESTRICTED,
        "password": "__NO_PASSWORD__",
    }
)
