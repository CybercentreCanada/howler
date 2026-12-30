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


def _save_analytic(datastore: HowlerDatastore, **fields) -> Analytic:
    analytic: Analytic = datastore.analytic.search("analytic_id:*")["items"][0]
    for field, value in {"owner": "admin", "contributors": [], "aim_profile": None, "log": [], **fields}.items():
        setattr(analytic, field, value)
    datastore.analytic.save(analytic.analytic_id, analytic, refresh="wait_for")
    return analytic


def _put_analytic(session, host, analytic, data, **headers):
    url = f"{host}/api/v1/analytic/{analytic.analytic_id}"
    return session.put(url, params={"refresh": "wait_for"}, json=data, headers=headers)


def test_update_analytic_profile_merges_fields_and_null_clears_overrides(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic = _save_analytic(datastore)

    for update, expected in (
        ({"score_thresholds": [1, 2, 3, 4, 5]}, {"score_thresholds": [1, 2, 3, 4, 5]}),
        ({"efficacy": "product"}, {"score_thresholds": [1, 2, 3, 4, 5], "efficacy": "product"}),
        ({"score_thresholds": None}, {"efficacy": "product"}),
        (None, None),
    ):
        response = _put_analytic(session, host, analytic, {"aim_profile": update})
        assert response.status_code == 200, response.text
        assert response.headers["ETag"]
        updated = response.json()["api_response"]
        assert updated.get("aim_profile") == expected
        assert (updated["log"][-1]["key"], updated["log"][-1]["user"]) == ("aim_profile", "admin")
    assert len(updated["log"]) == 4


def test_owner_contributor_and_admin_can_update_analytic_profile(
    datastore: HowlerDatastore, login_session, user_sessions
):
    admin_session, host = login_session
    analytic = _save_analytic(datastore, owner="user", contributors=["huey"])
    updates = [
        (user_sessions["user"][0], {"score_thresholds": [1, 2, 3, 4, 5]}),
        (user_sessions["huey"][0], {"efficacy": "min"}),
        (admin_session, {"ambiguity_thresholds": [2, 4, 6, 8, 10]}),
    ]

    for session, profile_update in updates:
        response = _put_analytic(session, host, analytic, {"aim_profile": profile_update})
        assert response.status_code == 200, response.text

    updated = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert updated["aim_profile"] == {key: value for _, update in updates for key, value in update.items()}
    assert len(updated["log"]) == 3


@pytest.mark.parametrize(
    ("owner", "update", "headers", "status"),
    [
        ("huey", {"aim_profile": {"score_thresholds": [2, 3, 4, 5, 6]}}, {}, 403),
        ("user", {"aim_profile": {"score_thresholds": [1, 1, 3, 4, 5]}}, {}, 400),
        ("user", {}, {"If-Match": "stale-version"}, 409),
    ],
    ids=["unpermitted-profile", "invalid-profile", "stale-if-match"],
)
def test_rejected_analytic_update_does_not_save_other_fields(
    datastore: HowlerDatastore, user_sessions, owner, update, headers, status
):
    session, host = user_sessions["user"]
    analytic = _save_analytic(
        datastore, owner=owner, description="before", aim_profile={"score_thresholds": [1, 2, 3, 4, 5]}
    )
    before = datastore.analytic.get(analytic.analytic_id, as_obj=False)

    response = _put_analytic(session, host, analytic, {"description": "must not be saved", **update}, **headers)

    assert response.status_code == status, response.text
    assert datastore.analytic.get(analytic.analytic_id, as_obj=False) == before


def test_stale_if_match_rejects_an_update_without_changes(datastore: HowlerDatastore, login_session):
    session, host = login_session
    analytic = _save_analytic(datastore, description="unchanged")

    response = _put_analytic(session, host, analytic, {"description": "unchanged"}, **{"If-Match": "stale-version"})

    assert response.status_code == 409


def test_unpermitted_user_can_send_back_an_unchanged_aim_profile(datastore: HowlerDatastore, user_sessions):
    session, host = user_sessions["user"]
    profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    analytic = _save_analytic(datastore, owner="huey", aim_profile=profile)
    update = {"description": "regular edit", "triage_settings": {"skip_rationale": True}, "aim_profile": profile}

    response = _put_analytic(session, host, analytic, update)

    assert response.status_code == 200, response.text
    updated = response.json()["api_response"]
    assert updated["description"] == "regular edit"
    assert updated["triage_settings"]["skip_rationale"] is True


def test_other_analytic_routes_preserve_profile_and_log(datastore: HowlerDatastore, login_session):
    session, host = login_session
    profile = {"score_thresholds": [1, 2, 3, 4, 5]}
    log = Log({"timestamp": "2026-01-01T00:00:00Z", "explanation": "Existing profile change", "user": "admin"})
    analytic = _save_analytic(datastore, aim_profile=profile, log=[log])

    for route, data in (("comments", {"value": "ordinary comment"}), ("owner", {"username": "user"})):
        get_api_data(
            session,
            f"{host}/api/v1/analytic/{analytic.analytic_id}/{route}",
            method="POST",
            data=json.dumps({**data, "aim_profile": None, "log": []}),
        )

    saved = datastore.analytic.get(analytic.analytic_id, as_obj=False)
    assert saved["aim_profile"] == profile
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
