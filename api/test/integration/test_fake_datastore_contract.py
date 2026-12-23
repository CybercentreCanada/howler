"""Behaviour that the in-memory fake datastore must share with Elasticsearch."""

from uuid import uuid4

import pytest

from howler.datastore.collection import CREATE_TOKEN
from howler.datastore.exceptions import VersionConflictException
from howler.odm.models.case import Case
from test.utils.fake_datastore import FakeCollection


@pytest.fixture(params=["fake", "elasticsearch"])
def collection(request):
    """The fake and the real case collection, removing anything written to the real one."""
    if request.param == "fake":
        yield FakeCollection(Case)
        return

    cases = request.getfixturevalue("datastore_connection").case
    created: list[str] = []
    real_save = cases.save

    def tracking_save(key, *args, **kwargs):
        created.append(key)
        return real_save(key, *args, **kwargs)

    cases.save = tracking_save
    try:
        yield cases
    finally:
        del cases.save
        for key in set(created):
            cases.delete(key)


def _case(title: str = "Contract") -> Case:
    """Build a case with an unused ID."""
    return Case({"case_id": str(uuid4()), "title": title, "summary": "Summary"})


def test_missing_document(collection):
    key = str(uuid4())

    assert collection.get_if_exists(key) is None
    assert collection.get_if_exists(key, version=True) == (None, CREATE_TOKEN)


def test_saved_document_is_read_back_with_the_returned_version(collection):
    case = _case()

    version = collection.save(case.case_id, case)

    stored, stored_version = collection.get(case.case_id, version=True)
    assert (stored.title, stored_version) == ("Contract", version)
    assert collection.get(case.case_id, as_obj=False)["title"] == "Contract"


def test_reads_are_independent_copies(collection):
    case = _case()
    collection.save(case.case_id, case)

    case.title = "Changed after save"
    collection.get(case.case_id).title = "Changed after read"

    assert collection.get(case.case_id).title == "Contract"


def test_create_token_refuses_to_overwrite(collection):
    case = _case()
    collection.save(case.case_id, case, version=CREATE_TOKEN)

    with pytest.raises(VersionConflictException):
        collection.save(case.case_id, _case("Other"), version=CREATE_TOKEN)

    assert collection.get(case.case_id).title == "Contract"


def test_stale_version_is_refused(collection):
    case = _case()
    stale = collection.save(case.case_id, case)
    current = collection.save(case.case_id, case, version=stale)

    assert current != stale
    with pytest.raises(VersionConflictException):
        collection.save(case.case_id, _case("Other"), version=stale)

    assert collection.get(case.case_id).title == "Contract"


def test_versioned_save_of_a_deleted_document_is_refused(collection):
    case = _case()
    version = collection.save(case.case_id, case)
    assert collection.delete(case.case_id)

    with pytest.raises(VersionConflictException):
        collection.save(case.case_id, case, version=version)


def test_save_without_a_version_overwrites(collection):
    case = _case()
    collection.save(case.case_id, case)
    case.title = "Overwritten"

    collection.save(case.case_id, case)

    assert collection.get(case.case_id).title == "Overwritten"
