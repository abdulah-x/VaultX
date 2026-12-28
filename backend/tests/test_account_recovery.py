"""Password reset, email verification, changing the email address, and the
one-time-code store they rest on.

Nothing here sends email. `smtp_configured` makes the server believe it can
(which is what turns address verification on) and `outbox` captures what it
would have sent.
"""
from urllib.parse import parse_qs, urlparse

import pytest

from core import one_time_codes
from database.models import AuditLog, EmailVerificationWaiver, User

from tests.conftest import ADMIN_EMAIL
from tests.support import (
    NEW_PASSWORD, PASSWORD, assert_error, bearer, login, register, sign_in,
)

INVALID_LINK = "This password reset link is invalid or has expired. Please request a new one."
INVALID_CODE = "Invalid or expired verification code. If the code is right, sign in on this device and enter it again."
INVALID_CONFIRMATION = "Invalid or expired confirmation code"
EMAIL_UNAVAILABLE = "Email address is unavailable"


def cooldowns_elapse(redis) -> None:
    """A minute passes: "one code per minute" cooldowns are over."""
    for key in redis.scan_iter("cooldown:*"):
        redis.delete(key)


def mail_to(outbox, address, kind=None):
    return [m for m in outbox if m["to"] == address and (kind is None or m["kind"] == kind)]


# ── Password reset ──────────────────────────────────────────────────────────

def forgot(client, email):
    return client.post("/api/auth/forgot-password", json={"email": email})


def reset(client, token, new_password=NEW_PASSWORD):
    return client.post("/api/auth/reset-password", json={"token": token, "new_password": new_password})


def reset_token_for(client, outbox, account) -> str:
    """Ask for a reset link and read the token out of the captured email."""
    before = len(outbox)
    assert forgot(client, account.email).status_code == 200
    (message,) = outbox[before:]
    assert message["to"] == account.email and message["kind"] == "password reset link"
    link = urlparse(message["secret"])
    assert link.path == "/reset-password"
    return parse_qs(link.query)["token"][0]


def test_forgot_password_says_so_when_the_server_cannot_send_email(client, user, outbox):
    known = forgot(client, user.email)
    unknown = forgot(client, "nobody@example.com")

    # Decided from configuration alone, so it is the same for every address.
    assert_error(known, 503, "SERVICE_UNAVAILABLE")
    assert known.json()["error"]["message"] == unknown.json()["error"]["message"]
    assert outbox == []


def test_forgot_password_answers_the_same_whether_or_not_the_address_has_an_account(
    client, user, smtp_configured
):
    known = forgot(client, user.email.upper())
    unknown = forgot(client, "nobody@example.com")

    assert known.status_code == unknown.status_code == 200
    assert known.json()["message"] == unknown.json()["message"]
    assert [m["to"] for m in smtp_configured] == [user.email]


def test_a_reset_link_sets_the_password_and_ends_every_session(client, user, smtp_configured):
    session = sign_in(client, user).tokens
    token = reset_token_for(client, smtp_configured, user)

    response = reset(client, token)

    assert response.status_code == 200
    assert_error(login(client, user), 401, "AUTH_ERROR")  # the old password
    assert login(client, user, password=NEW_PASSWORD).status_code == 200
    assert client.get("/api/auth/profile", headers=bearer(session["access_token"])).status_code == 401
    assert_error(
        client.post("/api/auth/refresh", json={"refresh_token": session["refresh_token"]}), 401, "AUTH_ERROR"
    )


def test_a_reset_link_works_once(client, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)
    assert reset(client, token).status_code == 200

    again = reset(client, token, "Another-Passw0rd")

    assert assert_error(again, 401, "AUTH_ERROR")["message"] == INVALID_LINK
    assert login(client, user, password=NEW_PASSWORD).status_code == 200


def test_using_one_reset_link_retires_the_others(client, user, smtp_configured):
    first = reset_token_for(client, smtp_configured, user)
    second = reset_token_for(client, smtp_configured, user)
    assert first != second
    assert reset(client, second).status_code == 200

    assert assert_error(reset(client, first, "Another-Passw0rd"), 401, "AUTH_ERROR")["message"] == INVALID_LINK


