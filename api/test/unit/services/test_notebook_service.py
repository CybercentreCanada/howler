import json
from datetime import datetime, timedelta
from typing import Any, SupportsIndex, cast
from unittest.mock import mock_open, patch

import pytest
from flask import Flask
from requests import Response

from howler.common.exceptions import AuthenticationException, HowlerRuntimeError, HowlerValueError
from howler.config import cache, config
from howler.odm.base import Model
from howler.odm.models.analytic import Analytic
from howler.odm.models.hit import Hit
from howler.odm.randomizer import random_model_obj

time = datetime.now() + timedelta(seconds=10)


@pytest.fixture(scope="module")
def request_context():
    app = Flask("test_app")
    cache.init_app(app)

    app.config.update(SECRET_KEY="test test")

    with app.test_request_context(
        headers={"Authorization": "Bearer access_token", "Content-Type": "application/json"},
    ):
        yield app


@pytest.fixture(scope="module")
def mocked_requests_get():
    with patch("requests.get") as getter:
        yield getter


def test_get_nbgallery_nb(request_context, mocked_requests_get):
    notebook = {"metadata": {"gallery": {"title": "notebook_title"}}}

    ret_val = Response()
    ret_val.status_code = 200
    ret_val._content = json.dumps(notebook).encode()
    mocked_requests_get.return_value = ret_val

    from howler.services import notebook_service

    nb, name = notebook_service.get_nbgallery_nb("/notebooks/12-notebook")

    assert nb == notebook
    assert name == "notebook_title"

    mocked_requests_get.assert_called_with(
        f"{config.core.notebook.url}/notebooks/12/download.json",
        headers={"accept": "application/json", "Authorization": "Bearer access_token"},
        allow_redirects=False,
        timeout=5,
    )


def test_get_nbgallery_nb_no_auth():
    app = Flask("test_app")
    cache.init_app(app)

    app.config.update(SECRET_KEY="test test")

    with app.test_request_context(
        headers={"Content-Type": "application/json"},
    ):
        from howler.services import notebook_service

        with pytest.raises(AuthenticationException):
            notebook_service.get_user_envs()


def test_get_user_envs(request_context, mocked_requests_get):
    ret_val = Response()
    ret_val.status_code = 200
    ret_val._content = json.dumps({"blah": "test"}).encode()
    mocked_requests_get.return_value = ret_val

    from howler.services import notebook_service

    result = notebook_service.get_user_envs()

    mocked_requests_get.assert_called_with(
        f"{config.core.notebook.url}/environments.json",
        headers={"accept": "application/json", "Authorization": "Bearer access_token"},
        timeout=5,
    )

    assert result["blah"] == "test"


def test_get_user_envs_no_auth():
    app = Flask("test_app")
    cache.init_app(app)

    app.config.update(SECRET_KEY="test test")

    with app.test_request_context(
        headers={"Content-Type": "application/json"},
    ):
        from howler.services import notebook_service

        with pytest.raises(AuthenticationException):
            notebook_service.get_user_envs()


def test_get_user_envs_error(request_context, mocked_requests_get):
    ret_val = Response()
    ret_val.status_code = 400
    mocked_requests_get.return_value = ret_val

    from howler.services import notebook_service

    with pytest.raises(HowlerRuntimeError):
        notebook_service.get_user_envs()


@pytest.mark.parametrize(
    "link",
    [
        "/notebooks/12",
        "/notebooks/12-",
        "/notebooks/12-_analysis",
        "/notebooks/12-notebook",
        "https://nbgallery.example.com/notebooks/12-",
        "https://nbgallery.example.com/notebooks/12-_analysis",
        "https://nbgallery.example.com/notebooks/12-notebook",
    ],
)
def test_get_nb_information(request_context, mocked_requests_get, link):
    notebook = {
        "metadata": {"gallery": {"title": "notebook_title"}},
        "cells": [
            {
                "cell_type": "code",
                "source": 'howlerHitId = "{{hit.howler.id}}"\nhowlerAnalyticId = "{{analytic.analytic_id}}"',
            }
        ],
    }

    ret_val = Response()
    ret_val.status_code = 200
    ret_val._content = json.dumps(notebook).encode()
    mocked_requests_get.return_value = ret_val

    from howler.services import notebook_service

    analytic = random_model_obj(cast(Model, Analytic))
    hit = random_model_obj(cast(Model, Hit))

    json_result, name = notebook_service.get_nb_information(
        link,
        analytic=analytic,
        hit=hit,
    )

    assert name == "notebook_title"

    assert hit.howler.id in json_result["cells"][0]["source"]
    assert analytic.analytic_id in json_result["cells"][0]["source"]


