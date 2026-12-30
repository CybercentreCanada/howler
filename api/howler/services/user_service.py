from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from authlib.integrations.flask_client import OAuth
from flask import current_app, request
from opentelemetry import trace

from howler.common.exceptions import (
    AccessDeniedException,
    HowlerValueError,
    InvalidClassification,
    InvalidDataException,
)
from howler.common.loader import datastore
from howler.common.logging import get_logger
from howler.config import CLASSIFICATION, config
from howler.helper.oauth import fetch_avatar, parse_profile
from howler.odm.models.user import User
from howler.odm.models.view import View
from howler.utils.dispatch_context import get_dispatch_cache_value, set_dispatch_cache_value
from howler.utils.str_utils import safe_str

if TYPE_CHECKING:
    from howler.datastore.collection import ESCollection

ACCOUNT_USER_MODIFIABLE = ["name", "email", "avatar", "password", "dashboard", "refresh_rate"]

logger = get_logger(__file__)
tracer = trace.get_tracer(__name__)


@overload
def get_user(id: str, as_odm: Literal[True], version: Literal[True]) -> tuple[User | None, str]: ...


@overload
def get_user(
    id: str, *, as_odm: Literal[True], version: Literal[True], user: User | None
) -> tuple[User | None, str]: ...


@overload
def get_user(id: str, as_odm: Literal[True], version: Literal[False]) -> User | None: ...


@overload
def get_user(id: str, as_odm: Literal[False], version: Literal[True]) -> tuple[dict[str, Any] | None, str]: ...


@overload
def get_user(id: str, as_odm: Literal[False], version: Literal[False]) -> dict[str, Any] | None: ...


@overload
def get_user(id: str) -> dict[str, Any] | None: ...


def get_user(
    id: str,
    as_odm=False,
    version=False,
    user: User | None = None,
):
    """Retrieve a user from the datastore.

    Args:
        id: Unique identifier of the user
        as_odm: Whether to return an ODM object (True) or dictionary (False)
        version: Whether to also return the version token
        user: Accepted for compatibility with add_etag; not used to filter the result

    Returns:
        The user, or None if it doesn't exist. When version is True, a tuple of that value and the version token.
    """
    return datastore().user.get(key=id, as_obj=as_odm, version=version)


def convert_user(user: User) -> dict[str, Any]:
    """Converts a User ODM into a dict for frontend usage, stripping out private or irrelevant fields.

    Args:
        user (User): The user object to parse

    Returns:
        dict: The parsed user data object
    """
    user_data = {
        k: v
        for k, v in user.as_primitives().items()
        if k
        in [
            "classification",
            "email",
            "groups",
            "is_active",
            "name",
            "type",
            "uname",
            "api_quota",
            "favourite_views",
            "favourite_analytics",
            "dashboard",
            "refresh_rate",
        ]
    }

    user_data["apikeys"] = [
        (key, value["acl"], value["expiry_date"])
        for key, value in cast("User", datastore().user.get(user.uname)).apikeys.items()
    ]

    user_data["avatar"] = datastore().user_avatar.get(user.uname)
    user_data["username"] = user_data.pop("uname")
    user_data["is_admin"] = "admin" in user_data["type"]
    user_data["roles"] = list(set(user_data.pop("type")))

    return user_data