def test_changing_the_password_retires_an_outstanding_reset_link(client, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)
    changed = client.post(
        "/api/auth/change-password", headers=sign_in(client, user).headers,
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert changed.status_code == 200

    assert_error(reset(client, token, "Another-Passw0rd"), 401, "AUTH_ERROR")
    assert login(client, user, password=NEW_PASSWORD).status_code == 200


def test_a_reset_link_must_be_a_reset_token(client, user):
    access_token = sign_in(client, user).tokens["access_token"]

    for token in (access_token, "garbage", "a.b.c"):
        assert assert_error(reset(client, token), 401, "AUTH_ERROR")["message"] == INVALID_LINK
    assert login(client, user).status_code == 200


def test_a_reset_link_does_not_bypass_the_password_policy(client, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)

    assert_error(reset(client, token, "weak"), 422, "VALIDATION_ERROR")

    # Refused before the token was looked at, so the link is still good.
    assert reset(client, token).status_code == 200


def test_no_reset_link_for_the_demo_account_or_a_disabled_account(
    client, db, user, make_user, smtp_configured, app_settings
):
    app_settings(demo_user_email="shared-demo@example.com")
    make_user(email="shared-demo@example.com")
    db.query(User).filter(User.id == user.id).update({"is_active": False})
    db.commit()

    assert forgot(client, "shared-demo@example.com").status_code == 200
    assert forgot(client, user.email).status_code == 200

    assert smtp_configured == []


def test_a_reset_link_stops_working_when_the_account_is_disabled(client, db, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)
    db.query(User).filter(User.id == user.id).update({"is_active": False})
    db.commit()

    assert assert_error(reset(client, token), 401, "AUTH_ERROR")["message"] == INVALID_LINK


def test_at_most_three_reset_emails_per_address_per_hour(client, user, smtp_configured):
    responses = [forgot(client, user.email) for _ in range(5)]

    # The answer never changes, so the limit cannot be used to probe addresses.
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["message"] for r in responses}) == 1
    assert len(smtp_configured) == 3


def test_reset_attempts_are_limited_per_client_address(client):
    for _ in range(20):
        assert reset(client, "garbage").status_code == 401

    assert_error(reset(client, "garbage"), 429, "RATE_LIMITED")


def test_requesting_a_reset_is_audited_without_the_token(client, db, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)

    rows = db.query(AuditLog).filter(AuditLog.action_type == "password_reset_requested").all()

    assert [row.user_id for row in rows] == [user.id]
    assert rows[0].success is True
    assert token not in (rows[0].action_description or "")


# ── Email verification ──────────────────────────────────────────────────────

def verify(client, account, code, email=None):
    """Enter a code while signed in as `account`."""
    return client.post("/api/auth/verify-email", json={"email": email or account.email, "otp": code}, headers=account.headers)


def register_unverified(client, outbox):
    """Sign up on a server that verifies addresses; returns (account, emailed code)."""
    account = register(client)
    (message,) = mail_to(outbox, account.email, "verification code")
    assert len(message["secret"]) == 6 and message["secret"].isdigit()
    return account, message["secret"]


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


def test_a_new_account_must_verify_its_address_when_the_server_can_send_email(client, db, smtp_configured):
    account, code = register_unverified(client, smtp_configured)

    assert account.tokens["user"]["is_verified"] is False
    assert db.query(EmailVerificationWaiver).count() == 0
    # Locked out of features, but able to see who it is and to sign out.
    assert_error(client.get("/api/portfolio/summary", headers=account.headers), 403, "AUTHORIZATION_ERROR")
    assert_error(client.get("/api/trades/manual", headers=account.headers), 403, "AUTHORIZATION_ERROR")
    profile = client.get("/api/auth/profile", headers=account.headers)
    assert profile.status_code == 200 and profile.json()["is_verified"] is False

    response = verify(client, account, f" {code} ", email=account.email.upper())

    assert response.status_code == 200 and response.json()["verified"] is True
    assert client.get("/api/portfolio/summary", headers=account.headers).status_code == 200
    assert client.get("/api/auth/profile", headers=account.headers).json()["is_verified"] is True


def test_a_verification_code_works_once_and_failures_all_read_the_same(client, smtp_configured, user):
    account, code = register_unverified(client, smtp_configured)

    refused = [
        verify(client, account, wrong(code)),      # wrong code
        verify(client, account, code, email="nobody@example.com"),      # no such account
        verify(client, account, code, email=user.email),                # already verified account
    ]
    assert verify(client, account, code).status_code == 200
    refused.append(verify(client, account, code))  # used

    for response in refused:
        assert assert_error(response, 422, "VALIDATION_ERROR")["message"] == INVALID_CODE


