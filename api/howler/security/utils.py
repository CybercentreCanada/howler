import base64
import os
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from opentelemetry import trace
from passlib.hash import bcrypt

from howler.common.exceptions import HowlerValueError, InvalidClassification
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION, config
from howler.datastore.operations import OdmUpdateOperation
from howler.odm.base import ClassificationObject

if TYPE_CHECKING:
    from howler.odm.models.user import User

tracer = trace.get_tracer(__name__)
logger = get_logger(__file__)


def is_classification_accessible(
    user: "User | None",
    classification: str | ClassificationObject | None,
) -> bool:
    """Check whether a user can access a document at the given classification.

    This is the per-document counterpart of the ``access_control`` Lucene filter
    applied by search endpoints: documents on access-controlled indexes (hit,
    event, case) must have their classification checked against the requesting
    user's clearance whenever they are fetched or modified directly by ID.

    Admin-type users bypass classification access control entirely, mirroring
    the behaviour of the search filtering path.

    Args:
        user: The requesting user (User ODM object or its primitive dict).
        classification: The classification of the document being accessed.

    Returns:
        True if the user can access the document, False otherwise.
    """
    if user is None:
        return True

    if classification is None:
        return True

    if not (isinstance(classification, str) or isinstance(classification, ClassificationObject)):
        logger.warning("Invalid classification type")
        return False

    if not classification:
        return False

    if "admin" in user.type:
        return True

    try:
        return CLASSIFICATION.is_accessible(
            user.classification or CLASSIFICATION.UNRESTRICTED,
            classification,
        )
    except InvalidClassification:
        return False


# Fields that must never be modified through operation-based update endpoints.
# ``classification`` is protected because script updates bypass ODM serialization,
# so the derived access-control bookkeeping fields (``__access_lvl__``, etc.) would
# silently diverge from the new classification string. The bookkeeping fields
# themselves are protected because the search-time access filter is built directly
# on them (``__access_lvl__:[0 TO <user_lvl>]``); rewriting them rewrites who can
# see a document. ``howler.id`` is the datastore identity and is immutable.
PROTECTED_UPDATE_FIELDS = frozenset(
    {
        "classification",
        "howler.id",
        "__access_lvl__",
        "__access_req__",
        "__access_grp1__",
        "__access_grp2__",
    }
)


def validate_bulk_operation_targets(
    operations: Iterable[tuple[str, str, Any] | OdmUpdateOperation], *, allow_aim_override: bool = False
) -> None:
    """Reject update operations that target protected fields.

    Bulk update endpoints execute operations as datastore scripts, which bypass
    ODM serialization. Operations on ``classification`` or its derived
    ``__access_*`` bookkeeping fields cannot be applied safely through this path
    and would allow users to alter document visibility (their own or others').
    Operations on ``howler.id`` would change the record's datastore identity. Bulk
    scripts may not write ``howler.aim`` because those fields are server-managed.
    Operations on a parent (``SET howler``, ``DELETE howler id``) or child path of a
    protected field are rejected too, since they can rewrite the protected value.

    Args:
        operations: List of ``(operation, key, value)`` tuples from the request.
        allow_aim_override: Skip the bulk AIM guard for the single-record update route,
            which applies its stricter tier-override validation before writing.

    Raises:
        HowlerValueError: If any operation targets a protected field or an AIM field not
            accepted by a bulk update.
    """
    operation_list = list(operations)
    for _, key, _ in operation_list:
        for field in PROTECTED_UPDATE_FIELDS:
            if key == field or field.startswith(f"{key}.") or key.startswith(f"{field}."):
                raise HowlerValueError(f"Cannot modify protected field {field} through bulk updates")

    if not allow_aim_override:
        from howler.services.aim_service import validate_aim_bulk_update_operations

        validate_aim_bulk_update_operations(operation_list)


UPPERCASE = r"[A-Z]"
LOWERCASE = r"[a-z]"
NUMBER = r"[0-9]"
SPECIAL = r'[ !#$@%&\'()*+,-./[\\\]^_`{|}~"]'
PASS_BASIC = (
    [chr(x + 65) for x in range(26)]
    + [chr(x + 97) for x in range(26)]
    + [str(x) for x in range(10)]
    + ["!", "@", "$", "^", "?", "&", "*", "(", ")"]
)