@tracer.start_as_current_span(f"{__name__}.parse_user_data")
def parse_user_data(  # noqa: C901
    data: dict,
    oauth_provider: str,
    skip_setup: bool = True,
    access_token: str | None = None,
) -> User:
    """Convert a JSON Web Token into a Howler User.

    Args:
        data (dict): The JWT to parse
        oauth_provider (str): The provider of the JWT
        skip_setup (bool, optional): Skip the extra setup steps we run at login, for performance reasons.
            Defaults to True.
        access_token (str, optional): The access token to use when fetching the user's avatar. Defaults to None.

    Raises:
        InvalidDataException: Some required data was missing.
        AccessDeniedException: The user is not permitted to access the application, or user auto-creation is disabled
            and the user doesn't exist in the database.

    Returns:
        User: The parsed User ODM
    """
    if not data or not oauth_provider:
        raise InvalidDataException("Both the JWT and OAuth provider must be supplied")

    oauth = current_app.extensions.get("authlib.integrations.flask_client")
    if not oauth:  # pragma: no cover
        logger.critical("Authlib integration missing!")
        raise HowlerValueError("Authlib integration missing!")

    provider: OAuth = oauth.create_client(oauth_provider)

    if "id_token" in data and provider.parse_id_token:
        data = provider.parse_id_token(
            data, nonce=request.args.get("nonce", data.get("userinfo", {}).get("nonce", None))
        )

    oauth_provider_config = config.auth.oauth.providers[oauth_provider]

    if not data and oauth_provider_config.user_get and provider.get:
        response = provider.get(oauth_provider_config.user_get)
        if response.ok:
            data = response.json()

    user_data = parse_profile(data, oauth_provider_config)

    if len(oauth_provider_config.required_groups) > 0:
        required_groups = set(oauth_provider_config.required_groups)
        if len(required_groups) != len(required_groups & set(user_data["groups"])):
            logger.warning(
                f"User {user_data['uname']} is missing groups from their JWT:"
                f" {', '.join(required_groups - (required_groups & set(user_data['groups'])))}"
            )
            raise AccessDeniedException("This user is not allowed access to the system")

    has_access = user_data.pop("access", False)
    storage = datastore()
    current_user: dict[str, Any] | None = None
    if has_access and user_data["email"] is not None:
        # Find if user already exists
        users: list[dict[str, Any]] = storage.user.search(f"email:{user_data['email']}", fl="*", as_obj=False)["items"]

        if users:
            current_user = users[0]
            # Do not update username and password from the current user
            user_data["uname"] = current_user.get("uname", user_data["uname"])
            user_data.pop("password", None)
        else:
            if user_data["uname"] != user_data["email"]:
                # Username was computed using a regular expression, lets make sure we don't
                # assign the same username to two users
                exists = storage.user.exists(user_data["uname"])
                if exists:
                    count = 1
                    new_uname = f"{user_data['uname']}{count}"
                    while storage.user.exists(new_uname):
                        count += 1
                        new_uname = f"{user_data['uname']}{count}"
                    user_data["uname"] = new_uname
            current_user = {}

        username = user_data["uname"]

        # Add add dynamic classification group
        user_data["classification"] = get_dynamic_classification(user_data)

        # Make sure the user exists in howler and is in sync
        if (not current_user and oauth_provider_config.auto_create) or (
            current_user and oauth_provider_config.auto_sync
        ):
            old_user = {**current_user}
            old_user.pop("id", None)
            old_user.pop("avatar", None)

            # Update the current user
            current_user.update(user_data)

            user_id = current_user.pop("id", None)
            avatar = current_user.pop("avatar", None)

            # Save updated user if there are changes to sync or it doesn't exist
            log_id: str | None = user_id if not isinstance(user_id, list) else user_id[0]
            if old_user != current_user:
                if log_id:
                    logger.info("Updating %s with new data", log_id)
                    current_user["id"] = log_id
                else:
                    logger.info("Creating new user %s", username)

                if avatar:
                    current_user["avatar"] = avatar

                add_access_control(current_user)
                storage.user.save(username, current_user)
            # Ensure access_control is always present, even if user data hasn't changed
            elif "access_control" not in current_user:
                logger.info("Adding access control for user %s", log_id or username)
                add_access_control(current_user)
                storage.user.save(username, current_user)
            else:
                logger.debug("User is up to date!")

            if not skip_setup:
                if avatar:
                    logger.info("Updating avatar for %s", username)

                    avatar = fetch_avatar(
                        avatar,
                        provider,
                        oauth_provider,
                        access_token=access_token,
                    )

                    if avatar:
                        storage.user_avatar.save(username, avatar)

                view_query = f"owner:{current_user['uname']} AND title:view.assigned_to_me AND type:readonly"
                if len(storage.view.search(view_query)["items"]) == 0:
                    new_assigned_view = View(
                        {
                            "title": "view.assigned_to_me",
                            "query": f"howler.assignment:{current_user['uname']}",
                            "type": "readonly",
                            "owner": current_user["uname"],
                        }
                    )

                    current_user["favourite_views"] = [
                        *current_user.get("favourite_views", []),
                        new_assigned_view.view_id,
                    ]

                    storage.view.save(new_assigned_view.view_id, new_assigned_view)
                    storage.user.save(username, current_user)
                    storage.user.commit()

        if not current_user:
            raise AccessDeniedException("User auto-creation is disabled")
    else:
        raise AccessDeniedException("This user is not allowed access to the system")

    return User(current_user)


