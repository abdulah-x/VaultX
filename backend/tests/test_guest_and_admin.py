"""Guest (demo) sessions are read-only, and administrator routes are closed to
everybody else."""
import pytest

from database.models import Trade, Transfer, User, UserSession

from tests.support import PASSWORD, assert_error, bearer, days_ago, manual_trade, post_trade


# ── Starting a guest session ────────────────────────────────────────────────

def test_a_guest_session_is_a_short_token_for_the_shared_demo_account(client, db, demo_user):
    response = client.post("/api/auth/guest")

    assert response.status_code == 200
    body = response.json()
    assert body["user"]["id"] == demo_user.id and body["user"]["is_guest"] is True
    assert body["expires_in"] == 3600
    # Cannot be refreshed, and leaves no session row behind.
    assert body["refresh_token"] is None and body["session_id"] is None
    assert db.query(UserSession).count() == 0
    assert response.headers["cache-control"] == "no-store"


def test_no_guest_sessions_without_a_demo_account_or_when_switched_off(client, demo_user, app_settings, db):
    app_settings(guest_mode_enabled=False)
    assert_error(client.post("/api/auth/guest"), 404, "NOT_FOUND")

    app_settings(guest_mode_enabled=True)
    db.query(User).filter(User.id == demo_user.id).update({"is_active": False})
    db.commit()
    assert_error(client.post("/api/auth/guest"), 404, "NOT_FOUND")


def test_guest_mode_is_unavailable_until_the_demo_account_is_seeded(client):
    assert_error(client.post("/api/auth/guest"), 404, "NOT_FOUND")


def test_guest_sessions_are_limited_per_client_address(client, demo_user):
    for _ in range(10):
        assert client.post("/api/auth/guest").status_code == 200

    assert_error(client.post("/api/auth/guest"), 429, "RATE_LIMITED")


# ── What a guest may do ─────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/api/auth/profile",
    "/api/auth/verify-token",
    "/api/portfolio/summary",
    "/api/portfolio/holdings",
    "/api/pnl/comprehensive?days=0",
    "/api/trades/manual",
    "/api/transfers",
    "/api/sync/auto",
])
def test_a_guest_can_read_the_demo_portfolio(client, guest_headers, path):
    assert client.get(path, headers=guest_headers).status_code == 200


WRITES = [
    ("POST", "/api/trades/manual", manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1))),
    ("PUT", "/api/trades/manual/1", {"notes": "x"}),
    ("DELETE", "/api/trades/manual/1", None),
    ("PATCH", "/api/trades/1/notes", {"notes": "x"}),
    ("POST", "/api/trades/import/csv", {"csv": "symbol,side,quantity,price,executed_at\n"}),
    ("POST", "/api/trades/import", {}),
    ("POST", "/api/transfers/manual", {"asset": "BTC", "direction": "deposit", "amount": "1"}),
    ("PUT", "/api/transfers/manual/1", {"notes": "x"}),
    ("DELETE", "/api/transfers/manual/1", None),
    ("POST", "/api/transfers/import", {}),
    ("PUT", "/api/auth/profile", {"first_name": "Mallory"}),
    ("POST", "/api/auth/change-password", {"current_password": PASSWORD, "new_password": "Another-Passw0rd"}),
    ("POST", "/api/auth/change-email", {"new_email": "mallory@example.com", "current_password": PASSWORD}),
    ("POST", "/api/auth/logout-all", None),
    ("DELETE", "/api/auth/sessions/1", None),
    ("DELETE", "/api/account", {"password": PASSWORD}),
    ("PUT", "/api/sync/auto", {"enabled": False}),
    ("POST", "/api/binance/connect", {"api_key": "k" * 64, "api_secret": "s" * 64}),
    ("DELETE", "/api/binance/connection", None),
    ("POST", "/api/portfolio/sync", None),
    ("POST", "/api/orders", {"symbol": "BTCUSDT", "side": "BUY", "type": "MARKET", "quantity": "1"}),
    ("POST", "/api/backup/create", {}),
    ("POST", "/api/binance/emergency-disable", None),
    # Not even a route: the rule is about the method, not about a list of paths.
    ("POST", "/api/a-route-added-next-year", {}),
]


@pytest.mark.parametrize("method,path,body", WRITES, ids=[f"{m} {p}" for m, p, _ in WRITES])
def test_every_write_is_refused_for_a_guest(client, db, demo_user, guest_headers, method, path, body):
    before = db.query(User).filter(User.id == demo_user.id).one()
    snapshot = (before.email, before.hashed_password, before.first_name, before.auto_sync_enabled)

    response = client.request(method, path, json=body, headers=guest_headers)

    assert_error(response, 403, "GUEST_RESTRICTED")
    db.expire_all()
    after = db.query(User).filter(User.id == demo_user.id).one()
    assert (after.email, after.hashed_password, after.first_name, after.auto_sync_enabled) == snapshot
    assert db.query(Trade).count() == 0 and db.query(Transfer).count() == 0


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/advisor/chat"),
    ("GET", "/api/advisor/chat"),
    ("GET", "/api/advisor/anything-else"),
    ("GET", "/api/binance/account"),
    ("GET", "/api/binance/balances"),
    ("GET", "/api/orders/open"),
    ("GET", "/api/orders/history"),
    ("GET", "/api/portfolio/sync/status"),
])
def test_some_surfaces_are_closed_to_guests_whatever_the_method(client, guest_headers, method, path):
    response = client.request(method, path, headers=guest_headers, json={"message": "hi"} if method == "POST" else None)

    assert_error(response, 403, "GUEST_RESTRICTED")


