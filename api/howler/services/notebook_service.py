from collections.abc import Callable
from typing import Any

import chevron
import requests
from flask import request

from howler.common.exceptions import AuthenticationException, HowlerRuntimeError, HowlerValueError
from howler.common.logging import get_logger
from howler.config import cache, config
from howler.models.analytic import Analytic
from howler.plugins import get_plugins
from howler.utils.notebook_utils import (
    get_notebook_id,
    get_template_source,
    safe_template_value,
    validate_template_vocabulary,
)

logger = get_logger(__file__)


@cache.memoize(15 * 60)
def get_token(access_token: str) -> str:
    """Get a notebook token based on the current howler token"""
    get_notebook_token: Callable[[str], str] | None = None

    for plugin in get_plugins():
        if "notebook" in plugin.modules.token_functions:
            if get_notebook_token := plugin.modules.token_functions.get("notebook"):
                break
        else:
            logger.info("Plugin %s does not modify the notebook access token.", plugin.name)

    if get_notebook_token:
        notebook_access_token = get_notebook_token(access_token)
    else:
        logger.info("No custom notebook token logic provided, continuing with howler credentials")
        notebook_access_token = access_token

    return notebook_access_token


def get_nbgallery_nb(link: str):
    """Get a notebook from a given nbgallery link"""
    nb_id = get_notebook_id(link)
    if not nb_id.isdigit():
        raise HowlerValueError("Invalid notebook source")
    auth_data: str | None = request.headers.get("Authorization", None, type=str)

    if not auth_data:
        raise AuthenticationException("No Authorization header present")

    access_token = get_token(auth_data.split(" ")[1])

    # use obo token to retrieve notebook value
    notebook_req = requests.get(
        f"{config.core.notebook.url}/notebooks/{nb_id}/download.json",
        headers={
            "accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        allow_redirects=False,
        timeout=5,
    )

    if 200 <= notebook_req.status_code < 300:
        notebook: dict[str, Any] = notebook_req.json()

        name = notebook["metadata"]["gallery"]["title"]

        return (notebook, name)
    else:
        return None, None


def get_user_envs():
    """Get a user's environments from nbgallery"""
    auth_data: str | None = request.headers.get("Authorization", None, type=str)

    if not auth_data:
        raise AuthenticationException("No Authorization header present")

    access_token = get_token(auth_data.split(" ")[1])

    # get environment info from jupyterhub
    # how to get environment without nbgallery?
    # https://nbgallery.dev.analysis.cyber.gc.ca/environments.json
    env = requests.get(
        f"{config.core.notebook.url}/environments.json",
        headers={
            "accept": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        timeout=5,
    )

    if env.ok:
        env = env.json()
    else:
        raise HowlerRuntimeError(f"NBGallery returned {env.status_code}")

    return env


def get_nb_information(nb_link: str, analytic: Analytic, hit: dict[str, Any]):
    """Get a information about a notebook from nbgallery"""
    # get notebook
    # only from nbgallery for now
    json_content, name = get_nbgallery_nb(nb_link)

    if not json_content or not name:
        raise HowlerRuntimeError("An error occurred when retrieving the notebook")

    try:
        # patch first node containing code with hit/analytic info
        cell_to_template = next(filter(lambda cell: cell["cell_type"] == "code", json_content["cells"]))
        source = get_template_source(cell_to_template["source"])

        validate_template_vocabulary(source)

        # Support fields from hit/analytic mappings without allowing Python attribute access.
        template_data = safe_template_value({"hit": hit, "analytic": analytic})
        cell_to_template["source"] = chevron.render(source, template_data, partials_path=None)
    except StopIteration as e:
        raise HowlerValueError("Notebook doesn't contain a cell with code.", e)
    except Exception as e:
        raise HowlerRuntimeError("Unexpected error while processing notebook.", e)

    return (json_content, name)
