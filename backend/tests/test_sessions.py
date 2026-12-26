"""Refresh-token rotation, logout, the sessions list, and password change."""
from datetime import datetime, timedelta

import pytest

from database.models import User, UserSession

from tests.support import NEW_PASSWORD, PASSWORD, assert_error, bearer, login, register, sign_in

INVALID_REFRESH = "Invalid or expired refresh token"


def refresh(client, token):
    return client.post("/api/auth/refresh", json={"refresh_token": token})


def is_signed_in(client, access_token) -> bool:
    status = client.get("/api/auth/profile", headers=bearer(access_token)).status_code
    assert status in (200, 401), status
    return status == 200


# ── Refresh ─────────────────────────────────────────────────────────────────

def test_refresh_returns_a_new_pair_and_keeps_the_session(client, user):
    first = sign_in(client, user).tokens

    response = refresh(client, first["refresh_token"])

    assert response.status_code == 200
    second = response.json()
    assert second["session_id"] == first["session_id"]
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]
    assert second["user"]["id"] == user.id
    assert 0 < second["refresh_expires_in"] <= 14 * 24 * 3600
    assert response.headers["cache-control"] == "no-store"
    assert is_signed_in(client, second["access_token"])


def test_the_refresh_token_is_stored_only_as_a_hash(client, db, user):
    tokens = sign_in(client, user).tokens
    sid, secret = tokens["refresh_token"].split(".")

    row = db.query(UserSession).filter(UserSession.id == tokens["session_id"]).one()

    assert row.session_token == sid
    assert secret not in (row.refresh_token_hash, row.previous_token_hash, row.session_token)
    assert len(row.refresh_token_hash) == 64


def test_replaying_a_refresh_token_that_was_rotated_away_ends_the_session(client, db, user):
    first = sign_in(client, user).tokens
    second = refresh(client, first["refresh_token"]).json()
    third = refresh(client, second["refresh_token"]).json()

    # Two rotations old: somebody other than the rightful client holds a copy.
    replay = refresh(client, first["refresh_token"])

    assert assert_error(replay, 401, "AUTH_ERROR")["message"] == INVALID_REFRESH
    # The whole session is over: the newest refresh token and every access
    # token issued for the session stop working too.
    assert_error(refresh(client, third["refresh_token"]), 401, "AUTH_ERROR")
    for tokens in (first, second, third):
        assert not is_signed_in(client, tokens["access_token"])
    row = db.query(UserSession).filter(UserSession.id == first["session_id"]).one()
    assert row.revoked_at is not None and row.revoked_reason == "refresh_token_reuse"


def test_replaying_the_previous_refresh_token_after_the_grace_period_ends_the_session(client, db, user):
    first = sign_in(client, user).tokens
    second = refresh(client, first["refresh_token"]).json()
    # Eleven seconds pass (the grace period for two tabs refreshing at once is ten).
    db.query(UserSession).filter(UserSession.id == first["session_id"]).update(
        {UserSession.rotated_at: datetime.utcnow() - timedelta(seconds=11)}
    )
    db.commit()

    assert_error(refresh(client, first["refresh_token"]), 401, "AUTH_ERROR")

    assert_error(refresh(client, second["refresh_token"]), 401, "AUTH_ERROR")
    assert not is_signed_in(client, second["access_token"])


def test_a_concurrent_retry_with_the_just_replaced_token_is_refused_but_revokes_nothing(client, user):
    first = sign_in(client, user).tokens
    second = refresh(client, first["refresh_token"]).json()

    # What a second browser tab refreshing in the same moment looks like.
    retry = refresh(client, first["refresh_token"])

    assert assert_error(retry, 401, "AUTH_ERROR")["message"] == INVALID_REFRESH
    assert is_signed_in(client, second["access_token"])
    assert refresh(client, second["refresh_token"]).status_code == 200


@pytest.mark.parametrize("token", ["garbage", "no-such-session.secret", ".", "a.", ".b", "x" * 512])
def test_refresh_refuses_anything_that_is_not_a_live_refresh_token(client, token):
    assert assert_error(refresh(client, token), 401, "AUTH_ERROR")["message"] == INVALID_REFRESH


def test_refresh_refuses_an_access_token_and_a_wrong_secret(client, db, user):
    tokens = sign_in(client, user).tokens
    sid = tokens["refresh_token"].split(".")[0]

    assert_error(refresh(client, tokens["access_token"]), 401, "AUTH_ERROR")
    # A right session id with a guessed secret is a replay as far as the server
    # can tell: it is refused and the session is ended.
    assert_error(refresh(client, f"{sid}.guessed-secret"), 401, "AUTH_ERROR")
    assert_error(refresh(client, tokens["refresh_token"]), 401, "AUTH_ERROR")


