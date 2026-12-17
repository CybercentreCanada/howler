from datetime import datetime, timezone

import pytest

from howler.common.exceptions import HowlerValueError
from howler.odm.models.case import Case, CaseEnrichment, CaseItem, CaseItemTypes, CaseLog, CaseRule, CaseTask
from howler.odm.randomizer import random_model_obj


class TestCaseLog:
    """Tests for the CaseLog ODM model."""

    def test_create_case_log_with_explanation(self):
        """CaseLog is valid when explanation is provided alongside user."""
        log = CaseLog({"timestamp": "NOW", "explanation": "Case created", "user": "admin"})

        assert log.user == "admin"
        assert log.explanation == "Case created"
        assert log.key is None
        assert log.previous_value is None
        assert log.new_value is None

    def test_create_case_log_without_explanation_requires_timestamp_new_value_user(self):
        """CaseLog without explanation requires timestamp, new_value, and user."""
        log = CaseLog(
            {"timestamp": "NOW", "key": "escalation", "previous_value": "low", "new_value": "crisis", "user": "bob"}
        )

        assert log.user == "bob"
        assert log.new_value == "crisis"
        assert log.previous_value == "low"
        assert log.key == "escalation"

    def test_create_case_log_missing_new_value_without_explanation_raises(self):
        """CaseLog raises HowlerValueError when explanation is absent and new_value is missing."""
        with pytest.raises(HowlerValueError):
            CaseLog({"timestamp": "NOW", "user": "analyst"})  # no explanation and no new_value

    def test_create_case_log_missing_user_without_explanation_raises(self):
        """CaseLog raises HowlerValueError when explanation is absent and user is missing."""
        with pytest.raises(HowlerValueError):
            CaseLog({"timestamp": "NOW", "new_value": "crisis"})  # no explanation and no user

    def test_case_log_as_primitives(self):
        """as_primitives returns a plain dict containing all stored fields."""
        log = CaseLog(
            {
                "timestamp": "NOW",
                "key": "escalation",
                "previous_value": "low",
                "new_value": "crisis",
                "user": "alice",
            }
        )
        primitives = log.as_primitives()

        assert isinstance(primitives, dict)
        assert primitives["user"] == "alice"
        assert primitives["new_value"] == "crisis"
        assert primitives["previous_value"] == "low"
        assert primitives["key"] == "escalation"


class TestCaseItem:
    """Tests for the CaseItem ODM model."""

    def test_create_case_item_minimal(self):
        """CaseItem can be created with required fields only."""
        item = CaseItem({"type": "hit", "value": "abc123"})

        assert item.type == "hit"
        assert item.value == "abc123"
        assert item.id is not None
        assert item.parent is None

    def test_create_case_item_with_id(self):
        """CaseItem can be created with an optional id."""
        item = CaseItem({"type": "event", "value": "obs-001"})

        assert item.value == "obs-001"

    @pytest.mark.parametrize("item_type", sorted(CaseItemTypes.list()))
    def test_valid_item_types(self, item_type):
        """All declared CASE_ITEM_TYPES are accepted by the enum field."""
        if item_type == "folder":
            item = CaseItem({"type": item_type, "name": "val"})
        else:
            item = CaseItem({"type": item_type, "value": "val"})
        assert item.type == item_type

    def test_invalid_item_type_raises(self):
        """An invalid type value raises an error."""
        with pytest.raises(HowlerValueError):
            CaseItem({"type": "invalid_type", "value": "val"})

    def test_case_item_missing_required_field(self):
        """CaseItem raises HowlerValueError when a required field is missing."""
        with pytest.raises(HowlerValueError):
            CaseItem({"type": "hit"})  # missing 'value'

        with pytest.raises(HowlerValueError):
            CaseItem({"value": "v"})  # missing 'type'

    def test_case_item_as_primitives(self):
        """as_primitives returns a plain dict representation."""
        item = CaseItem({"type": "hit", "value": "abc123"})
        primitives = item.as_primitives()

        assert isinstance(primitives, dict)
        assert primitives["type"] == "hit"
        assert primitives["value"] == "abc123"

    def test_case_item_visible_defaults_to_true(self):
        """CaseItem.visible is True by default."""
        item = CaseItem({"type": "hit", "value": "abc123"})

        assert item.visible is True

    def test_case_item_visible_can_be_set_to_false(self):
        """CaseItem.visible can be explicitly set to False."""
        item = CaseItem({"type": "hit", "value": "abc123", "visible": False})

        assert item.visible is False

    def test_case_item_visible_included_in_primitives(self):
        """visible field is present in as_primitives output."""
        item_true = CaseItem({"type": "hit", "value": "v"})
        item_false = CaseItem({"type": "hit", "value": "v", "visible": False})

        assert item_true.as_primitives()["visible"] is True
        assert item_false.as_primitives()["visible"] is False