def build_access_control(classification: str | None) -> tuple[dict[str, Any], str]:
    """Build access-control fields and the derived Lucene filter for a classification.

    Args:
        classification (str | None): User classification marking; defaults to
            ``CLASSIFICATION.UNRESTRICTED`` when missing or empty.

    Returns:
        tuple[dict[str, Any], str]: The derived ``__access_*`` fields and Lucene filter string.
    """
    parts = cast(
        dict[str, Any],
        CLASSIFICATION.get_access_control_parts(
            classification or CLASSIFICATION.UNRESTRICTED,
            user_classification=True,
        ),
    )

    grp2: list[str] = cast(list[str], parts["__access_grp2__"])
    gl2_query = " OR ".join(["__access_grp2__:__EMPTY__", *[f'__access_grp2__:"{x}"' for x in sorted(grp2)]])
    gl2_query = f"({gl2_query}) AND "

    grp1: list[str] = cast(list[str], parts["__access_grp1__"])
    gl1_query = " OR ".join(["__access_grp1__:__EMPTY__", *[f'__access_grp1__:"{x}"' for x in sorted(grp1)]])
    gl1_query = f"({gl1_query}) AND "

    access_req: list[str] = cast(list[str], parts["__access_req__"])
    req = sorted(set(CLASSIFICATION.get_access_control_req()).difference(access_req))
    req_query = " OR ".join([f'__access_req__:"{r}"' for r in req])
    if req_query:
        req_query = f"-({req_query}) AND "

    lvl_query = f"__access_lvl__:[0 TO {parts['__access_lvl__']}]"

    return parts, cast(str, safe_str(f"{gl2_query}{gl1_query}{req_query}{lvl_query}"))


def add_access_control(user: dict[str, Any]):
    """Add access control to the specified user.

    Args:
        user (dict[str, Any]): The user to add access control information to.
    """
    parts, query = build_access_control(user.get("classification"))
    user.update(parts)
    user["access_control"] = query


def _derived_access_control(user: User | dict[str, Any]) -> str | None:
    """Return the classification-derived filter for a non-admin when classification is enforced."""
    user_types = cast(list[str] | None, user.get("type") if isinstance(user, dict) else user.type)
    if "admin" in (user_types or ()) or not cast(bool, CLASSIFICATION.enforce):
        return None

    classification = user.get("classification") if isinstance(user, dict) else user.classification
    return build_access_control(str(classification) if classification is not None else None)[1]


def resolve_user_access_control(user: User | dict[str, Any] | None) -> str | None:
    """Return the effective search access-control filter for a user.

    Non-admins are always limited to their classification (defaulting to
    ``CLASSIFICATION.UNRESTRICTED``) while classification enforcement is enabled;
    a custom stored ``access_control`` predicate only narrows that filter. Admins
    are limited by their stored predicate alone.

    Args:
        user (User | dict[str, Any] | None): Requesting user object or dict.

    Returns:
        str | None: The Lucene access-control filter string, or ``None`` if no filter applies.
    """
    if user is None:
        return None

    stored = cast(str | None, user.get("access_control") if isinstance(user, dict) else user.access_control)
    derived = _derived_access_control(user)
    if not stored or not derived or stored == derived:
        return stored or derived
    return f"({derived}) AND ({stored})"


def resolve_custom_access_control(user: User | dict[str, Any] | None) -> str | None:
    """Return the effective filter that ``matches_access_control`` must query, if any.

    Args:
        user: Requesting user object or dict.

    Returns:
        The effective custom Lucene filter, or ``None`` when classification checks alone are sufficient.
    """
    if user is None:
        return None

    access_control = resolve_user_access_control(user)
    if not access_control or access_control == _derived_access_control(user):
        return None

    return access_control


def matches_access_control(
    user: User | dict[str, Any] | None,
    collection_factory: "Callable[[], ESCollection[Any]]",
    doc_id: str | None,
    *,
    version: str | None = None,
    use_dispatch_cache: bool = False,
    require_version: bool = False,
) -> bool:
    """Return whether a document satisfies the user's non-default access-control filter.

    When the effective filter from ``resolve_user_access_control`` is ``None`` or
    identical to the standard derived filter for ``user.classification`` (for a
    non-admin while classification enforcement is enabled), this returns ``True``
    so callers can rely on ``is_classification_accessible`` without an extra
    datastore query. Otherwise, it evaluates the effective Lucene filter against
    Elasticsearch and fails closed when ``doc_id`` is missing. A stored filter is
    always evaluated for admins, or while enforcement is disabled, because
    ``is_classification_accessible`` does not restrict those users.

    Pass ``version`` when the caller holds a specific revision (for example a captured
    record or an emitted event). The filter is then evaluated only against that
    revision, and access is denied while the searchable revision differs, so a stale
    or newer revision can never authorize the content the caller holds.

    Args:
        user: Requesting user object or dict.
        collection_factory: Lazy factory returning the datastore collection for the document.
        doc_id: Document ID to evaluate against the effective filter.
        version: Version token of the revision being authorized, if any.
        use_dispatch_cache: Cache results inside the active event dispatch scope.
        require_version: Deny access under a custom filter when ``version`` is missing.

    Returns:
        bool: ``True`` if no custom filter applies or the document matches it.
    """
    access_control = resolve_user_access_control(user)
    if not access_control or (user is not None and access_control == _derived_access_control(user)):
        return True

    if not doc_id or (require_version and not version):
        return False

    collection = collection_factory()
    cache_key = ("access_control", collection.name, doc_id, access_control, version)
    if use_dispatch_cache:
        cache_hit, cached = get_dispatch_cache_value(cache_key)
        if cache_hit:
            return bool(cached)

    allowed = bool(
        cast("Callable[..., bool]", collection.exists)(doc_id, access_control=access_control, version=version)
    )
    if use_dispatch_cache:
        set_dispatch_cache_value(cache_key, allowed)
    return allowed