def test_refresh_refuses_an_expired_session(client, db, user):
    tokens = sign_in(client, user).tokens
    db.query(UserSession).filter(UserSession.id == tokens["session_id"]).update(
        {UserSession.expires_at: datetime.utcnow() - timedelta(seconds=1)}
    )
    db.commit()

    assert_error(refresh(client, tokens["refresh_token"]), 401, "AUTH_ERROR")


def test_refresh_refuses_a_disabled_account_and_does_not_rotate(client, db, user):
    tokens = sign_in(client, user).tokens
    db.query(User).filter(User.id == user.id).update({"is_active": False})
    db.commit()

    assert_error(refresh(client, tokens["refresh_token"]), 403, "AUTHORIZATION_ERROR")

    # The rotation was rolled back: once re-enabled, the same token still works.
    db.query(User).filter(User.id == user.id).update({"is_active": True})
    db.commit()
    assert refresh(client, tokens["refresh_token"]).status_code == 200


def test_a_session_cannot_be_refreshed_past_its_maximum_lifetime(client, db, user):
    tokens = sign_in(client, user).tokens
    # Created 89 days ago, limit 90: the refreshed session may live one more day,
    # not another full 14.
    db.query(UserSession).filter(UserSession.id == tokens["session_id"]).update(
        {UserSession.created_at: datetime.utcnow() - timedelta(days=89)}
    )
    db.commit()

    refreshed = refresh(client, tokens["refresh_token"]).json()

    assert 0 < refreshed["refresh_expires_in"] <= 24 * 3600


def test_refresh_is_limited_per_client_address(client, user):
    for _ in range(60):
        assert refresh(client, "garbage").status_code == 401

    response = refresh(client, "garbage")

    assert_error(response, 429, "RATE_LIMITED")
    assert int(response.headers["retry-after"]) > 0


# ── Logout ──────────────────────────────────────────────────────────────────

def test_logout_ends_the_access_token_and_the_session(client, db, user):
    tokens = sign_in(client, user).tokens

    response = client.post("/api/auth/logout", headers=bearer(tokens["access_token"]))

    assert response.status_code == 200
    assert response.json()["token_invalidated"] is True
    assert not is_signed_in(client, tokens["access_token"])
    assert_error(refresh(client, tokens["refresh_token"]), 401, "AUTH_ERROR")
    row = db.query(UserSession).filter(UserSession.id == tokens["session_id"]).one()
    assert row.revoked_at is not None and row.revoked_reason == "logout"


def test_logout_also_ends_earlier_access_tokens_of_the_same_session(client, user):
    first = sign_in(client, user).tokens
    second = refresh(client, first["refresh_token"]).json()

    client.post("/api/auth/logout", headers=bearer(second["access_token"]))

    # The token from before the refresh is not the one that was presented.
    assert not is_signed_in(client, first["access_token"])


def test_logout_leaves_other_sessions_and_other_users_alone(client, user, other_user):
    phone = sign_in(client, user).tokens
    laptop = sign_in(client, user).tokens
    somebody_else = sign_in(client, other_user).tokens

    client.post("/api/auth/logout", headers=bearer(phone["access_token"]))

    assert is_signed_in(client, laptop["access_token"])
    assert refresh(client, laptop["refresh_token"]).status_code == 200
    assert is_signed_in(client, somebody_else["access_token"])


def test_logout_all_ends_every_session_of_the_user_only(client, user, other_user):
    phone = sign_in(client, user).tokens
    laptop = sign_in(client, user).tokens
    somebody_else = sign_in(client, other_user).tokens

    response = client.post("/api/auth/logout-all", headers=bearer(phone["access_token"]))

    assert response.status_code == 200
    for tokens in (phone, laptop):
        assert not is_signed_in(client, tokens["access_token"])
        assert_error(refresh(client, tokens["refresh_token"]), 401, "AUTH_ERROR")
    assert is_signed_in(client, somebody_else["access_token"])
    # Signing in again works straight away, in the same second.
    assert is_signed_in(client, sign_in(client, user).tokens["access_token"])


# ── Sessions list ───────────────────────────────────────────────────────────

def test_sessions_lists_the_users_live_sessions_and_marks_the_current_one(client, user):
    phone = sign_in(client, user).tokens
    laptop = client.post(
        "/api/auth/login", json={"username": user.username, "password": PASSWORD},
        headers={"User-Agent": "Laptop Browser/1.0"},
    ).json()

    response = client.get("/api/auth/sessions", headers=bearer(laptop["access_token"]))

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 2
    by_id = {s["id"]: s for s in body["sessions"]}
    assert set(by_id) == {phone["session_id"], laptop["session_id"]}
    assert by_id[laptop["session_id"]]["current"] is True
    assert by_id[phone["session_id"]]["current"] is False
    assert by_id[laptop["session_id"]]["device"] == "Laptop Browser/1.0"
    # Never the token id or the hashes.
    assert set(body["sessions"][0]) == {
        "id", "current", "device", "ip_address", "last_ip_address", "created_at", "last_used_at", "expires_at",
    }
    assert phone["refresh_token"].split(".")[0] not in response.text