class TestCaseRule:
    """Tests for the CaseRule ODM model."""

    def test_create_case_rule(self):
        """CaseRule can be created with all required fields."""
        rule = CaseRule(
            {
                "destination": "/alerts/critical",
                "query": "howler.score:>80",
                "author": "analyst1",
            }
        )

        assert rule.destination == "/alerts/critical"
        assert rule.query == "howler.score:>80"
        assert rule.author == "analyst1"
        assert rule.enabled is True
        assert rule.timeframe is None
        assert rule.rule_id is not None

    def test_case_rule_uuid_auto_generated(self):
        """CaseRule.id is a valid auto-generated ID when not provided."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "user1",
            }
        )

        assert rule.rule_id is not None

    def test_case_rule_enabled_defaults_to_true(self):
        """CaseRule.enabled defaults to True."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "user1",
            }
        )

        assert rule.enabled is True

    def test_case_rule_enabled_can_be_false(self):
        """CaseRule.enabled can be set to False."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "user1",
                "enabled": False,
            }
        )

        assert rule.enabled is False

    def test_case_rule_timeframe_is_optional(self):
        """CaseRule.timeframe defaults to None (no expiry)."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "user1",
            }
        )

        assert rule.timeframe is None

    def test_case_rule_timeframe_accepts_positive_integer(self):
        """CaseRule.timeframe accepts a positive integer number of days."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "user1",
                "timeframe": 14,
            }
        )

        assert rule.timeframe == 14

    @pytest.mark.parametrize("timeframe", [0, -1, "7", 1.5, True, False])
    def test_case_rule_timeframe_rejects_invalid_values(self, timeframe):
        """CaseRule.timeframe must be a positive integer or None."""
        with pytest.raises(HowlerValueError, match="positive integer or None"):
            CaseRule(
                {
                    "destination": "/dest",
                    "query": "*:*",
                    "author": "user1",
                    "timeframe": timeframe,
                }
            )

    def test_case_rule_as_primitives(self):
        """as_primitives returns expected dict with all fields."""
        rule = CaseRule(
            {
                "destination": "/dest",
                "query": "*:*",
                "author": "admin",
                "enabled": False,
                "timeframe": 30,
            }
        )
        primitives = rule.as_primitives()

        assert primitives["destination"] == "/dest"
        assert primitives["query"] == "*:*"
        assert primitives["author"] == "admin"
        assert primitives["enabled"] is False
        assert "timeframe" in primitives
        assert primitives["rule_id"] is not None

    def test_case_rule_missing_required_field(self):
        """CaseRule raises HowlerValueError when a required field is missing."""
        with pytest.raises(HowlerValueError):
            CaseRule({"destination": "/dest"})  # missing 'query' and 'author'

        with pytest.raises(HowlerValueError):
            CaseRule({"query": "*:*"})  # missing 'destination' and 'author'

        with pytest.raises(HowlerValueError):
            CaseRule({"destination": "/dest", "query": "*:*"})  # missing 'author'

    def test_random_case_rule_model(self):
        """random_model_obj can generate a valid CaseRule."""
        rule = random_model_obj(CaseRule)
        assert rule.destination is not None
        assert rule.query is not None
        assert rule.author is not None
        assert rule.rule_id is not None

    @pytest.mark.parametrize(
        ("triggers", "expected"),
        [
            (None, ["create"]),
            (
                ["promote", "demote", "promote", "add_label", "remove_label", "create"],
                ["promote", "demote", "add_label", "remove_label", "create"],
            ),
        ],
    )
    def test_case_rule_triggers_default_and_deduplicate(self, triggers: list[str] | None, expected: list[str]):
        """CaseRule.triggers defaults to ['create'] and deduplicates valid values preserving order."""
        data: dict[str, object] = {"destination": "/dest", "query": "*:*", "author": "user1"}
        rule = CaseRule(data if triggers is None else {**data, "triggers": triggers})

        assert rule.triggers == rule.as_primitives()["triggers"] == expected

    @pytest.mark.parametrize("triggers", [[], None, "create", ["invalid"], ["create", "bogus"], [123]])
    def test_case_rule_triggers_rejects_invalid_values(self, triggers: object):
        """CaseRule.triggers rejects empty, non-list, or unknown trigger values."""
        with pytest.raises(HowlerValueError):
            CaseRule({"destination": "/dest", "query": "*:*", "author": "user1", "triggers": triggers})


class TestCaseTask:
    """Tests for the CaseTask ODM model."""

    def test_create_case_task(self):
        """CaseTask can be created with required fields."""
        task = CaseTask(
            {
                "id": "00000000-0000-0000-0000-000000000001",
                "assignment": "analyst-team",
                "summary": "Review indicators",
                "item": "item-001",
            }
        )

        assert task.assignment == "analyst-team"
        assert task.summary == "Review indicators"
        assert task.item == "item-001"
        assert task.complete is False  # default

    def test_case_task_complete_flag(self):
        """CaseTask complete flag can be set to True."""
        task = CaseTask(
            {
                "id": "00000000-0000-0000-0000-000000000002",
                "complete": True,
                "assignment": "soc",
                "summary": "Done",
                "item": "item-002",
            }
        )

        assert task.complete is True

    def test_case_task_missing_required_field(self):
        """CaseTask raises HowlerValueError when a required field is missing."""
        with pytest.raises(HowlerValueError):
            CaseTask(
                {
                    "id": "00000000-0000-0000-0000-000000000003",
                    "assignment": "soc",
                    # missing 'summary'
                }
            )

    def test_case_task_as_primitives(self):
        """as_primitives returns a dict with all expected CaseTask fields."""
        task = CaseTask(
            {
                "id": "00000000-0000-0000-0000-000000000005",
                "assignment": "soc",
                "summary": "Analyse logs",
                "item": "item-005",
                "complete": True,
            }
        )
        primitives = task.as_primitives()

        assert isinstance(primitives, dict)
        assert primitives["assignment"] == "soc"
        assert primitives["summary"] == "Analyse logs"
        assert primitives["item"] == "item-005"
        assert primitives["complete"] is True


class TestCaseEnrichment:
    """Tests for the CaseEnrichment ODM model."""

    def test_create_enrichment_empty_annotations(self):
        """CaseEnrichment defaults to empty annotations list."""
        enrichment = CaseEnrichment({"item": "item-001"})

        assert enrichment.item == "item-001"
        assert enrichment.annotations == []

    def test_create_enrichment_with_annotations(self):
        """CaseEnrichment can store annotation IDs."""
        enrichment = CaseEnrichment(
            {
                "item": "item-002",
                "annotations": ["ann-1", "ann-2", "ann-3"],
            }
        )

        assert enrichment.item == "item-002"
        assert len(enrichment.annotations) == 3
        assert "ann-2" in enrichment.annotations


class TestCase:
    """Tests for the Case ODM model."""

    def test_default_escalation(self):
        case = Case({"title": "Incident", "summary": "Summary"})

        assert case.escalation == "normal"
        assert case.as_primitives()["escalation"] == "normal"

    @pytest.mark.parametrize("escalation", ["normal", "focus", "crisis"])
    def test_valid_escalation(self, escalation):
        case = Case({"title": "Incident", "summary": "Summary", "escalation": escalation})

        assert case.escalation == escalation
        assert case.as_primitives()["escalation"] == escalation

    def test_invalid_escalation(self):
        with pytest.raises(HowlerValueError, match="escalation"):
            Case({"title": "Incident", "summary": "Summary", "escalation": "urgent"})

    def test_case_missing_required_field(self):
        """Case raises HowlerValueError when a required field is missing."""
        with pytest.raises(HowlerValueError):
            Case(
                {
                    # missing 'title'
                    "summary": "S",
                    "overview": "O",
                    "escalation": "crisis",
                }
            )

        with pytest.raises(HowlerValueError):
            Case(
                {
                    "title": "T",
                    # missing 'summary'
                    "overview": "O",
                    "escalation": "crisis",
                }
            )

    def test_create_case_minimal(self):
        """Case can be created with only required fields."""
        case = Case(
            {
                "case_id": "case-001",
                "title": "Incident Alpha",
                "summary": "Summary text",
                "overview": "## Overview markdown",
                "escalation": "focus",
            }
        )

        assert case.case_id == "case-001"
        assert case.title == "Incident Alpha"
        assert case.summary == "Summary text"
        assert case.overview == "## Overview markdown"
        assert case.escalation == "focus"
        assert isinstance(case.created, datetime)  # default NOW produces a real datetime
        assert (
            abs((case.created - datetime.now(timezone.utc)).total_seconds()) < 60
        )  # created is recent (within 1 minute)
        assert case.updated is None
        assert case.start is None
        assert case.end is None
        assert case.targets == []
        assert case.threats == []
        assert case.indicators == []
        assert case.participants == []
        assert case.items == []
        assert case.enrichments == []
        assert case.rules == []
        assert case.tasks == []

    def test_create_case_with_lists(self):
        """Case list fields accept data correctly."""
        case = Case(
            {
                "case_id": "case-002",
                "title": "Incident Beta",
                "summary": "Summary",
                "overview": "Overview",
                "escalation": "normal",
                "targets": ["server-1", "server-2"],
                "threats": ["apt-29"],
                "indicators": ["ioc-hash-abc"],
                "participants": ["analyst-1", "analyst-2"],
            }
        )

        assert len(case.targets) == 2
        assert "server-1" in case.targets
        assert case.threats == ["apt-29"]
        assert case.indicators == ["ioc-hash-abc"]
        assert len(case.participants) == 2

    def test_create_case_with_items(self):
        """Case can contain nested CaseItem objects."""
        case = Case(
            {
                "case_id": "case-003",
                "title": "With Items",
                "summary": "S",
                "overview": "O",
                "escalation": "focus",
                "items": [
                    {"type": "event", "value": "1.2.3.4"},
                    {"type": "hit", "value": "hit-abc"},
                ],
            }
        )

        assert len(case.items) == 2
        assert case.items[0].type == "event"
        assert case.items[1].value == "hit-abc"

    def test_create_case_with_rules(self):
        """Case can contain nested CaseRule objects."""
        case = Case(
            {
                "case_id": "case-004",
                "title": "With Rules",
                "summary": "S",
                "overview": "O",
                "escalation": "crisis",
                "rules": [
                    {"destination": "/critical", "query": "howler.score:>90", "author": "analyst"},
                ],
            }
        )

        assert len(case.rules) == 1
        assert case.rules[0].query == "howler.score:>90"
        assert case.rules[0].author == "analyst"

    def test_create_case_with_tasks(self):
        """Case can contain nested CaseTask objects."""
        case = Case(
            {
                "case_id": "case-005",
                "title": "With Tasks",
                "summary": "S",
                "overview": "O",
                "escalation": "normal",
                "tasks": [
                    {
                        "id": "00000000-0000-0000-0000-000000000010",
                        "assignment": "soc",
                        "summary": "Investigate",
                        "path": "/alerts",
                        "complete": False,
                    },
                ],
            }
        )

        assert len(case.tasks) == 1
        assert case.tasks[0].complete is False
        assert case.tasks[0].assignment == "soc"

    def test_create_case_with_enrichments(self):
        """Case can contain nested CaseEnrichment objects."""
        case = Case(
            {
                "case_id": "case-006",
                "title": "With Enrichments",
                "summary": "S",
                "overview": "O",
                "escalation": "crisis",
                "enrichments": [
                    {"item": "item-003", "annotations": ["ann-1"]},
                ],
            }
        )

        assert len(case.enrichments) == 1
        assert case.enrichments[0].item == "item-003"
        assert case.enrichments[0].annotations == ["ann-1"]

    def test_case_as_primitives_roundtrip(self):
        """as_primitives produces a dict that can recreate the Case."""
        original = Case(
            {
                "case_id": "case-rt",
                "title": "Roundtrip",
                "summary": "Summary",
                "overview": "Overview",
                "escalation": "focus",
                "targets": ["t1"],
                "items": [{"type": "hit", "value": "v1"}],
                "rules": [{"destination": "/b", "query": "q", "author": "admin"}],
                "enrichments": [{"item": "item-004", "annotations": ["x"]}],
                "tasks": [
                    {
                        "id": "00000000-0000-0000-0000-000000000099",
                        "assignment": "a",
                        "summary": "s",
                        "path": "/d",
                    }
                ],
            }
        )

        primitives = original.as_primitives()
        rebuilt = Case(primitives)

        assert rebuilt.case_id == original.case_id
        assert rebuilt.title == original.title
        assert rebuilt.escalation == original.escalation
        assert rebuilt.summary == original.summary
        assert rebuilt.overview == original.overview
        assert rebuilt.targets == original.targets
        assert len(rebuilt.items) == len(original.items)
        assert rebuilt.items[0].type == original.items[0].type
        assert rebuilt.items[0].value == original.items[0].value
        assert rebuilt.items[0].id == original.items[0].id
        assert len(rebuilt.rules) == len(original.rules)
        assert rebuilt.rules[0].destination == original.rules[0].destination
        assert rebuilt.rules[0].query == original.rules[0].query
        assert rebuilt.rules[0].author == original.rules[0].author
        assert len(rebuilt.enrichments) == len(original.enrichments)
        assert rebuilt.enrichments[0].item == original.enrichments[0].item
        assert rebuilt.enrichments[0].annotations == original.enrichments[0].annotations
        assert len(rebuilt.tasks) == len(original.tasks)
        assert rebuilt.tasks[0].assignment == original.tasks[0].assignment
        assert rebuilt.tasks[0].summary == original.tasks[0].summary

    def test_random_case_model(self):
        """random_model_obj can generate a valid Case.

        The randomizer may generate case items with invalid parent values,
        so we retry a few times to get a valid random case.
        """
        for _ in range(10):
            try:
                case = random_model_obj(Case)
                assert case.case_id is not None
                assert case.title is not None
                return
            except HowlerValueError:
                continue
        pytest.fail("Could not generate a valid random Case in 10 attempts")

    def test_case_visible_defaults_to_true(self):
        """Case.visible is True by default."""
        case = Case(
            {
                "case_id": "case-vis",
                "title": "Visibility Default",
                "summary": "S",
                "overview": "O",
                "escalation": "normal",
            }
        )

        assert case.visible is True

    def test_case_visible_can_be_set_to_false(self):
        """Case.visible can be explicitly set to False."""
        case = Case(
            {
                "case_id": "case-hidden",
                "title": "Hidden Case",
                "summary": "S",
                "overview": "O",
                "escalation": "crisis",
                "visible": False,
            }
        )

        assert case.visible is False

    def test_case_visible_included_in_primitives(self):
        """visible field is present in as_primitives output for Case."""
        case = Case(
            {
                "case_id": "case-prim",
                "title": "T",
                "summary": "S",
                "overview": "O",
                "escalation": "focus",
            }
        )

        primitives = case.as_primitives()
        assert "visible" in primitives
        assert primitives["visible"] is True

    def test_case_date_fields(self):
        """Optional date fields can be set and parsed correctly."""
        case = Case(
            {
                "case_id": "case-dates",
                "title": "Dates",
                "summary": "S",
                "overview": "O",
                "escalation": "normal",
                "start": "2025-01-01T00:00:00Z",
                "end": "2025-12-31T23:59:59Z",
            }
        )

        assert case.start is not None
        assert case.start.year == 2025
        assert case.start.month == 1
        assert case.start.day == 1
        assert case.end is not None
        assert case.end.year == 2025
        assert case.end.month == 12
        assert case.end.day == 31

    def test_case_invalid_date_raises(self):
        """Invalid date format raises HowlerValueError."""
        with pytest.raises(HowlerValueError):
            Case(
                {
                    "case_id": "case-bad-date",
                    "title": "T",
                    "summary": "S",
                    "overview": "O",
                    "escalation": "normal",
                    "start": "not-a-date",
                }
            )

    def test_case_with_log_entries(self):
        """Case stores CaseLog entries and includes them in as_primitives."""
        case = Case(
            {
                "case_id": "case-log",
                "title": "T",
                "summary": "S",
                "overview": "O",
                "escalation": "normal",
                "log": [
                    {"timestamp": "NOW", "explanation": "Case created", "user": "admin"},
                ],
            }
        )

        assert len(case.log) == 1
        assert case.log[0].user == "admin"
        assert case.log[0].explanation == "Case created"

        primitives = case.as_primitives()
        assert "log" in primitives
        assert len(primitives["log"]) == 1
        assert primitives["log"][0]["user"] == "admin"


class TestCaseItemIdParent:
    """Tests for the CaseItem id and parent fields."""

    def test_case_item_has_auto_generated_id(self):
        """CaseItem gets an auto-generated UUID id."""
        item = CaseItem({"type": "hit", "value": "val"})
        assert item.id is not None

    def test_case_item_parent_defaults_to_none(self):
        """CaseItem.parent defaults to None (root-level)."""
        item = CaseItem({"type": "hit", "value": "val"})
        assert item.parent is None

    def test_case_item_parent_can_be_set(self):
        """CaseItem.parent can be set to a folder id."""
        item = CaseItem({"type": "hit", "value": "val", "parent": "folder-uuid"})
        assert item.parent == "folder-uuid"

    def test_case_item_id_and_parent_in_primitives(self):
        """id and parent are included in as_primitives output."""
        item = CaseItem({"type": "hit", "value": "val", "parent": "folder-uuid"})
        primitives = item.as_primitives()
        assert "id" in primitives
        assert primitives["parent"] == "folder-uuid"

    def test_case_item_case_type_requires_null_parent(self):
        """Case items must have parent=None (root-only)."""
        with pytest.raises(HowlerValueError, match="root-level"):
            CaseItem({"type": "case", "value": "case-123", "parent": "folder-uuid"})

    def test_case_item_case_type_allows_null_parent(self):
        """Case items with parent=None are valid."""
        item = CaseItem({"type": "case", "value": "case-123"})
        assert item.parent is None

    def test_case_item_folder_type(self):
        """CaseItem accepts 'folder' as a valid type."""
        item = CaseItem({"type": "folder", "name": "My Folder"})
        assert item.type == "folder"
        assert item.value == "My Folder"

    def test_case_item_markdown_type(self):
        """CaseItem accepts 'markdown' as a valid type."""
        item = CaseItem({"type": "markdown", "value": "# Hello\n\nWorld"})
        assert item.type == "markdown"
        assert item.value == "# Hello\n\nWorld"

    @pytest.mark.parametrize("item_type", sorted(CaseItemTypes.list()))
    def test_all_item_types_accepted(self, item_type):
        """All CASE_ITEM_TYPES including folder and markdown are accepted."""
        if item_type == "folder":
            item = CaseItem({"type": item_type, "name": "val"})
        elif item_type == "case":
            item = CaseItem({"type": item_type, "value": "val"})
        else:
            item = CaseItem({"type": item_type, "value": "val"})
        assert item.type == item_type

    def test_case_item_folder_with_parent(self):
        """A folder can be nested inside another folder."""
        item = CaseItem({"type": "folder", "name": "Sub Folder", "parent": "parent-folder-id"})
        assert item.parent == "parent-folder-id"
        assert item.type == "folder"
        assert item.value == "Sub Folder"
