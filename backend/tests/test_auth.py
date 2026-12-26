"""Registration, login and what an access token is accepted for."""
import base64
import json
from datetime import timedelta

import jwt
import pytest

from core.auth import auth_manager
from core.config import settings
from database.models import EmailVerificationWaiver, User

from tests import conftest, support
from tests.support import PASSWORD, assert_error, bearer, login, register, registration

UNAVAILABLE = "Username or email is unavailable"
BAD_CREDENTIALS = "Invalid username/email or password"


# ── Registration ────────────────────────────────────────────────────────────

def test_register_creates_a_usable_account_with_tokens(client, db):
    response = client.post("/api/auth/register", json=registration(username="alice", email="alice@example.com"))

    assert response.status_code == 201
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 30 * 60
    assert body["user"]["username"] == "alice"
    assert body["user"]["email"] == "alice@example.com"
    assert body["refresh_token"] and body["session_id"]
    # Token-bearing responses must not be stored by a browser or proxy.
    assert response.headers["cache-control"] == "no-store"

    profile = client.get("/api/auth/profile", headers=bearer(body["access_token"]))
    assert profile.status_code == 200
    assert profile.json()["email"] == "alice@example.com"

    row = db.query(User).filter(User.username == "alice").one()
    assert row.hashed_password != PASSWORD and row.hashed_password.startswith("$2")
    assert auth_manager.verify_password(PASSWORD, row.hashed_password)


def test_without_smtp_a_new_account_is_usable_at_once_but_its_address_is_recorded_as_unproven(client, db):
    # REQUIRE_EMAIL_VERIFICATION=auto and no SMTP: nothing could deliver a code.
    account = register(client)

    assert account.tokens["user"]["is_verified"] is True
    # A feature route (needs a verified account) answers.
    assert client.get("/api/portfolio/summary", headers=account.headers).status_code == 200
    waiver = db.get(EmailVerificationWaiver, account.id)
    assert waiver is not None and waiver.reason == "registration"


def test_register_stores_the_email_lower_cased(client, db):
    account = register(client, username="bob", email="Bob.Smith@Example.COM")
    assert account.email == "bob.smith@example.com"
    assert db.get(User, account.id).email == "bob.smith@example.com"


@pytest.mark.parametrize("second", [
    {"username": "carol", "email": "other@example.com"},       # same username
    {"username": "CAROL", "email": "other@example.com"},       # ...in another case
    {"username": "someone", "email": "carol@example.com"},     # same email
    {"username": "someone", "email": "Carol@EXAMPLE.com"},     # ...in another case
])
def test_register_refuses_a_duplicate_username_or_email_whatever_its_case(client, db, second):
    register(client, username="carol", email="carol@example.com")

    response = client.post("/api/auth/register", json=registration(**second))

    # One wording for both collisions: it must not confirm that an address has an account.
    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["message"] == UNAVAILABLE
    assert db.query(User).count() == 1


@pytest.mark.parametrize("password, reason", [
    ("Sh0rt", "at least 8 characters"),
    ("alllowercase1", "uppercase"),
    ("ALLUPPERCASE1", "lowercase"),
    ("NoDigitsHere", "digit"),
    ("Aa1" + "x" * 70, "at most 72 bytes"),
])
def test_register_refuses_a_weak_password(client, db, password, reason):
    response = client.post("/api/auth/register", json=registration(password=password))

    error = assert_error(response, 422, "VALIDATION_ERROR")
    problems = error["details"]["validation_errors"]
    assert [p["field"] for p in problems] == ["body -> password"]
    assert reason in problems[0]["message"]
    assert db.query(User).count() == 0


@pytest.mark.parametrize("username", ["dave@example.com", "d@ve", "ab", "has space", "x" * 51, "..."])
def test_register_refuses_an_invalid_username(client, db, username):
    # `@` matters most: login treats an identifier with `@` as an email, so a
    # username shaped like one could shadow somebody else's sign-in.
    response = client.post("/api/auth/register", json=registration(username=username, email="dave@example.com"))

    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert [p["field"] for p in error["details"]["validation_errors"]] == ["body -> username"]
    assert db.query(User).count() == 0