def generate_random_secret(length: int = 25) -> str:
    """Generate a random secret

    Args:
        length (int, optional): The length of the secret. Defaults to 25.

    Returns:
        str: The random secret
    """
    return base64.b32encode(os.urandom(length)).decode("UTF-8")


def get_password_hash(password: str | None) -> str | None:
    """Get a bcrypt hash of the password

    Args:
        password (Optional[str]): The password to hash

    Returns:
        str: The hash of the password
    """
    if password is None or len(password) == 0:
        return None

    return bcrypt.hash(password)


@tracer.start_as_current_span("verify_password")
def verify_password(password: str, pw_hash: str):
    """Use bcrypt to verify a user's password against the hash"""
    try:
        return bcrypt.verify(password, pw_hash)
    except ValueError:
        return False
    except TypeError:
        return False


def get_password_requirement_message(
    lower: bool = True,
    upper: bool = True,
    number: bool = False,
    special: bool = False,
    min_length: int = 12,
) -> str:
    """Get a custom password requirement message based on the configuration values

    Args:
        lower (bool, optional): Must include lowercase? Defaults to True.
        upper (bool, optional): Must include uppercase? Defaults to True.
        number (bool, optional): Must include number? Defaults to False.
        special (bool, optional): Must include special characters? Defaults to False.
        min_length (int, optional): What is the minimum length? Defaults to 12.

    Returns:
        str: The formatted password requirement message
    """
    msg = f"Password needs to be at least {min_length} characters"

    if lower or upper or number or special:
        msg += " with the following characteristics: "
        specs = []
        if lower:
            specs.append("lowercase letters")
        if upper:
            specs.append("uppercase letters")
        if number:
            specs.append("numbers")
        if special:
            specs.append("special characters")

        msg += ", ".join(specs)

    return msg


def check_password_requirements(
    password: str,
    lower: bool = True,
    upper: bool = True,
    number: bool = False,
    special: bool = False,
    min_length: int = 12,
) -> bool:
    """Validate the given password based on the password requirements

    Args:
        password (str): The password to check
        lower (bool, optional): Must include lowercase? Defaults to True.
        upper (bool, optional): Must include uppercase? Defaults to True.
        number (bool, optional): Must include number? Defaults to False.
        special (bool, optional): Must include special characters? Defaults to False.
        min_length (int, optional): What is the minimum length? Defaults to 12.

    Returns:
        bool: Does the password meet the requirements?
    """
    check_upper = re.compile(UPPERCASE)
    check_lower = re.compile(LOWERCASE)
    check_number = re.compile(NUMBER)
    check_special = re.compile(SPECIAL)

    if get_password_hash(password) is None:
        return True

    if len(password) < min_length:
        return False

    if upper and len(check_upper.findall(password)) == 0:
        return False

    if lower and len(check_lower.findall(password)) == 0:
        return False

    if number and len(check_number.findall(password)) == 0:
        return False

    if special and len(check_special.findall(password)) == 0:
        return False

    return True


def get_random_password(alphabet: list | None = None, length: int = 24) -> str:
    """Get a random password

    Args:
        alphabet (Optional[List], optional): The alphabet to base the password on. Defaults to None.
        length (int, optional): The length of the password. Defaults to 24.

    Returns:
        str: The generated password
    """
    if alphabet is None:
        alphabet = PASS_BASIC
    r_bytes = bytearray(os.urandom(length))
    a_list = []

    for byte in r_bytes:
        while byte >= (256 - (256 % len(alphabet))):
            byte = ord(os.urandom(1))
        a_list.append(alphabet[byte % len(alphabet)])

    return "".join(a_list)


def get_disco_url(host_url: str | None):
    """Get the discovery URL based on the current host"""
    if type(host_url) is str and "localhost" not in host_url:
        if not host_url.startswith("http"):
            host_url = f"https://{host_url}"

        original_hostname = urlparse(host_url).hostname

        if original_hostname:
            hostname = re.sub(r"^(.*?)howler(-stg)?(.+)$", r"\1discover\3", original_hostname)

            return f"https://{hostname}/eureka/apps"
        else:
            return config.discovery.url
    else:
        return config.discovery.url


def encryption_key() -> bytes:
    """Return the configured encryption key for JWE payloads."""
    secret_key = config.system.encryption_key
    if secret_key is None:
        raise HowlerValueError("System encryption_key must be configured before encrypting tokens")

    return secret_key.encode("utf-8")