def test_a_verification_code_is_gone_after_three_wrong_guesses(client, smtp_configured):
    account, code = register_unverified(client, smtp_configured)
    for _ in range(3):
        assert verify(client, account, wrong(code)).status_code == 422

    assert_error(verify(client, account, code), 422, "VALIDATION_ERROR")

    assert one_time_codes.peek("verify_email", account.email) is None
    assert_error(client.get("/api/portfolio/summary", headers=account.headers), 403, "AUTHORIZATION_ERROR")


def test_verification_guesses_are_limited_per_client_address(client, smtp_configured):
    account, code = register_unverified(client, smtp_configured)
    for _ in range(10):
        assert verify(client, account, "123456", email="nobody@example.com").status_code == 422

    assert_error(verify(client, account, code), 429, "RATE_LIMITED")


def test_resend_replaces_the_code_but_not_more_than_once_a_minute(client, redis, smtp_configured):
    account, first = register_unverified(client, smtp_configured)

    too_soon = client.post("/api/auth/resend-verification", headers=account.headers)
    assert_error(too_soon, 429, "RATE_LIMITED")
    assert 0 < int(too_soon.headers["retry-after"]) <= 60

    cooldowns_elapse(redis)
    assert client.post("/api/auth/resend-verification", headers=account.headers).status_code == 200

    codes = [m["secret"] for m in mail_to(smtp_configured, account.email, "verification code")]
    assert len(codes) == 2
    live = one_time_codes.peek("verify_email", account.email)
    assert live["code"] == codes[1]
    if first != codes[1]:
        assert verify(client, account, first).status_code == 422
    assert verify(client, account, codes[1]).status_code == 200


def test_send_verification_never_says_whether_an_address_is_registered(client, redis, smtp_configured, user):
    account, _ = register_unverified(client, smtp_configured)
    cooldowns_elapse(redis)
    smtp_configured.clear()

    answers = [
        client.post("/api/auth/send-verification", json={"email": email})
        for email in (account.email, user.email, "nobody@example.com")
    ]

    assert {a.status_code for a in answers} == {200}
    assert len({a.json()["message"] for a in answers}) == 1
    # Only the unverified account was actually sent a code.
    assert [m["to"] for m in smtp_configured] == [account.email]


def test_send_verification_is_limited_per_client_address(client, smtp_configured):
    for _ in range(5):
        assert client.post("/api/auth/send-verification", json={"email": "nobody@example.com"}).status_code == 200

    assert_error(
        client.post("/api/auth/send-verification", json={"email": "nobody@example.com"}), 429, "RATE_LIMITED"
    )


def test_without_email_the_verification_routes_say_it_is_not_required(client, user, outbox):
    sent = client.post("/api/auth/send-verification", json={"email": user.email})
    resent = client.post("/api/auth/resend-verification", headers=user.headers)

    assert sent.status_code == 200
    assert sent.json()["verification_required"] is False and sent.json()["email_sent"] is False
    assert resent.json()["already_verified"] is True
    assert outbox == []


def test_an_administrator_address_is_never_activated_without_proof(client, db, outbox):
    # No SMTP: ordinary accounts are waved through, an admin address is not,
    # or anyone could register it and become an administrator.
    account = register(client, email=ADMIN_EMAIL)

    assert account.tokens["user"]["is_verified"] is False
    assert_error(client.get("/api/backup/list", headers=account.headers), 403, "AUTHORIZATION_ERROR")
    assert_error(client.post("/api/auth/resend-verification", headers=account.headers), 503, "SERVICE_UNAVAILABLE")
    assert db.query(User).filter(User.id == account.id).one().is_verified is False


# ── Changing the email address ──────────────────────────────────────────────

def change_email(client, headers, new_email, password=PASSWORD):
    return client.post(
        "/api/auth/change-email", headers=headers, json={"new_email": new_email, "current_password": password}
    )


def confirm_change(client, headers, code):
    return client.post("/api/auth/confirm-email-change", headers=headers, json={"code": code})


def email_of(db, account) -> str:
    db.expire_all()
    return db.query(User).filter(User.id == account.id).one().email


def test_without_email_the_address_changes_at_once_and_is_recorded_as_unproven(client, db, user, outbox):
    response = change_email(client, user.headers, "New.Address@Example.com")

    assert response.status_code == 200
    assert response.json() == {
        "message": "Email address updated", "email": "new.address@example.com",
        "changed": True, "verification_required": False,
    }
    assert email_of(db, user) == "new.address@example.com"
    waiver = db.query(EmailVerificationWaiver).filter(EmailVerificationWaiver.user_id == user.id).one()
    assert waiver.reason == "email_change"
    assert login(client, user, identifier="new.address@example.com").status_code == 200
    assert_error(login(client, user, identifier=user.email), 401, "AUTH_ERROR")
    assert outbox == []


