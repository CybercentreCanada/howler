import json

import pytest

from howler.datastore.howler_store import HowlerDatastore
from howler.odm.models.analytic import Analytic
from howler.odm.models.log import Log
from howler.odm.random_data import create_analytics, wipe_analytics
from test.conftest import get_api_data


@pytest.fixture(scope="module")
def datastore(datastore_connection):
    ds = datastore_connection
    try:
        wipe_analytics(ds)
        create_analytics(ds)

        yield ds
    finally:
        wipe_analytics(ds)


def test_get_analytics(datastore: HowlerDatastore, login_session):
    session, host = login_session

    resp = get_api_data(session, f"{host}/api/v1/analytic")

    assert len(resp) == len(datastore.analytic.search("analytic_id:*")["items"])


def test_get_analytic(datastore: HowlerDatastore, login_session):
    session, host = login_session

    analytic_id = datastore.analytic.search("analytic_id:*")["items"][0]["analytic_id"]

    resp = get_api_data(session, f"{host}/api/v1/analytic/{analytic_id}")

    assert resp["analytic_id"] == analytic_id


def test_update_analytic(datastore: HowlerDatastore, login_session):
    session, host = login_session

    new_desc = "blah blah blah"

    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]

    assert analytic.description != new_desc

    updated = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/",
        method="PUT",
        data=json.dumps({"description": new_desc}),
    )

    assert updated["description"] == new_desc
    assert updated["log"][-1]["key"] == "description"
    assert updated["log"][-1]["user"] == "admin"


def test_update_analytic_profile_persists_an_audit_entry(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "admin"
    analytic.contributors = []
    analytic.aim_profile = None
    analytic.log = []
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    response = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for",
        method="PUT",
        data=json.dumps({"aim_profile": profile}),
        raw=True,
    )

    assert response.status_code == 200, response.text
    assert response.headers["ETag"]
    updated = response.json()["api_response"]
    assert updated["aim_profile"] == profile
    assert updated["log"][-1]["key"] == "aim_profile"
    assert updated["log"][-1]["user"] == "admin"


def test_update_analytic_profile_merges_fields_and_null_clears_overrides(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "admin"
    analytic.aim_profile = None
    analytic.log = []
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    url = f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for"

    first = get_api_data(
        session,
        url,
        method="PUT",
        data=json.dumps({"aim_profile": {"score_thresholds": [1, 2, 3, 4, 5]}}),
    )
    assert first["aim_profile"] == {"score_thresholds": [1, 2, 3, 4, 5]}

    second = get_api_data(session, url, method="PUT", data=json.dumps({"aim_profile": {"efficacy": "product"}}))
    assert second["aim_profile"] == {"score_thresholds": [1, 2, 3, 4, 5], "efficacy": "product"}

    third = get_api_data(
        session,
        url,
        method="PUT",
        data=json.dumps({"aim_profile": {"score_thresholds": None}}),
    )
    assert third["aim_profile"] == {"efficacy": "product"}

    fourth = get_api_data(session, url, method="PUT", data=json.dumps({"aim_profile": None}))
    assert fourth.get("aim_profile") is None
    assert len(fourth["log"]) == 4


def test_owner_contributor_and_admin_can_update_analytic_profile(
    datastore: HowlerDatastore, login_session, user_sessions
):
    admin_session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "user"
    analytic.contributors = ["huey"]
    analytic.aim_profile = None
    analytic.log = []
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    url = f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for"
    updates = [
        (user_sessions["user"][0], {"score_thresholds": [1, 2, 3, 4, 5]}),
        (user_sessions["huey"][0], {"efficacy": "min"}),
        (admin_session, {"ambiguity_thresholds": [2, 4, 6, 8, 10]}),
    ]

    for session, profile_update in updates:
        response = get_api_data(
            session,
            url,
            method="PUT",
            data=json.dumps({"aim_profile": profile_update}),
            raw=True,
        )
        assert response.status_code == 200, response.text
        assert response.headers["ETag"]

    updated = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert updated["aim_profile"] == {
        "score_thresholds": [1, 2, 3, 4, 5],
        "efficacy": "min",
        "ambiguity_thresholds": [2, 4, 6, 8, 10],
    }
    assert len(updated["log"]) == 3


def test_unpermitted_aim_profile_update_does_not_save_other_fields(datastore: HowlerDatastore, host, user_sessions):
    user_session, _ = user_sessions["user"]
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "huey"
    analytic.contributors = []
    analytic.description = "before denied request"
    stored_profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    analytic.aim_profile = stored_profile
    analytic.log = []
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    response = get_api_data(
        user_session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for",
        method="PUT",
        data=json.dumps(
            {
                "description": "must not be saved",
                "aim_profile": {"score_thresholds": [2, 3, 4, 5, 6]},
            }
        ),
        raw=True,
    )

    assert response.status_code == 403
    saved = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["description"] == "before denied request"
    assert saved["aim_profile"] == stored_profile
    assert saved["log"] == []

    allowed = get_api_data(
        user_session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for",
        method="PUT",
        data=json.dumps(
            {
                "description": "regular edit",
                "triage_settings": {"skip_rationale": True},
                "aim_profile": stored_profile,
            }
        ),
        raw=True,
    )
    assert allowed.status_code == 200
    updated = allowed.json()["api_response"]
    assert updated["description"] == "regular edit"
    assert updated["triage_settings"]["skip_rationale"] is True


def test_invalid_aim_profile_returns_400_without_saving_other_fields(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "admin"
    analytic.aim_profile = None
    analytic.log = []
    analytic.description = "before invalid request"
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    response = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for",
        method="PUT",
        data=json.dumps(
            {
                "description": "must not be saved",
                "aim_profile": {"score_thresholds": [1, 1, 3, 4, 5]},
            }
        ),
        raw=True,
    )

    assert response.status_code == 400
    saved = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["description"] == "before invalid request"
    assert saved.get("aim_profile") is None
    assert saved["log"] == []


def test_update_analytic_rejects_stale_if_match(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "admin"
    analytic.aim_profile = None
    analytic.log = []
    analytic.description = "before stale request"
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    response = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}?refresh=wait_for",
        method="PUT",
        data=json.dumps({"description": "before stale request"}),
        headers={"content-type": "application/json", "If-Match": "stale-version"},
        raw=True,
    )

    assert response.status_code == 409
    saved = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["description"] == "before stale request"
    assert saved["log"] == []