_NB_LINK = "https://nbgallery.example.com/notebooks/12-notebook"


def _mock_nb(mocked_requests_get, source: Any, status: int = 200, location: str | None = None):
    ret_val = Response()
    ret_val.status_code = status
    if location:
        ret_val.headers["Location"] = location
    ret_val._content = json.dumps(
        {"metadata": {"gallery": {"title": "notebook_title"}}, "cells": [{"cell_type": "code", "source": source}]}
    ).encode()
    mocked_requests_get.return_value = ret_val


@pytest.mark.parametrize(
    "link",
    [
        None,
        "",
        "https:///notebooks/12",
        "https://nbgallery.example.com/notebooks/12/../../13",
        "https://nbgallery.example.com/notebooks/12?next=/notebooks/99",
        "https://nbgallery.example.com/notebooks/12#fragment",
        "https://nbgallery.example.com/notebooks/%31%32-notebook",
        "https://nbgallery.example.com/notebooks/12%2f..%2f13",
        "https://nbgallery.example.com/notebooks/not-a-number",
        "//nbgallery.example.com/notebooks/12",
        "https://nbgallery.example.com@attacker.example/notebooks/12",
        "https://user:password@nbgallery.example.com/notebooks/12",
        "https://attacker.example/notebooks/12?source=nbgallery",
        "ftp://nbgallery.example.com/notebooks/12",
        "https://nbgallery.example.com:not-a-port/notebooks/12",
    ],
)
def test_get_nb_information_rejects_noncanonical_links(request_context, mocked_requests_get, link):
    from howler.services import notebook_service

    mocked_requests_get.reset_mock()
    with pytest.raises(HowlerValueError):
        notebook_service.get_nb_information(link, analytic=random_model_obj(cast(Model, Analytic)), hit={})
    mocked_requests_get.assert_not_called()


def test_get_nb_information_does_not_follow_external_redirect(request_context, mocked_requests_get):
    from howler.services import notebook_service

    _mock_nb(mocked_requests_get, "print('safe')", status=302, location="https://attacker.example/steal")
    mocked_requests_get.reset_mock()
    with pytest.raises(HowlerRuntimeError):
        notebook_service.get_nb_information(_NB_LINK, analytic=random_model_obj(cast(Model, Analytic)), hit={})
    mocked_requests_get.assert_called_once_with(
        f"{config.core.notebook.url}/notebooks/12/download.json",
        headers={"accept": "application/json", "Authorization": "Bearer access_token"},
        allow_redirects=False,
        timeout=5,
    )


def test_get_nb_information_does_not_load_filesystem_partials(request_context, mocked_requests_get):
    from howler.services import notebook_service

    _mock_nb(mocked_requests_get, "{{>../../sensitive/example}}")
    filesystem_open = mock_open(read_data="sensitive filesystem contents")
    with patch("chevron.renderer.io.open", filesystem_open):
        json_result, _ = notebook_service.get_nb_information(
            _NB_LINK, analytic=random_model_obj(cast(Model, Analytic)), hit={}
        )
    assert "sensitive filesystem contents" not in json_result["cells"][0]["source"]
    filesystem_open.assert_not_called()


def test_get_nb_information_does_not_invoke_string_attributes(request_context, mocked_requests_get, monkeypatch):
    from howler.services import notebook_service

    monkeypatch.setenv("HOWLER_SYNTHETIC_PROBE", "synthetic-test-value")
    _mock_nb(mocked_requests_get, "{{#hit.value.format}}ignored{{/hit.value.format}}")
    json_result, _ = notebook_service.get_nb_information(
        _NB_LINK,
        analytic=random_model_obj(cast(Model, Analytic)),
        hit={"value": "{1.__globals__[sys].modules[os].environ[HOWLER_SYNTHETIC_PROBE]}"},
    )
    assert "synthetic-test-value" not in json_result["cells"][0]["source"]


