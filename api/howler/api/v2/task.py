"""Task-related v2 API endpoints."""

from typing import Literal, cast

from flask import request

from howler.api import bad_request, forbidden, make_subapi_blueprint, ok
from howler.api.v1.utils.params import int_parser, parse_parameters
from howler.common.exceptions import ForbiddenException
from howler.common.swagger import generate_swagger_docs
from howler.models.user import User
from howler.security.login import api_login
from howler.services import task_service

SUB_API = "task"
task_api = make_subapi_blueprint(SUB_API, api_version=2)
task_api._doc = "Search tasks assigned to the authenticated user"  # type: ignore[attr-defined]

TASK_FILTERS = {"all", "complete", "incomplete"}
TaskFilter = Literal["all", "complete", "incomplete"]


@generate_swagger_docs()
@task_api.route("/search", methods=["GET"])
@api_login(required_priv=["R"])
@parse_parameters(offset=int_parser("offset", 0, minimum=0), rows=int_parser("rows", 25, minimum=1, maximum=100))
def search_tasks(user: User, offset: int, rows: int, **kwargs):
    """Return an authenticated user's assigned tasks with pagination.

    Variables:
        offset (int): Zero-based task offset. Defaults to 0.
        rows (int): Number of tasks to return, from 1 to 100. Defaults to 25.
        filter (str): Task completion filter: ``all``, ``complete``, or ``incomplete``.
            Defaults to ``incomplete``.

    Arguments:
        None

    Returns:
        dict: A page of matching tasks with pagination metadata.

    Result Example:
        {
            "items": [
                {
                    "task": {"id": "task-1", "complete": false},
                    "case": {"case_id": "case-1", "title": "Example case"}
                }
            ],
            "offset": 0,
            "rows": 25,
            "has_more": false
        }
    """
    task_filter = request.args.get("filter", "incomplete")
    if task_filter not in TASK_FILTERS:
        return bad_request(err="'filter' must be one of: all, complete, incomplete.")

    try:
        result = task_service.search_tasks(user, offset=offset, rows=rows, task_filter=cast(TaskFilter, task_filter))
        return ok(result)
    except ForbiddenException as error:
        return forbidden(err=error.message)