def test_revoking_a_session_ends_its_tokens_and_no_others(client, user):
    phone = sign_in(client, user).tokens
    laptop = sign_in(client, user).tokens

    response = client.delete(f"/api/auth/sessions/{phone['session_id']}", headers=bearer(laptop["access_token"]))

    assert response.status_code == 200
    assert response.json() == {
        "message": "Session ended", "session_id": phone["session_id"], "current": False,
        "access_token_revoked": True,
    }
    assert not is_signed_in(client, phone["access_token"])
    assert_error(refresh(client, phone["refresh_token"]), 401, "AUTH_ERROR")
    assert is_signed_in(client, laptop["access_token"])
    listed = client.get("/api/auth/sessions", headers=bearer(laptop["access_token"])).json()
    assert [s["id"] for s in listed["sessions"]] == [laptop["session_id"]]
    # Ended once; a second attempt finds nothing.
    assert_error(
        client.delete(f"/api/auth/sessions/{phone['session_id']}", headers=bearer(laptop["access_token"])),
        404, "NOT_FOUND",
    )


def test_revoking_the_current_session_signs_the_caller_out(client, user):
    tokens = sign_in(client, user).tokens

    response = client.delete(f"/api/auth/sessions/{tokens['session_id']}", headers=bearer(tokens["access_token"]))

    assert response.json()["current"] is True
    assert not is_signed_in(client, tokens["access_token"])


def test_a_session_id_that_is_not_an_id_is_rejected(client, user):
    headers = sign_in(client, user).headers
    for bad in ("0", "-1", "abc", "99999999999"):
        assert_error(client.delete(f"/api/auth/sessions/{bad}", headers=headers), 422, "VALIDATION_ERROR")


# ── Password change ─────────────────────────────────────────────────────────

def change_password(client, headers, current, new):
    return client.post(
        "/api/auth/change-password", headers=headers, json={"current_password": current, "new_password": new}
    )


def test_changing_the_password_signs_out_every_session(client, user):
    phone = sign_in(client, user).tokens
    laptop = sign_in(client, user).tokens

    response = change_password(client, bearer(phone["access_token"]), PASSWORD, NEW_PASSWORD)

    assert response.status_code == 200
    for tokens in (phone, laptop):
        assert not is_signed_in(client, tokens["access_token"])
        assert_error(refresh(client, tokens["refresh_token"]), 401, "AUTH_ERROR")
    assert_error(login(client, user), 401, "AUTH_ERROR")  # the old password
    assert login(client, user, password=NEW_PASSWORD).status_code == 200


def test_a_wrong_current_password_changes_nothing_and_keeps_the_session(client, user):
    tokens = sign_in(client, user).tokens

    response = change_password(client, bearer(tokens["access_token"]), "Wrong-Password-1", NEW_PASSWORD)

    # 422, not 401: a 401 makes clients drop a session that is perfectly fine.
    assert assert_error(response, 422, "VALIDATION_ERROR")["message"] == "Current password is incorrect"
    assert is_signed_in(client, tokens["access_token"])
    assert login(client, user).status_code == 200


def test_the_new_password_must_differ_and_meet_the_policy(client, user):
    headers = sign_in(client, user).headers

    assert_error(change_password(client, headers, PASSWORD, PASSWORD), 422, "VALIDATION_ERROR")
    assert_error(change_password(client, headers, PASSWORD, "weak"), 422, "VALIDATION_ERROR")
    assert login(client, user).status_code == 200


def test_current_password_guesses_are_limited_per_account(client, user):
    headers = sign_in(client, user).headers
    for _ in range(5):
        assert change_password(client, headers, "Wrong-Password-1", NEW_PASSWORD).status_code == 422

    # A stolen session must not be a free oracle for the password: the sixth
    # attempt is refused even though it is right.
    response = change_password(client, headers, PASSWORD, NEW_PASSWORD)

    assert_error(response, 429, "RATE_LIMITED")
    assert login(client, user).status_code == 200  # unchanged


def test_registration_starts_a_session_like_login_does(client):
    account = register(client)

    listed = client.get("/api/auth/sessions", headers=account.headers).json()

    assert [s["id"] for s in listed["sessions"]] == [account.tokens["session_id"]]
    assert listed["sessions"][0]["current"] is True
    assert refresh(client, account.tokens["refresh_token"]).status_code == 200