def test_register_refuses_the_reserved_demo_address_even_before_the_demo_account_exists(client, db, app_settings):
    app_settings(demo_user_email="demo@example.com")

    response = client.post("/api/auth/register", json=registration(email="Demo@example.com"))

    assert assert_error(response, 422, "VALIDATION_ERROR")["message"] == UNAVAILABLE
    assert db.query(User).count() == 0


def test_an_administrator_address_is_never_activated_without_verification(client, db):
    # Admin rights follow the address (ADMIN_EMAILS), so an unverified claim to
    # one must not become a working account just because no email can be sent.
    account = register(client, email=conftest.ADMIN_EMAIL)

    assert account.tokens["user"]["is_verified"] is False
    assert db.get(User, account.id).is_verified is False
    assert_error(client.get("/api/backup/list", headers=account.headers), 403, "AUTHORIZATION_ERROR")
    assert_error(client.get("/api/portfolio/summary", headers=account.headers), 403, "AUTHORIZATION_ERROR")
    # Signing in again does not activate it either.
    assert login(client, account).json()["user"]["is_verified"] is False


def test_register_is_limited_per_client_address(client, db):
    for _ in range(10):
        assert client.post("/api/auth/register", json=registration()).status_code == 201

    response = client.post("/api/auth/register", json=registration())

    assert_error(response, 429, "RATE_LIMITED")
    assert int(response.headers["retry-after"]) > 0
    assert db.query(User).count() == 10


# ── Login ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("identifier", ["erin", "ERIN", "erin@example.com", "Erin@Example.Com", "  erin  "])
def test_login_accepts_username_or_email_in_any_case(client, make_user, identifier):
    account = make_user(username="erin", email="erin@example.com")

    response = login(client, account, identifier=identifier)

    assert response.status_code == 200
    body = response.json()
    assert body["user"]["id"] == account.id
    assert body["refresh_token"] and body["session_id"]
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/api/auth/verify-token", headers=bearer(body["access_token"])).json()["valid"] is True


def test_login_records_the_time_of_the_sign_in(client, db, user):
    assert db.get(User, user.id).last_login is None
    assert login(client, user).status_code == 200
    db.expire_all()
    assert db.get(User, user.id).last_login is not None


def test_wrong_password_and_unknown_account_are_indistinguishable(client, user):
    wrong_password = login(client, user, password="Wrong-Password-1")
    unknown_account = client.post("/api/auth/login", json={"username": "nobody", "password": PASSWORD})

    for response in (wrong_password, unknown_account):
        assert assert_error(response, 401, "AUTH_ERROR")["message"] == BAD_CREDENTIALS
        assert "access_token" not in response.text


def test_login_locks_out_after_ten_wrong_passwords_even_for_the_right_one(client, user):
    for _ in range(10):
        assert_error(login(client, user, password="Wrong-Password-1"), 401, "AUTH_ERROR")

    locked = login(client, user)  # the correct password

    error = assert_error(locked, 429, "RATE_LIMITED")
    assert error["details"]["retry_after"] > 0
    assert 0 < int(locked.headers["retry-after"]) <= 900
    # Guessing by email draws on the same budget as guessing by username.
    assert_error(login(client, user, identifier=user.email), 429, "RATE_LIMITED")


def test_a_lockout_is_per_account_and_does_not_block_others(client, user, other_user):
    for _ in range(11):
        login(client, user, password="Wrong-Password-1")

    assert login(client, other_user).status_code == 200


def test_a_successful_login_clears_the_failed_attempt_count(client, user):
    for _ in range(9):
        assert login(client, user, password="Wrong-Password-1").status_code == 401
    assert login(client, user).status_code == 200

    # Nine more wrong ones are counted from zero again: none of them is a 429.
    for _ in range(9):
        assert login(client, user, password="Wrong-Password-1").status_code == 401
    assert login(client, user).status_code == 200


def test_login_refuses_a_disabled_account(client, make_user):
    account = make_user(is_active=False)

    error = assert_error(login(client, account), 403, "AUTHORIZATION_ERROR")

    assert error["message"] == "Account is disabled"


def test_the_demo_account_cannot_be_signed_into_with_a_password(client, demo_user):
    # A normal token for it would carry no `guest` claim and escape every
    # read-only restriction on the account all visitors share.
    response = login(client, demo_user)

    assert assert_error(response, 401, "AUTH_ERROR")["message"] == BAD_CREDENTIALS


