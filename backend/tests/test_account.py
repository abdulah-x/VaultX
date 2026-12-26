"""Account data export and account deletion."""
import json
from datetime import datetime, timedelta

import pytest

from database.connection import Base
from database.models import (
    AuditLog, EmailVerificationWaiver, Holding, ImportRun, Trade, Transfer, User, UserSession,
)

from tests.conftest import DEMO_EMAIL
from tests.support import (
    PASSWORD, assert_error, bearer, days_ago, exchange_trade, exchange_transfer, holding, login,
    post_trade, post_transfer, register, sign_in,
)

CSV = (
    "symbol,side,quantity,price,executed_at\n"
    "ETHUSDT,BUY,2,1500.25,{when}\n"
)


def fill_account(client, db, account, marker: str) -> None:
    """Give an account a row in every per-user table. `marker` goes into the notes."""
    post_trade(client, account, "BTCUSDT", "BUY", "0.5", "30000.12345678", days_ago(10), notes=f"{marker} trade")
    imported = client.post(
        "/api/trades/import/csv", headers=account.headers,
        json={"csv": CSV.format(when=days_ago(9).strftime("%Y-%m-%dT%H:%M:%SZ"))},
    )
    assert imported.status_code == 200, imported.text
    post_transfer(client, account, "BTC", "deposit", "0.25", days_ago(8), notes=f"{marker} transfer")
    exchange_transfer(db, account, "ETH", "withdrawal", "1", days_ago(7))


def rows_per_table(db, user_id: int) -> dict:
    counts = {}
    for table in Base.metadata.sorted_tables:
        if "user_id" in table.c and table.name != "users":
            counts[table.name] = db.execute(
                table.select().where(table.c.user_id == user_id)
            ).fetchall().__len__()
    return counts


# ── Export ──────────────────────────────────────────────────────────────────

def export(client, headers):
    return client.get("/api/account/export", headers=headers)