def test_changing_the_email_needs_the_current_password(client, db, user):
    response = change_email(client, user.headers, "new@example.com", password="Wrong-Password-1")

    assert assert_error(response, 422, "VALIDATION_ERROR")["message"] == "Current password is incorrect"
    assert email_of(db, user) == user.email


@pytest.mark.parametrize("case", ["taken", "taken in another case", "administrator", "own"])
def test_addresses_an_account_may_not_move_to(client, db, user, other_user, case):
    target = {
        "taken": other_user.email,
        "taken in another case": other_user.email.upper(),
        "administrator": ADMIN_EMAIL,
        "own": user.email,
    }[case]

    response = change_email(client, user.headers, target)

    error = assert_error(response, 422, "VALIDATION_ERROR")
    if case != "own":
        assert error["message"] == EMAIL_UNAVAILABLE
    assert email_of(db, user) == user.email
    assert email_of(db, other_user) == other_user.email


def test_with_email_the_new_address_must_be_confirmed_with_the_code_sent_to_it(client, db, user, smtp_configured):
    headers = sign_in(client, user).headers

    response = change_email(client, headers, "new@example.com")

    assert response.status_code == 200
    body = response.json()
    assert body["changed"] is False and body["verification_required"] is True and body["expires_in"] == 600
    assert "new@example.com" not in response.text
    assert email_of(db, user) == user.email  # nothing has changed yet
    (message,) = smtp_configured
    assert message["to"] == "new@example.com" and message["kind"] == "email-change code"
    pending = one_time_codes.peek("email_change", user.id)
    assert pending["code"] == message["secret"] and pending["data"] == {"new_email": "new@example.com"}

    wrong_code = confirm_change(client, headers, wrong(message["secret"]))
    assert assert_error(wrong_code, 422, "VALIDATION_ERROR")["message"] == INVALID_CONFIRMATION
    assert email_of(db, user) == user.email

    confirmed = confirm_change(client, headers, message["secret"])

    assert confirmed.status_code == 200
    assert confirmed.json() == {
        "message": "Email address updated", "email": "new@example.com", "changed": True, "is_verified": True,
    }
    assert email_of(db, user) == "new@example.com"
    # The address being left is told, without being given the new one in full.
    (notice,) = mail_to(smtp_configured, user.email, "email-change notice")
    assert notice["secret"] == "(no secret)"
    # The code is spent.
    assert_error(confirm_change(client, headers, message["secret"]), 422, "VALIDATION_ERROR")


def test_a_confirmation_code_belongs_to_the_account_that_asked(client, db, user, other_user, smtp_configured):
    change_email(client, user.headers, "new@example.com")
    code = smtp_configured[0]["secret"]

    stolen = confirm_change(client, other_user.headers, code)

    assert assert_error(stolen, 422, "VALIDATION_ERROR")["message"] == INVALID_CONFIRMATION
    assert email_of(db, other_user) == other_user.email
    assert confirm_change(client, user.headers, code).status_code == 200


def test_a_taken_address_gets_the_same_answer_and_no_code(client, db, user, other_user, smtp_configured):
    free = change_email(client, user.headers, "free@example.com")
    taken = change_email(client, other_user.headers, user.email)

    assert free.status_code == taken.status_code == 200
    assert free.json() == taken.json()
    assert [m["to"] for m in smtp_configured] == ["free@example.com"]
    assert one_time_codes.peek("email_change", other_user.id) is None


def test_the_address_is_checked_again_when_the_change_is_confirmed(client, db, user, make_user, smtp_configured):
    change_email(client, user.headers, "wanted@example.com")
    code = smtp_configured[0]["secret"]
    make_user(email="wanted@example.com")  # somebody registers it in the meantime

    response = confirm_change(client, user.headers, code)

    assert assert_error(response, 422, "VALIDATION_ERROR")["message"] == EMAIL_UNAVAILABLE
    assert email_of(db, user) == user.email


