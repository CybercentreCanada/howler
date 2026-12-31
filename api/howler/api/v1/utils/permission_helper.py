from typing import Any

from flask import Blueprint, Response

from howler.api import bad_request, conflict, forbidden, ok
from howler.api.v1.utils.params import parse_parameters, parse_refresh
from howler.common.exceptions import ForbiddenException, InvalidDataException
from howler.common.swagger import generate_swagger_docs
from howler.datastore.exceptions import VersionConflictException
from howler.models.ownership import Ownership
from howler.models.user import User
from howler.security.login import api_login
from howler.services import permission_service


def add_access_control_endpoints(api: Blueprint, model_type: type[Ownership]):
    """Add access control routes for managing user permissions."""

    @generate_swagger_docs()
    @api.route("/<id>/permission", methods=["PUT"])
    @api_login(required_priv=["R", "W"])
    @parse_parameters(refresh=parse_refresh)
    def give_privilege(id: str, user: User, **kwargs: Any) -> Response:
        """Grant a permission on an action, dossier, or view.

        Variables:
        id => The identifier of the object whose permissions should be updated.

        Arguments:
        None

        Optional Arguments:
        refresh => ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.

        Data Block:
        [
            {
                "privilege": "members",   # The permission level: 'owner', 'admins', or 'members'
                "user_id": "username"      # The user receiving the permission
            }
        ]

        Result Example:
        {
            ...object   # The updated action, dossier, or view
        }
        """
        try:
            result = permission_service.give_privileges(id, user, model_type, refresh=kwargs.get("refresh"))
        except VersionConflictException:
            return conflict(err="Someone has updated this item. Please try again")
        except ForbiddenException as e:
            return forbidden(err=e.message)
        except (ValueError, InvalidDataException) as e:
            return bad_request(err=str(e))
        return ok(result)

    @generate_swagger_docs()
    @api.route("/<id>/permission", methods=["DELETE"])
    @api_login(required_priv=["R", "W"])
    @parse_parameters(refresh=parse_refresh)
    def remove_privilege(id: str, user: User, **kwargs: Any) -> Response:
        """Revoke a permission on an action, dossier, or view.

        Variables:
        id => The identifier of the object whose permissions should be updated.

        Arguments:
        None

        Optional Arguments:
        refresh => ('true' | 'false' | 'wait_for') Whether to refresh the datastore before returning.

        Data Block:
        [
            {
                "privilege": "members",   # The permission level: 'admins' or 'members'
                "user_id": "username"      # The user losing the permission
            }
        ]

        Result Example:
        {
            ...object   # The updated action, dossier, or view
        }
        """
        try:
            result = permission_service.remove_privileges(id, user, model_type, refresh=kwargs.get("refresh"))
        except VersionConflictException:
            return conflict(err="Someone has updated this item. Please try again")
        except ForbiddenException as e:
            return forbidden(err=e.message)
        except (ValueError, InvalidDataException) as e:
            return bad_request(err=str(e))
        return ok(result)
