import uuid
from datetime import datetime

import pytest
from pydantic import TypeAdapter

from howler.common.exceptions import HowlerModelValidationError
from howler.models import UUID
from howler.models.action import Action
from howler.models.analytic import Analytic, Comment, Notebook
from howler.models.case import Case, CaseItem, CaseRule, CaseTask
from howler.models.dossier import Dossier
from howler.models.event import EventData
from howler.models.howler_data import Comment as HitComment
from howler.models.howler_data import HowlerData
from howler.models.overview import Overview
from howler.models.template import Template
from howler.models.view import View
from howler.utils.uid import get_random_id

UUID_FIELDS = [
    (Action, "action_id"),
    (Analytic, "analytic_id"),
    (Comment, "id"),
    (Notebook, "id"),
    (Case, "case_id"),
    (CaseItem, "id"),
    (CaseRule, "rule_id"),
    (CaseTask, "id"),
    (Dossier, "dossier_id"),
    (EventData, "id"),
    (HitComment, "id"),
    (HowlerData, "id"),
    (Overview, "overview_id"),
    (Template, "template_id"),
    (View, "view_id"),
]

ANALYTIC_ENTRIES = [
    (Comment, {"user": "analyst", "value": "Investigation note"}),
    (Notebook, {"user": "analyst", "name": "Investigation", "value": "https://nbgallery.example/notebook/1"}),
]


@pytest.mark.parametrize(("model", "field_name"), UUID_FIELDS)
def test_uuid_fields_declare_their_factory_for_static_constructors(model, field_name):
    field = model.model_fields[field_name]
    assert field.default_factory is get_random_id and not field.is_required()


@pytest.mark.parametrize(("model", "data"), ANALYTIC_ENTRIES)
def test_analytic_entry_constructors_handle_generated_explicit_and_null_ids(model, data):
    generated = model(**data)
    assert generated.id and generated.id == str(generated.id)
    explicit_id = uuid.UUID("10000000-0000-4000-8000-000000000001")
    assert model(id=explicit_id, **data).id == str(explicit_id)
    assert model(id=None, **data).id


def test_comment_defaults_validation_and_uuid_adapter():
    comment = Comment(user="analyst", value="Investigation note")
    assert isinstance(comment.timestamp, datetime) and isinstance(comment.modified, datetime)
    assert comment.reactions == {}
    with pytest.raises(HowlerModelValidationError, match="value"):
        Comment(user="analyst")
    generated_id = TypeAdapter(UUID).validate_python(None)
    assert generated_id and generated_id == str(generated_id)
