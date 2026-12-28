"""Attacks on sign-in and account ownership that have to fail."""
import threading

import pytest

from api import auth as auth_api
from api import email_verification, google_auth
from core.auth import auth_manager
from core.validators import network_of
from database.models import AuditLog, EmailVerificationWaiver, UserSession

from tests.conftest import ADMIN_EMAIL
from tests.support import PASSWORD, assert_error, bearer, login, register, sign_in

NEW_PASSWORD = "An0ther-Passphrase"
HOME, ELSEWHERE = "198.51.100.7", "203.0.113.99"


@pytest.fixture
def come_from(client, monkeypatch):
    """Make the following requests arrive from this address."""
    def _set(address):
        monkeypatch.setattr(client._transport, "client", (address, 50000))
    return _set


def change_password(client, account, current=PASSWORD, new=NEW_PASSWORD):
    return client.post("/api/auth/change-password", headers=account.headers,
                       json={"current_password": current, "new_password": new})


def profile(client, access_token):
    return client.get("/api/auth/profile", headers=bearer(access_token))


def refresh(client, tokens):
    return client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]})


def open_sessions(db, account):
    db.rollback()
    return db.query(UserSession).filter(UserSession.user_id == account.id, UserSession.revoked_at.is_(None)).count()


# ── A password change against a sign-in that is under way ───────────────────

def test_a_login_with_the_old_password_is_refused_when_it_changes_during_the_check(client, db, user, monkeypatch):
    check = auth_manager.check_password

    def slow_check(who, password):
        matched = check(who, password)
        monkeypatch.setattr(auth_manager, "check_password", check)
        assert change_password(client, user).status_code == 200
        return matched

    monkeypatch.setattr(auth_manager, "check_password", slow_check)

    assert_error(login(client, user), 401, "AUTH_ERROR")
    assert open_sessions(db, user) == 0
    assert login(client, user, password=NEW_PASSWORD).status_code == 200


def test_a_password_change_waits_for_a_login_that_passed_and_then_ends_its_session(client, db, user, monkeypatch):
    start_session = auth_manager.start_session
    answers = []
    changing = threading.Thread(target=lambda: answers.append(change_password(client, user)))

    def start_while_the_password_is_changed(*args, **kwargs):
        monkeypatch.setattr(auth_manager, "start_session", start_session)
        changing.start()
        changing.join(timeout=2)
        assert changing.is_alive()  # waits for the row this login has locked
        return start_session(*args, **kwargs)

    monkeypatch.setattr(auth_manager, "start_session", start_while_the_password_is_changed)
    response = login(client, user)
    changing.join(timeout=20)

    assert response.status_code == 200 and [a.status_code for a in answers] == [200]
    assert open_sessions(db, user) == 0
    assert profile(client, response.json()["access_token"]).status_code == 401
    assert refresh(client, response.json()).status_code == 401


def test_an_access_token_made_after_the_change_for_a_session_from_before_it_is_refused(client, user, monkeypatch):
    create = auth_manager.create_access_token

    def create_late(*args, **kwargs):
        monkeypatch.setattr(auth_manager, "create_access_token", create)
        assert change_password(client, user).status_code == 200
        return create(*args, **kwargs)

    monkeypatch.setattr(auth_manager, "create_access_token", create_late)
    tokens = login(client, user).json()

    assert profile(client, tokens["access_token"]).status_code == 401


def test_a_revoked_token_stays_revoked_when_redis_loses_its_data(client, redis, user):
    account = sign_in(client, user)
    assert change_password(client, account).status_code == 200
    assert profile(client, account.tokens["access_token"]).status_code == 401

    redis.flushdb()

    assert profile(client, account.tokens["access_token"]).status_code == 401


# ── Somebody else's email address ───────────────────────────────────────────

@pytest.mark.parametrize("address", ["victim@example.com", ADMIN_EMAIL])
def test_the_owner_of_an_address_cannot_activate_an_account_a_stranger_made_with_it(
    client, db, smtp_configured, come_from, address
):
    come_from(HOME)
    stranger = register(client, email=address)
    code = smtp_configured[-1]["secret"]
    body = {"email": address, "otp": code}

    come_from(ELSEWHERE)  # the real owner enters the code from the email
    refused = client.post("/api/auth/verify-email", json=body)
    assert_error(refused, 422, "VALIDATION_ERROR")
    other = register(client)
    assert_error(client.post("/api/auth/verify-email", json=body, headers=other.headers), 422, "VALIDATION_ERROR")
    assert client.get("/api/portfolio/summary", headers=stranger.headers).status_code == 403
    assert client.get("/api/backup/list", headers=stranger.headers).status_code == 403


@pytest.mark.parametrize("where, signed_in", [(HOME, False), (ELSEWHERE, True)])
def test_the_person_who_signed_up_can_verify_from_there_or_signed_in(client, smtp_configured, come_from, where, signed_in):
    come_from(HOME)
    account = register(client)
    code = smtp_configured[-1]["secret"]

    come_from(where)
    response = client.post("/api/auth/verify-email", json={"email": account.email, "otp": code},
                           headers=account.headers if signed_in else {})

    assert response.status_code == 200