def test_a_guest_cannot_use_the_account_routes(client, guest_headers):
    # Reads, so the method rule does not catch them; they are refused by name.
    assert_error(client.get("/api/auth/sessions", headers=guest_headers), 403, "AUTHORIZATION_ERROR")
    assert_error(client.get("/api/account/export", headers=guest_headers), 403, "AUTHORIZATION_ERROR")


def test_a_guest_can_leave(client, guest_headers):
    response = client.post("/api/auth/logout", headers=guest_headers)

    assert response.status_code == 200
    assert_error(client.get("/api/auth/profile", headers=guest_headers), 401, "AUTH_ERROR")


def test_one_guest_leaving_does_not_end_another_guests_session(client, demo_user):
    first = bearer(client.post("/api/auth/guest").json()["access_token"])
    second = bearer(client.post("/api/auth/guest").json()["access_token"])

    client.post("/api/auth/logout", headers=first)

    assert client.get("/api/auth/profile", headers=second).status_code == 200


def test_the_same_writes_work_for_an_ordinary_account(client, db, user):
    # The refusals above are about the guest token, not about broken routes.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(1))
    updated = client.put("/api/auth/profile", json={"first_name": "Ada"}, headers=user.headers)

    assert updated.status_code == 200 and updated.json()["first_name"] == "Ada"
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1


def test_a_forged_guest_claim_cannot_be_dropped_to_gain_write_access(client, demo_user, guest_headers):
    # The demo account itself has no usable password, so the only tokens for it
    # are guest tokens; a guest cannot mint an unrestricted one by logging in.
    assert_error(
        client.post("/api/auth/login", json={"username": demo_user.username, "password": PASSWORD}),
        401, "AUTH_ERROR",
    )


# ── Administrator routes ────────────────────────────────────────────────────

ADMIN_ROUTES = [
    ("POST", "/api/backup/create", {}),
    ("GET", "/api/backup/list", None),
    ("POST", "/api/backup/verify/some_backup.dump", None),
    ("POST", "/api/backup/restore", {"backup_file": "some_backup.dump", "confirm": True}),
    ("GET", "/api/backup/restores", None),
    ("POST", "/api/backup/restore/x/promote", {"confirm": True}),
    ("POST", "/api/backup/restore/x/rollback", {"confirm": True}),
    ("DELETE", "/api/backup/restore/x", None),
    ("DELETE", "/api/backup/delete/some_backup.dump", None),
    ("POST", "/api/backup/cleanup", {}),
    ("GET", "/api/backup/info", None),
    ("POST", "/api/backup/auto-backup", None),
    ("POST", "/api/binance/emergency-disable", None),
    ("POST", "/api/binance/emergency-enable", None),
]
ADMIN_IDS = [f"{m} {p}" for m, p, _ in ADMIN_ROUTES]


@pytest.mark.parametrize("method,path,body", ADMIN_ROUTES, ids=ADMIN_IDS)
def test_administrator_routes_refuse_an_ordinary_account(client, user, method, path, body):
    response = client.request(method, path, json=body, headers=user.headers)

    # Before the body is even validated: an ordinary account learns nothing
    # about what the route expects.
    error = assert_error(response, 403, "AUTHORIZATION_ERROR")
    assert error["message"] == "Administrator privileges required"


@pytest.mark.parametrize("method,path,body", ADMIN_ROUTES, ids=ADMIN_IDS)
def test_administrator_routes_need_a_token(client, method, path, body):
    assert_error(client.request(method, path, json=body), 401, "AUTH_ERROR")


@pytest.mark.parametrize("method,path", [("GET", "/api/backup/list"), ("GET", "/api/backup/info"),
                                         ("GET", "/api/backup/restores")])
def test_administrator_reads_refuse_a_guest(client, guest_headers, method, path):
    assert_error(client.request(method, path, headers=guest_headers), 403, "AUTHORIZATION_ERROR")


def test_an_unverified_administrator_address_is_not_an_administrator(client, db, admin):
    db.query(User).filter(User.id == admin.id).update({"is_verified": False})
    db.commit()

    assert_error(client.get("/api/backup/list", headers=admin.headers), 403, "AUTHORIZATION_ERROR")


def test_the_administrator_can_flip_the_exchange_kill_switch(client, admin, user):
    disabled = client.post("/api/binance/emergency-disable", headers=admin.headers)
    assert disabled.status_code == 200 and disabled.json()["disabled"] is True

    # Seen by an ordinary account's status call: the switch is server-wide.
    status = client.get("/api/binance/test", headers=user.headers)
    assert status.status_code == 200
    assert status.json()["status"]["emergency_disabled"] is True

    enabled = client.post("/api/binance/emergency-enable", headers=admin.headers)
    assert enabled.status_code == 200 and enabled.json()["disabled"] is False


def test_administrator_status_follows_the_configured_list(client, user, app_settings):
    assert_error(client.get("/api/backup/info", headers=user.headers), 403, "AUTHORIZATION_ERROR")

    app_settings(admin_emails=user.email.upper())

    assert client.get("/api/backup/info", headers=user.headers).status_code == 200