def test_the_export_holds_everything_stored_for_the_account(client, db):
    account = register(client, first_name="Ada")
    fill_account(client, db, account, "mine")

    response = export(client, account.headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["content-disposition"].startswith('attachment; filename="vaultx-export-')
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["export_version"] == 1 and data["skipped"] == []
    assert data["profile"]["username"] == account.username
    assert data["profile"]["email"] == account.email
    assert data["profile"]["first_name"] == "Ada"
    assert data["profile"]["binance_connected"] is False
    # Registered on a server that cannot send email: usable, but ownership unproven.
    assert data["profile"]["is_verified"] is True and data["profile"]["email_ownership_verified"] is False

    tables = data["data"]
    assert set(tables) == {
        "sessions", "email_verification_waivers", "trades", "holdings", "transfers", "import_runs", "audit_log",
    }
    assert data["counts"] == {name: len(rows) for name, rows in tables.items()}
    assert data["counts"]["trades"] == 2 and data["counts"]["transfers"] == 2
    assert data["counts"]["holdings"] == 2  # BTC and ETH; the USDT spent is cash, not a position
    assert data["counts"]["sessions"] == 1 and data["counts"]["import_runs"] == 1

    # Money leaves as exact decimal strings.
    btc = next(t for t in tables["trades"] if t["symbol"] == "BTCUSDT")
    assert btc["quantity"] == "0.50000000" and btc["price"] == "30000.12345678"
    assert btc["quote_quantity"] == "15000.06172839" and btc["notes"] == "mine trade"
    # The asset ids in the rows are explained.
    symbols = {a["id"]: a["symbol"] for a in data["assets"]}
    assert symbols[btc["base_asset_id"]] == "BTC" and symbols[btc["quote_asset_id"]] == "USDT"
    assert {"BTC", "ETH", "USDT"} <= set(symbols.values())
    # The export records its own making.
    assert "account_export" in {row["action_type"] for row in tables["audit_log"]}


def test_the_export_contains_no_credentials(client, db):
    account = register(client)
    fill_account(client, db, account, "mine")
    row = db.query(User).filter(User.id == account.id).one()
    row.encrypted_api_key, row.encrypted_api_secret = "ENCRYPTED-KEY-MARKER", "ENCRYPTED-SECRET-MARKER"
    db.commit()
    session = db.query(UserSession).filter(UserSession.user_id == account.id).one()
    sid, secret = account.tokens["refresh_token"].split(".")

    response = export(client, account.headers)

    text = response.text
    for secret_value in (row.hashed_password, "ENCRYPTED-KEY-MARKER", "ENCRYPTED-SECRET-MARKER",
                         session.refresh_token_hash, session.session_token, sid, secret,
                         account.tokens["access_token"], PASSWORD):
        assert secret_value not in text
    data = response.json()
    assert data["profile"]["binance_connected"] is True  # the fact, not the key
    for field in ("hashed_password", "encrypted_api_key", "encrypted_api_secret"):
        assert field not in data["profile"]
    assert set(data["data"]["sessions"][0]) == {
        "id", "user_id", "rotated_at", "device_info", "ip_address", "last_ip_address", "last_used_at",
        "expires_at", "revoked_at", "revoked_reason", "created_at",
    }


def test_the_export_contains_nobody_elses_rows(client, db):
    mine, theirs = register(client), register(client)
    fill_account(client, db, mine, "mine")
    fill_account(client, db, theirs, "THEIRS")

    response = export(client, mine.headers)

    assert "THEIRS" not in response.text
    assert theirs.email not in response.text and theirs.username not in response.text
    data = response.json()
    for name, rows in data["data"].items():
        assert rows, name
        assert {row["user_id"] for row in rows} == {mine.id}, name


def test_an_empty_account_exports_empty_tables(client, user):
    data = export(client, user.headers).json()

    assert data["counts"]["trades"] == 0 and data["data"]["trades"] == []
    assert data["assets"] == []
    assert data["profile"]["email_ownership_verified"] is True


def test_exports_are_limited_per_account(client, user, other_user):
    for _ in range(5):
        assert export(client, user.headers).status_code == 200

    assert_error(export(client, user.headers), 429, "RATE_LIMITED")
    assert export(client, other_user.headers).status_code == 200


def test_the_demo_account_cannot_be_exported_or_deleted_even_with_a_full_token(client, db, demo_user):
    # Not a guest token: one minted for the demo user itself.
    assert_error(export(client, demo_user.headers), 403, "AUTHORIZATION_ERROR")
    assert_error(
        client.request("DELETE", "/api/account", headers=demo_user.headers, json={"password": PASSWORD}),
        403, "AUTHORIZATION_ERROR",
    )
    assert db.query(User).filter(User.email == DEMO_EMAIL).count() == 1


def test_export_needs_a_token(client):
    assert_error(client.get("/api/account/export"), 401, "AUTH_ERROR")


# ── Deletion ────────────────────────────────────────────────────────────────

def delete_account(client, headers, **body):
    return client.request("DELETE", "/api/account", headers=headers, json=body)


def test_deleting_an_account_removes_its_data_and_nobody_elses(client, db):
    doomed, bystander = register(client), register(client)
    fill_account(client, db, doomed, "doomed")
    fill_account(client, db, bystander, "bystander")
    exchange_trade(db, doomed, "SOLUSDT", "SOL", "USDT", "BUY", "3", "20", days_ago(5))
    bystander_before = rows_per_table(db, bystander.id)
    doomed_before = rows_per_table(db, doomed.id)
    assert all(doomed_before.values()), doomed_before  # there is something to delete in every table
    audit_rows_before = db.query(AuditLog).filter(AuditLog.user_id == doomed.id).count()
    unowned_before = db.query(AuditLog).filter(AuditLog.user_id.is_(None)).count()

    response = delete_account(client, doomed.headers, password=PASSWORD)

    assert response.status_code == 200
    assert response.json() == {"message": "Your account and its data have been deleted.", "deleted": True}
    db.expire_all()
    assert db.query(User).filter(User.id == doomed.id).count() == 0
    for model in (Trade, Holding, Transfer, UserSession, ImportRun, EmailVerificationWaiver):
        assert db.query(model).filter(model.user_id == doomed.id).count() == 0, model.__tablename__
    # The audit trail survives, no longer tied to a user, and records the deletion.
    assert db.query(AuditLog).filter(AuditLog.user_id == doomed.id).count() == 0
    unowned = db.query(AuditLog).filter(AuditLog.user_id.is_(None)).count()
    assert unowned == unowned_before + audit_rows_before + 1  # every old row, plus the deletion itself
    deletion = db.query(AuditLog).filter(AuditLog.action_type == "account_deleted").one()
    assert deletion.user_id is None and deletion.entity_id == doomed.id

    # The other account is exactly as it was, and still works.
    assert rows_per_table(db, bystander.id) == bystander_before
    assert client.get("/api/auth/profile", headers=bystander.headers).status_code == 200
    listed = client.get("/api/trades/manual", headers=bystander.headers).json()["data"]["trades"]
    assert sorted(t["symbol"] for t in listed) == ["BTCUSDT", "ETHUSDT"]


def test_a_deleted_account_cannot_be_used_any_more(client, db):
    account = register(client)
    second_session = sign_in(client, account)
    assert delete_account(client, account.headers, password=PASSWORD).status_code == 200

    for tokens in (account.tokens, second_session.tokens):
        assert_error(client.get("/api/auth/profile", headers=bearer(tokens["access_token"])), 401, "AUTH_ERROR")
        assert_error(
            client.post("/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}), 401, "AUTH_ERROR"
        )
    assert_error(login(client, account), 401, "AUTH_ERROR")
    # Its name and address are free again.
    again = register(client, username=account.username, email=account.email)
    assert again.id != account.id
    assert client.get("/api/trades/manual", headers=again.headers).json()["data"]["trades"] == []


def test_deletion_needs_the_current_password(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(1))

    wrong = delete_account(client, user.headers, password="Wrong-Password-1")
    missing = delete_account(client, user.headers)
    by_email = delete_account(client, user.headers, confirm_email=user.email)

    assert assert_error(wrong, 422, "VALIDATION_ERROR")["message"] == "Current password is incorrect"
    assert_error(missing, 422, "VALIDATION_ERROR")
    # Typing the address is only enough for an account that has no password.
    assert_error(by_email, 422, "VALIDATION_ERROR")
    assert db.query(User).filter(User.id == user.id).count() == 1
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1
    assert client.get("/api/auth/profile", headers=user.headers).status_code == 200


def test_password_guesses_on_deletion_are_limited(client, db, user):
    for _ in range(5):
        assert delete_account(client, user.headers, password="Wrong-Password-1").status_code == 422

    assert_error(delete_account(client, user.headers, password=PASSWORD), 429, "RATE_LIMITED")
    assert db.query(User).filter(User.id == user.id).count() == 1


def test_deletion_needs_a_token(client, user):
    assert_error(client.request("DELETE", "/api/account", json={"password": PASSWORD}), 401, "AUTH_ERROR")


def google_account(client, make_user):
    """An account that signs in with Google, signed in a moment ago."""
    return sign_in(client, make_user(oauth_provider="google", oauth_id="google-subject-1"))


def test_a_google_account_confirms_by_typing_its_address_soon_after_signing_in(client, db, make_user):
    account = google_account(client, make_user)

    assert_error(delete_account(client, account.headers, confirm_email="someone-else@example.com"),
                 422, "VALIDATION_ERROR")
    assert db.query(User).filter(User.id == account.id).count() == 1

    response = delete_account(client, account.headers, confirm_email=f"  {account.email.upper()} ")

    assert response.status_code == 200
    assert db.query(User).filter(User.id == account.id).count() == 0


def test_a_google_account_must_have_signed_in_recently(client, db, make_user):
    account = google_account(client, make_user)
    db.query(UserSession).filter(UserSession.user_id == account.id).update(
        {UserSession.created_at: datetime.utcnow() - timedelta(minutes=16)}
    )
    db.commit()

    response = delete_account(client, account.headers, confirm_email=account.email)

    error = assert_error(response, 403, "AUTHORIZATION_ERROR")
    assert error["details"]["reauthentication_required"] is True
    assert db.query(User).filter(User.id == account.id).count() == 1


def test_a_token_that_belongs_to_no_session_cannot_delete_a_google_account(client, db, make_user):
    account = make_user(oauth_provider="google", oauth_id="google-subject-2")

    assert_error(delete_account(client, account.headers, confirm_email=account.email), 403, "AUTHORIZATION_ERROR")
    assert db.query(User).filter(User.id == account.id).count() == 1


def test_the_address_is_told_when_the_server_can_send_email(client, user, smtp_configured):
    assert delete_account(client, user.headers, password=PASSWORD).status_code == 200

    (notice,) = smtp_configured
    assert notice["to"] == user.email and notice["kind"] == "account-deleted notice"


@pytest.mark.parametrize("table", sorted(
    t.name for t in Base.metadata.sorted_tables if "user_id" in t.c and t.name != "users"
))
def test_every_per_user_table_is_covered_by_export_and_deletion(table):
    # Export and deletion work from the foreign keys to users.id. A per-user
    # table declared without one would silently be left out of both.
    column = Base.metadata.tables[table].c.user_id
    assert any(fk.column.table.name == "users" for fk in column.foreign_keys), table


def test_export_parses_as_json_even_with_awkward_text(client, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(1), notes='quote " backslash \\ ünïcode\nnewline')

    data = json.loads(export(client, user.headers).content)

    assert data["data"]["trades"][0]["notes"] == 'quote " backslash \\ ünïcode\nnewline'