def test_the_guesses_at_an_accounts_codes_are_limited_over_all_codes_and_places(
    client, db, smtp_configured, come_from, monkeypatch
):
    monkeypatch.setattr(email_verification, "VERIFICATION_ATTEMPTS_PER_ACCOUNT", 2)
    account = register(client)
    code = smtp_configured[-1]["secret"]
    for last in range(2):
        come_from(f"198.51.100.{last}")
        client.post("/api/auth/verify-email", json={"email": account.email, "otp": "x"}, headers=account.headers)

    late = client.post("/api/auth/verify-email", json={"email": account.email, "otp": code}, headers=account.headers)

    assert_error(late, 422, "VALIDATION_ERROR")


def test_many_accounts_together_get_three_codes_an_hour_for_one_new_address(client, db, make_user, smtp_configured):
    answers = []
    for _ in range(5):
        response = client.post("/api/auth/change-email", headers=make_user().headers,
                               json={"new_email": "target@example.com", "current_password": PASSWORD})
        answers.append((response.status_code, response.json()))

    assert answers[0][0] == 200 and answers == [answers[0]] * 5  # nothing tells the caller
    assert [m["to"] for m in smtp_configured].count("target@example.com") == 3
    reasons = [r.error_message for r in db.query(AuditLog).filter(AuditLog.action_type == "email_change_requested")]
    assert sorted(reasons, key=str) == [None] * 3 + ["too_many_codes"] * 2


def test_an_unproven_address_added_to_the_admin_list_gives_no_rights_to_a_live_token(client, db, admin):
    assert client.get("/api/backup/list", headers=admin.headers).status_code == 200
    db.add(EmailVerificationWaiver(user_id=admin.id, reason="registration"))
    db.commit()

    assert_error(client.get("/api/backup/list", headers=admin.headers), 403, "AUTHORIZATION_ERROR")


def test_admin_rights_are_refused_when_the_proof_cannot_be_read(client, admin, monkeypatch):
    monkeypatch.setattr(auth_manager, "email_is_unproven", lambda db, user_id, if_unreadable=False: if_unreadable)

    assert_error(client.get("/api/backup/list", headers=admin.headers), 403, "AUTHORIZATION_ERROR")


def test_an_address_that_now_belongs_to_another_google_account_does_not_open_the_old_one(client, db, make_user, monkeypatch):
    account = make_user(email="desk@example.com", oauth_provider="google", oauth_id="111")
    monkeypatch.setattr(google_auth, "_google_client_id", lambda: "client")
    subject = {"sub": "222"}
    monkeypatch.setattr(google_auth, "_verify_google_token",
                        lambda token, client_id: {"email": account.email, "email_verified": True, **subject})

    assert_error(client.post("/api/auth/google/login", json={"token": "t"}), 401, "AUTH_ERROR")
    assert open_sessions(db, account) == 0

    subject["sub"] = "111"
    assert client.post("/api/auth/google/login", json={"token": "t"}).status_code == 200


# ── Guessing from many addresses ────────────────────────────────────────────

def test_an_ipv6_client_cannot_step_around_a_limit_with_the_addresses_it_owns(client, user, come_from):
    for last in range(10):
        come_from(f"2001:db8:1:2::{last + 1:x}")
        assert login(client, user, password="Wrong-pass1").status_code == 401

    come_from("2001:db8:1:2:ffff::1")
    assert_error(login(client, user), 429, "RATE_LIMITED")
    come_from("2001:db8:1:3::1")
    assert login(client, user).status_code == 200


def test_a_flood_of_guesses_from_everywhere_is_stopped_without_locking_the_owner_out(client, user, come_from, monkeypatch):
    monkeypatch.setattr(auth_api, "MAX_LOGIN_ATTEMPTS_FROM_NEW_NETWORKS", 5)
    come_from(HOME)
    sign_in(client, user)
    for last in range(1, 5):
        come_from(f"203.0.113.{last}")
        assert login(client, user, password="Wrong-pass1").status_code == 401

    come_from(ELSEWHERE)
    assert_error(login(client, user), 429, "RATE_LIMITED")
    come_from(HOME)
    assert login(client, user).status_code == 200


@pytest.mark.parametrize("address, network", [
    ("198.51.100.7", "198.51.100.7"), ("::ffff:198.51.100.7", "198.51.100.7"),
    ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"), ("not an address", "unknown"), (None, "unknown"),
])
def test_what_a_per_address_limit_counts(address, network):
    assert network_of(address) == network


# ── Smaller things ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("password", ["Password123", "Qwerty123", "P@ssw0rd1", "Welcome123"])
def test_a_password_from_every_attackers_list_is_refused(client, user, password):
    response = client.post("/api/auth/register", json={"username": "newcomer", "email": "n@example.com", "password": password})
    assert "too common" in assert_error(response, 422)["message"] + response.text
    assert change_password(client, user, new=password).status_code == 422


def test_what_was_typed_for_an_unknown_account_is_not_logged(client, db):
    client.post("/api/auth/login", json={"username": "MySecretPassw0rd", "password": "x"})

    (entry,) = db.query(AuditLog).filter(AuditLog.action_type == "login").all()
    assert entry.success is False and "MySecretPassw0rd" not in entry.action_description


def test_json_answers_carry_a_content_security_policy(client):
    assert client.get("/health").headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert "content-security-policy" not in client.get("/docs").headers