def apply_default_access_control(user: dict[str, Any]) -> None:
    """Derive access_control for a non-admin user that has no explicit filter.

    Args:
        user (dict[str, Any]): The user primitives to update in place.
    """
    if _is_admin(user) or user.get("access_control"):
        return
    add_access_control(user)


def _is_admin(user: dict[str, Any]) -> bool:
    """Return whether a user dict has the admin type."""
    return "admin" in user.get("type", [])


def _sync_user_access_control(data: dict[str, Any], current: dict[str, Any]) -> None:
    """Derive a missing filter, or refresh the previous derived one, without replacing a custom filter."""
    if _is_admin(data):
        return

    access_control = data.get("access_control")
    if access_control:
        if access_control != current.get("access_control") or data.get("classification") == current.get(
            "classification"
        ):
            return
        try:
            _, previous_derived = build_access_control(current.get("classification"))
        except InvalidClassification:
            return
        if access_control != previous_derived:
            return

    add_access_control(data)


def save_user_account(
    username: str,
    data: dict[str, Any],
    user: dict[str, Any],
    refresh: Literal["true", "false", "wait_for"] | None = None,
) -> str:
    """Create or update a user in the database

    Args:
        username (str): The username to create or update the user under
        data (dict[str, Any]): The user's data
        user (dict[str, Any]): The account that is creating this new user
        refresh (Literal["true", "false", "wait_for"] | None): Refresh strategy used when saving the user.

    Raises:
        AccessDeniedException: Parts of the user data is overwriting fields that cannot be changed.
        InvalidDataException: The username in question doesn't match any existing users

    Returns:
        str: The version token of the saved user
    """
    # Clear non user account data
    avatar = data.pop("avatar", None)
    data.pop("security_token_enabled", None)
    data.pop("has_password", None)

    data = User(data).as_primitives()

    if username != data["uname"]:
        raise AccessDeniedException("You are not allowed to change the username.")

    if username != user["uname"] and "admin" not in user["type"]:
        raise AccessDeniedException("You are not allowed to change another user than yourself.")

    storage = datastore()
    current = storage.user.get(username, as_obj=False)
    if current:
        if "admin" not in user["type"]:
            for key in current.keys():
                if data[key] != current[key] and key not in ACCOUNT_USER_MODIFIABLE:
                    raise AccessDeniedException(f"Only Administrators can change the value of the field [{key}].")
            if data.get("access_control") != current.get("access_control"):
                raise AccessDeniedException("Only Administrators can change the value of the field [access_control].")
    else:
        raise InvalidDataException(f"You cannot save a user that does not exists [{username}].")

    if avatar == "DELETE":
        storage.user_avatar.delete(username)
    elif avatar is not None:
        storage.user_avatar.save(username, avatar)

    _sync_user_access_control(data, current)
    return storage.user.save(username, data, refresh=refresh)


def get_dynamic_classification(user_info: dict[str, Any]) -> str | None:
    """Get the classification of the user

    Args:
        current_c12n (str): The current classification of the user
        user_info (dict): The user definition

    Returns:
        str: The normalized classification with dynamic groups applied
    """
    new_c12n = CLASSIFICATION.normalize_classification(
        user_info.get("classification", CLASSIFICATION.UNRESTRICTED),
        skip_auto_select=True,
        get_dynamic_groups=False,
        ignore_unused=True,
    )

    if CLASSIFICATION.dynamic_groups:
        email = user_info.get("email", None)
        groups = user_info.get("groups", [])

        if CLASSIFICATION.dynamic_groups_type in ["email", "all"] and email:
            dyn_group = email.upper().split("@")[1]
            new_c12n = CLASSIFICATION.build_user_classification(
                new_c12n, f"{CLASSIFICATION.UNRESTRICTED}//REL {dyn_group}"
            )

        if CLASSIFICATION.dynamic_groups_type in ["group", "all"] and groups:
            new_c12n = CLASSIFICATION.build_user_classification(
                new_c12n, f"{CLASSIFICATION.UNRESTRICTED}//REL {', '.join(groups)}"
            )

    return new_c12n
