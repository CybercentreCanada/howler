"""Shared system identity used by internal Howler workflows."""

from howler.config import CLASSIFICATION
from howler.models.user import User

SYSTEM_USER = User.model_validate(
    {
        "uname": "system",
        "name": "system",
        "type": ["admin", "user"],
        "classification": CLASSIFICATION.RESTRICTED,
        "password": "__NO_PASSWORD__",
    }
)