def test_other_analytic_routes_preserve_profile_and_log(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    analytic.owner = "admin"
    analytic.aim_profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    analytic.log = [
        Log({"timestamp": "2026-01-01T00:00:00Z", "explanation": "Existing profile change", "user": "admin"})
    ]
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")

    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/comments",
        method="POST",
        data=json.dumps({"value": "ordinary comment", "aim_profile": None, "log": []}),
    )
    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/owner",
        method="POST",
        data=json.dumps({"username": "user", "aim_profile": None, "log": []}),
    )

    saved = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["aim_profile"] == {"score_thresholds": [1, 2, 3, 4, 5]}
    assert saved["log"][0]["explanation"] == "Existing profile change"


def test_change_ownership(datastore: HowlerDatastore, login_session):
    session, host = login_session

    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]

    new_owner = "admin" if analytic.owner != "admin" else "user"

    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/owner",
        method="POST",
        data=json.dumps({"username": new_owner}),
    )

    resp = get_api_data(session, f"{host}/api/v1/analytic/{analytic.analytic_id}")

    assert resp["owner"] == new_owner


def test_comments(datastore: HowlerDatastore, login_session):
    session, host = login_session

    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]

    new_comments = []
    for c in analytic.comment:
        c["user"] = "admin"
        new_comments.append(c)

    analytic.comment = new_comments
    datastore.analytic.save(analytic.analytic_id, analytic)
    datastore.analytic.commit()

    resp = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/comments",
        method="POST",
        data=json.dumps({"value": "potato"}),
    )

    assert len(resp["comment"]) == len(analytic.comment) + 1

    resp = get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/comments/{resp['comment'][0]['id']}",
        method="PUT",
        data=json.dumps({"value": "potato2"}),
    )

    assert any(comment["value"] == "potato2" for comment in resp["comment"])

    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/comments",
        method="DELETE",
        data=json.dumps([resp["comment"][0]["id"]]),
    )

    final_analytic = get_api_data(session, f"{host}/api/v1/analytic/{analytic.analytic_id}")

    assert len(final_analytic["comment"]) == len(resp["comment"]) - 1


def test_favourite(datastore: HowlerDatastore, login_session):
    session, host = login_session

    uname = get_api_data(session, f"{host}/api/v1/user/whoami", method="GET")["username"]

    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]

    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/favourite",
        method="POST",
        data={},
    )

    datastore.user.commit()

    assert analytic.analytic_id in datastore.user.search(f"uname:{uname}")["items"][0]["favourite_analytics"]

    get_api_data(
        session,
        f"{host}/api/v1/analytic/{analytic.analytic_id}/favourite",
        method="DELETE",
    )

    datastore.user.commit()

    assert analytic.analytic_id not in datastore.user.search(f"uname:{uname}")["items"][0]["favourite_analytics"]


# def test_delete(datastore: HowlerDatastore, login_session):
#     session, host = login_session

#     analytic: Analytic = datastore.analytic.search("_exists_:rule")["items"][0]

#     get_api_data(
#         session,
#         f"{host}/api/v1/analytic/{analytic.analytic_id}",
#         method="DELETE",
#     )

#     datastore.analytic.commit()

#     assert not datastore.analytic.exists(analytic.analytic_id)