@pytest.mark.parametrize(
    "source",
    [
        "{{hit.value.__class__}}",
        "{{{hit.value.__class__}}}",
        "{{{hit.value}}.__class__.__init__.__globals__.config}}}",
        "{{{hit.value}} {{hit.value.__class__}}",
        "{{{a}} {{=<% %>=}}<%hit.value.format%>}}}",
        "{{=<% %>=}}<%hit.value.format%>",
        "{{#hit}}{{{!x.__class__.__init__.__globals__.config}}}{{/hit}}",
        "{{{!hit.value.__class__}}}",
        "{{ !hit.value.__class__}}",
        "{{  !x.__class__.__init__.__globals__.config}}",
    ],
)
def test_get_nb_information_rejects_unsafe_template_vocabulary(request_context, mocked_requests_get, source):
    from howler.services import notebook_service

    _mock_nb(mocked_requests_get, source)
    with pytest.raises(HowlerRuntimeError):
        notebook_service.get_nb_information(
            _NB_LINK,
            analytic=random_model_obj(cast(Model, Analytic)),
            hit={"value": "untrusted", "value}}": "untrusted"},
        )


@pytest.mark.parametrize(
    ("source", "hit", "expected"),
    [
        ("{{{hit.value}}}{{! ignored __class__}}", {"value": "<ordinary-value>"}, "<ordinary-value>"),
        ("{{!hit.value.__class__}}{{hit.value}}", {"value": "ok"}, "ok"),
        (
            ["{{#hit.items}}\n", "value={{value}}\n", "{{/hit.items}}"],
            {"items": [{"value": "first"}, {"value": "second"}]},
            "value=first\nvalue=second\n",
        ),
    ],
)
def test_get_nb_information_renders_safe_templates(request_context, mocked_requests_get, source, hit, expected):
    from howler.services import notebook_service

    _mock_nb(mocked_requests_get, source)
    json_result, _ = notebook_service.get_nb_information(
        _NB_LINK, analytic=random_model_obj(cast(Model, Analytic)), hit=hit
    )
    assert json_result["cells"][0]["source"] == expected


def test_get_nb_information_validates_unclosed_tags_in_linear_work():
    from howler.utils.notebook_utils import validate_template_vocabulary

    class CountingTemplate(str):
        characters_examined: int = 0

        def find(self, substring: str, start: SupportsIndex | None = None, end: SupportsIndex | None = None) -> int:
            s, e = 0 if start is None else int(start), len(self) if end is None else int(end)
            result = super().find(substring, start, end)
            self.characters_examined += (e - s) if result == -1 else (result - s + len(substring))
            return result

    malformed = CountingTemplate("{{" * 1024)
    validate_template_vocabulary(malformed)
    assert 0 < malformed.characters_examined <= len(malformed) * 2


def test_get_nb_information_error(request_context, mocked_requests_get):
    ret_val = Response()
    ret_val.status_code = 400
    mocked_requests_get.return_value = ret_val

    from howler.services import notebook_service

    analytic = random_model_obj(cast(Model, Analytic))
    hit = random_model_obj(cast(Model, Hit))

    with pytest.raises(HowlerValueError):
        notebook_service.get_nb_information(
            "https://dev.example.com/notebooks/12-notebook",
            analytic=analytic,
            hit=hit,
        )

    with pytest.raises(HowlerRuntimeError):
        notebook_service.get_nb_information(
            "https://nbgallery.example.com/notebooks/12-notebook",
            analytic=analytic,
            hit=hit,
        )

    notebook: dict[str, Any] = {"metadata": {"gallery": {"title": "notebook_title"}}}

    ret_val = Response()
    ret_val.status_code = 200
    ret_val._content = json.dumps(notebook).encode()
    mocked_requests_get.return_value = ret_val

    with pytest.raises(HowlerRuntimeError):
        notebook_service.get_nb_information(
            "https://nbgallery.example.com/notebooks/12-notebook",
            analytic=analytic,
            hit=hit,
        )

    notebook = {"metadata": {"gallery": {"title": "notebook_title"}}, "cells": []}

    ret_val = Response()
    ret_val.status_code = 200
    ret_val._content = json.dumps(notebook).encode()
    mocked_requests_get.return_value = ret_val

    with pytest.raises(HowlerValueError):
        notebook_service.get_nb_information(
            "https://nbgallery.example.com/notebooks/12-notebook",
            analytic=analytic,
            hit=hit,
        )