@pytest.mark.parametrize("body", [
    {"username": "", "password": PASSWORD},
    {"username": "x" * 255, "password": PASSWORD},
    {"username": "erin", "password": "p" * 1025},
    {"username": "erin"},
    {},
])
def test_login_validates_its_input(client, body):
    assert_error(client.post("/api/auth/login", json=body), 422, "VALIDATION_ERROR")


# ── What a token is accepted for ────────────────────────────────────────────

def test_requests_without_a_valid_token_are_refused(client, user):
    token = user.headers["Authorization"].split()[1]
    header, payload, signature = token.split(".")
    tampered = ".".join((header, payload, signature[:-2] + ("AA" if not signature.endswith("AA") else "BB")))

    for headers in ({}, {"Authorization": "Bearer not-a-jwt"}, {"Authorization": f"Basic {token}"}, bearer(tampered)):
        assert_error(client.get("/api/auth/profile", headers=headers), 401, "AUTH_ERROR")
        assert_error(client.get("/api/portfolio/summary", headers=headers), 401, "AUTH_ERROR")


def test_a_token_signed_with_another_key_is_refused(client, user):
    forged = jwt.encode(
        {"sub": str(user.id), "type": "access", "iat": 1_700_000_000, "exp": 4_000_000_000},
        "some-other-key-that-is-long-enough-to-look-real", algorithm="HS256",
    )
    assert_error(client.get("/api/auth/profile", headers=bearer(forged)), 401, "AUTH_ERROR")


def test_an_unsigned_token_is_refused(client, user):
    def segment(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    claims = {"sub": str(user.id), "type": "access", "iat": 1_700_000_000, "exp": 4_000_000_000}
    none_token = f"{segment({'alg': 'none', 'typ': 'JWT'})}.{segment(claims)}."

    assert_error(client.get("/api/auth/profile", headers=bearer(none_token)), 401, "AUTH_ERROR")
    assert_error(client.get("/api/portfolio/summary", headers=bearer(none_token)), 401, "AUTH_ERROR")


def test_an_expired_token_is_refused(client, user):
    expired = auth_manager.create_access_token({"sub": str(user.id)}, expires_delta=timedelta(seconds=-5))
    assert_error(client.get("/api/auth/profile", headers=bearer(expired)), 401, "AUTH_ERROR")


def test_a_special_purpose_token_is_not_an_api_credential(client, user):
    reset_like = auth_manager.create_access_token({"sub": str(user.id), "type": "password_reset"})
    assert_error(client.get("/api/auth/profile", headers=bearer(reset_like)), 401, "AUTH_ERROR")


def test_a_token_for_a_user_that_no_longer_exists_is_refused(client, db, user):
    headers = user.headers
    assert client.get("/api/auth/profile", headers=headers).status_code == 200
    db.query(User).filter(User.id == user.id).delete()
    db.commit()

    assert_error(client.get("/api/auth/profile", headers=headers), 401, "AUTH_ERROR")


def test_a_disabled_account_loses_access_with_its_existing_token(client, db, user):
    headers = user.headers
    db.query(User).filter(User.id == user.id).update({"is_active": False})
    db.commit()

    assert_error(client.get("/api/auth/profile", headers=headers), 403, "AUTHORIZATION_ERROR")


def test_the_signing_key_is_the_test_key_not_a_developers(client):
    # Guards the harness: backend/.env must not leak into the test process.
    assert settings.secret_key == conftest._TEST_ENV["SECRET_KEY"]
    assert not settings.gemini_api_key and not settings.smtp_username and not settings.google_client_id


def test_profile_can_be_read_and_updated(client, user):
    response = client.put("/api/auth/profile", headers=user.headers, json={
        "first_name": "  Ada ", "timezone": "Europe/London", "preferred_currency": "eur",
    })

    assert response.status_code == 200
    profile = client.get("/api/auth/profile", headers=user.headers).json()
    assert (profile["first_name"], profile["timezone"], profile["preferred_currency"]) == ("Ada", "Europe/London", "EUR")
    assert_error(
        client.put("/api/auth/profile", headers=user.headers, json={"timezone": "Mars/Olympus"}),
        422, "VALIDATION_ERROR",
    )