def test_a_newer_change_request_replaces_the_pending_one(client, db, redis, user, smtp_configured):
    change_email(client, user.headers, "first@example.com")
    assert_error(change_email(client, user.headers, "second@example.com"), 429, "RATE_LIMITED")  # one a minute
    cooldowns_elapse(redis)
    assert change_email(client, user.headers, "second@example.com").status_code == 200
    first, second = (m["secret"] for m in smtp_configured)

    if first != second:
        assert_error(confirm_change(client, user.headers, first), 422, "VALIDATION_ERROR")
    assert confirm_change(client, user.headers, second).status_code == 200

    assert email_of(db, user) == "second@example.com"


def test_a_reset_link_mailed_to_the_old_address_dies_with_the_change(client, db, user, smtp_configured):
    token = reset_token_for(client, smtp_configured, user)
    change_email(client, user.headers, "new@example.com")
    code = mail_to(smtp_configured, "new@example.com")[0]["secret"]
    assert confirm_change(client, user.headers, code).status_code == 200

    assert assert_error(reset(client, token), 401, "AUTH_ERROR")["message"] == INVALID_LINK
    assert login(client, user, identifier="new@example.com").status_code == 200


def test_email_change_requests_are_limited_per_account(client, redis, user, smtp_configured):
    for n in range(5):
        cooldowns_elapse(redis)
        assert change_email(client, user.headers, f"address{n}@example.com").status_code == 200
    cooldowns_elapse(redis)

    assert_error(change_email(client, user.headers, "address9@example.com"), 429, "RATE_LIMITED")
    assert len(smtp_configured) == 5


# ── The one-time-code store ─────────────────────────────────────────────────

HOME, ELSEWHERE = "198.51.100.7", "203.0.113.9"


def test_a_code_is_redeemed_once_and_returns_what_was_stored_with_it(redis):
    assert one_time_codes.issue("email_change", 42, "123456", 600, data={"new_email": "x@example.com"})
    key = "otc:email_change:42"
    assert 0 < redis.ttl(key) <= 600

    assert one_time_codes.redeem("email_change", 42, "123456") == (True, {"new_email": "x@example.com"})
    assert one_time_codes.redeem("email_change", 42, "123456") == (False, None)
    assert one_time_codes.peek("email_change", 42) is None


def test_a_code_is_only_good_for_its_own_purpose_and_subject():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600)

    assert one_time_codes.redeem("email_change", "a@example.com", "123456") == (False, None)
    assert one_time_codes.redeem("verify_email", "b@example.com", "123456") == (False, None)
    assert one_time_codes.redeem("verify_email", "a@example.com", "123456")[0] is True


def test_the_requester_gets_three_guesses_then_the_code_is_deleted():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    for _ in range(3):
        assert one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=HOME) == (False, None)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=HOME) == (False, None)
    assert one_time_codes.peek("verify_email", "a@example.com") is None


def test_the_third_guess_is_still_compared():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    for _ in range(2):
        one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=HOME)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=HOME)[0] is True


def test_wrong_guesses_from_elsewhere_cannot_burn_the_requesters_code():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)

    for _ in range(25):
        assert one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=ELSEWHERE) == (False, None)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=HOME)[0] is True


def test_guesses_from_elsewhere_stop_being_compared_after_six():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    for _ in range(6):
        one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=ELSEWHERE)

    # The seventh is right, and is refused without being looked at.
    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=ELSEWHERE) == (False, None)
    assert one_time_codes.peek("verify_email", "a@example.com") is not None


def test_the_right_code_from_elsewhere_works_while_the_allowance_lasts():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=ELSEWHERE)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=ELSEWHERE)[0] is True


def test_an_unknown_origin_is_treated_as_the_requester():
    # No address to compare on either side: the strict three-guess rule applies.
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    for _ in range(3):
        one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=None)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=HOME) == (False, None)


def test_a_new_code_starts_with_a_full_set_of_guesses():
    one_time_codes.issue("verify_email", "a@example.com", "123456", 600, requester_ip=HOME)
    for _ in range(3):
        one_time_codes.redeem("verify_email", "a@example.com", "000000", client_ip=HOME)
    one_time_codes.issue("verify_email", "a@example.com", "654321", 600, requester_ip=HOME)

    assert one_time_codes.redeem("verify_email", "a@example.com", "123456", client_ip=HOME) == (False, None)
    assert one_time_codes.redeem("verify_email", "a@example.com", "654321", client_ip=HOME)[0] is True


def test_discard_forgets_a_pending_code():
    one_time_codes.issue("email_change", 7, "123456", 600, data={"new_email": "x@example.com"})

    one_time_codes.discard("email_change", 7)

    assert one_time_codes.redeem("email_change", 7, "123456") == (False, None)

