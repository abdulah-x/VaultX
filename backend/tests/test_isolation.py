"""One account can never read or change another's data.

Alice and Bob each keep a small ledger built from values that occur nowhere
else (an asset only Alice trades, prices and notes only she uses). Whatever Bob
asks for, none of those values may come back, and nothing of hers may change.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

import main as app_main
from core import cache
from database.models import Holding, Trade, Transfer, UserSession

from tests.fake_binance import FakeBinance
from tests.support import (
    assert_error, assert_money, days_ago, manual_trade, manual_transfer, post_trade, post_transfer, set_price,
    sign_in,
)

# Everything that identifies Alice's data. AAA is an asset only she trades;
# 1234.56 is her buy price, 2469.12 her remaining cost (2 x 1234.56), 765.44 her
# realized gain (1 x (2000 - 1234.56)), 4000 her position's value (2 x 2000), and
# her sale left her 2000 USDT of cash, so her portfolio is worth 6000. The
# figures all carry decimals so that none can turn up by chance in a timestamp,
# a request id or a row id.
ALICE_MARKERS = ("alice_marker", "AAA", "1234.56", "2469.12", "765.44", "alpha-private-note", "alpha-tx-id")


@pytest.fixture
def alice(client, db, make_user):
    account = sign_in(client, make_user(username="alice_marker", email="alice_marker@example.com"))
    buy = post_trade(client, account, "AAAUSDT", "BUY", "3", "1234.56", days_ago(9), notes="alpha-private-note")
    sell = post_trade(client, account, "AAAUSDT", "SELL", "1", "2000", days_ago(4))
    # Still pending, so it is a record only: a completed deposit would be part
    # of the position and change the figures above (tests/test_transfers_cost_basis.py).
    transfer = post_transfer(
        client, account, "AAA", "deposit", "3", days_ago(10), tx_id="alpha-tx-id", notes="alpha-private-note",
        status="pending",
    )
    set_price(db, "AAA", "2000")
    return SimpleNamespace(
        account=account, id=account.id, headers=account.headers, buy=buy["trade"]["id"], sell=sell["trade"]["id"],
        transfer=transfer["id"], session=account.tokens["session_id"],
    )


@pytest.fixture
def bob(client, db, make_user):
    account = sign_in(client, make_user(username="bob", email="bob@example.com"))
    buy = post_trade(client, account, "BBBUSDT", "BUY", "7", "11", days_ago(8))
    transfer = post_transfer(client, account, "BBB", "deposit", "7", days_ago(8), status="pending")
    set_price(db, "BBB", "13")
    return SimpleNamespace(
        account=account, id=account.id, headers=account.headers, buy=buy["trade"]["id"],
        transfer=transfer["id"], session=account.tokens["session_id"],
    )


def snapshot(db, owner) -> dict:
    """Everything stored for an account, to compare before and after."""
    db.expire_all()
    return {
        "trades": sorted(
            (t.id, t.symbol, t.side, t.quantity, t.price, t.notes, t.realized_pnl_usd)
            for t in db.query(Trade).filter(Trade.user_id == owner.id)
        ),
        "transfers": sorted(
            (t.id, t.direction, t.amount, t.tx_id, t.notes) for t in db.query(Transfer).filter(Transfer.user_id == owner.id)
        ),
        "holdings": sorted(
            (h.asset.symbol, h.total_quantity, h.total_cost_usd, h.realized_pnl_usd)
            for h in db.query(Holding).filter(Holding.user_id == owner.id)
        ),
        "sessions": sorted(
            (str(s.id), s.revoked_at) for s in db.query(UserSession).filter(UserSession.user_id == owner.id)
        ),
    }


def leaks(response) -> list:
    return [marker for marker in ALICE_MARKERS if marker in response.text]


# ── Reading ─────────────────────────────────────────────────────────────────

# Routes that would call an outside service (refused by the test network
# guard) or are not about account data at all.
_NOT_SWEPT = (
    "/api/market", "/api/advisor", "/api/prices", "/api/auth/google", "/api/binance/", "/api/backup",
    "/api/orders", "/docs", "/redoc", "/openapi.json",
)


def static_get_routes() -> list:
    paths = set()
    for route in app_main.app.routes:
        methods = getattr(route, "methods", None) or ()
        path = getattr(route, "path", "")
        if "GET" in methods and "{" not in path and not path.startswith(_NOT_SWEPT):
            paths.add(path)
    return sorted(paths)


def test_the_sweep_covers_the_account_routes():
    paths = static_get_routes()

    for expected in ("/api/trades", "/api/trades/manual", "/api/transfers", "/api/portfolio/summary",
                     "/api/portfolio/holdings", "/api/pnl", "/api/pnl/comprehensive", "/api/overview",
                     "/api/account/export", "/api/export/transactions", "/api/export/tax", "/api/auth/sessions",
                     "/api/auth/profile", "/api/sync/auto", "/api/trades/stats", "/api/trades/fees"):
        assert expected in paths
    assert len(paths) > 30


@pytest.mark.parametrize("caller", ["bob", "guest", "anonymous"])
def test_no_read_route_shows_anything_of_alices(client, alice, bob, demo_user, caller):
    if caller == "guest":
        response = client.post("/api/auth/guest")
        headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    else:
        headers = bob.headers if caller == "bob" else {}

    answered = 0
    for path in static_get_routes():
        response = client.get(path, headers=headers)

        assert response.status_code < 500, f"{path}: {response.status_code} {response.text[:300]}"
        assert leaks(response) == [], f"{path} shows {caller} Alice's {leaks(response)}"
        answered += response.status_code == 200
    if caller == "bob":
        assert answered > 25  # the sweep really read data, it was not just refused everywhere

    # The check has teeth: the same routes do show Alice her own data.
    own = client.get("/api/trades", headers=alice.headers)
    assert {"AAA", "1234.56", "alpha-private-note"} <= set(leaks(own))


def test_alices_trades_and_assets_cannot_be_fetched_by_id_or_symbol(client, alice, bob):
    by_id = client.get(f"/api/trades/{alice.buy}", headers=bob.headers)
    never_existed = client.get("/api/trades/987654", headers=bob.headers)

    assert_error(by_id, 404, "NOT_FOUND")
    assert_error(never_existed, 404, "NOT_FOUND")
    # ... and the two answers differ only in the id: no hint that hers exists.
    assert by_id.json()["error"]["message"].replace(str(alice.buy), "N") == \
        never_existed.json()["error"]["message"].replace("987654", "N")

    private = ("1234.56", "2469.12", "765.44", "alpha-private-note", "alpha-tx-id", "alice_marker")
    for path in (
        "/api/trades/AAAUSDT", "/api/trades/AAA", "/api/pnl/AAA", "/api/pnl/AAAUSDT",
        "/api/trades?symbol=AAA", "/api/trades?symbol=AAAUSDT", "/api/trades/manual?symbol=AAAUSDT",
        "/api/transfers?asset=AAA", "/api/trades/stats?symbol=AAA", "/api/trades/analysis?symbol=AAAUSDT",
        "/api/pnl/realized?days=30&symbol=AAA", "/api/pnl/comprehensive?days=0&symbol=AAA",
    ):
        response = client.get(path, headers=bob.headers)

        assert response.status_code < 500, f"{path}: {response.text[:300]}"
        assert [marker for marker in private if marker in response.text] == [], path
    assert client.get("/api/trades?symbol=AAA", headers=bob.headers).json()["data"]["trades"] == []
    assert client.get("/api/transfers?asset=AAA", headers=bob.headers).json()["data"]["transfers"] == []


def test_each_account_sees_exactly_its_own_ledger(client, alice, bob):
    def view(who):
        trades = client.get("/api/trades", headers=who.headers).json()["data"]["trades"]
        manual = client.get("/api/trades/manual", headers=who.headers).json()["data"]["trades"]
        transfers = client.get("/api/transfers", headers=who.headers).json()["data"]["transfers"]
        held = client.get("/api/portfolio/holdings", headers=who.headers).json()["holdings"]
        pnl = client.get("/api/pnl", headers=who.headers).json()
        return SimpleNamespace(
            trades={t["id"] for t in trades}, manual={t["id"] for t in manual},
            transfers={t["id"] for t in transfers}, assets={h["asset_symbol"] for h in held},
            pnl_assets={a["symbol"] for a in pnl["assets"]}, summary=pnl["summary"],
        )

    hers, his = view(alice), view(bob)

    assert hers.trades == hers.manual == {alice.buy, alice.sell} and hers.transfers == {alice.transfer}
    assert his.trades == his.manual == {bob.buy} and his.transfers == {bob.transfer}
    # Her sale brought in 2000 USDT, which she holds as cash; he only bought.
    assert hers.assets == hers.pnl_assets == {"AAA", "USDT"} and his.assets == his.pnl_assets == {"BBB"}
    assert_money(hers.summary["total_portfolio_value"], "6000")   # 2 AAA at 2000 + 2000 USDT
    assert_money(hers.summary["total_realized_pnl"], "765.44")
    assert_money(his.summary["total_portfolio_value"], "91")      # 7 BBB at 13
    assert_money(his.summary["total_realized_pnl"], "0")


def test_exports_contain_only_the_callers_own_records(client, alice, bob):
    for path in ("/api/account/export", "/api/export/transactions?format=csv", "/api/export/tax?format=csv"):
        his = client.get(path, headers=bob.headers)
        hers = client.get(path, headers=alice.headers)

        assert his.status_code == 200 and hers.status_code == 200, path
        assert leaks(his) == [], f"{path} gave Bob Alice's {leaks(his)}"
        assert "BBB" in his.text and "AAA" in hers.text and "BBB" not in hers.text, path

    pdf = client.get("/api/export/transactions?format=pdf", headers=bob.headers)
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")


# ── Writing ─────────────────────────────────────────────────────────────────

def test_bob_cannot_change_or_delete_alices_trades(client, db, alice, bob):
    before = snapshot(db, alice)
    body = manual_trade("AAAUSDT", "BUY", "999", "1", days_ago(9), notes="bob was here")

    attempts = [
        client.put(f"/api/trades/manual/{alice.buy}", json=body, headers=bob.headers),
        client.delete(f"/api/trades/manual/{alice.buy}", headers=bob.headers),
        client.delete(f"/api/trades/manual/{alice.sell}", headers=bob.headers),
        client.put(f"/api/trades/{alice.buy}/notes", json={"notes": "bob was here"}, headers=bob.headers),
        client.patch(f"/api/trades/{alice.buy}/notes", json={"notes": "bob was here"}, headers=bob.headers),
    ]

    for response in attempts:
        assert_error(response, 404, "NOT_FOUND")
        assert leaks(response) == []
    assert snapshot(db, alice) == before
    assert db.query(Trade).filter(Trade.user_id == bob.id).count() == 1  # and nothing was created for Bob either


def test_bob_cannot_change_or_delete_alices_transfers(client, db, alice, bob):
    before = snapshot(db, alice)
    body = manual_transfer("AAA", "withdrawal", "999", days_ago(2), notes="bob was here")

    attempts = [
        client.put(f"/api/transfers/manual/{alice.transfer}", json=body, headers=bob.headers),
        client.delete(f"/api/transfers/manual/{alice.transfer}", headers=bob.headers),
    ]

    for response in attempts:
        assert_error(response, 404, "NOT_FOUND")
        assert leaks(response) == []
    assert snapshot(db, alice) == before


def test_bobs_own_writes_never_touch_alices_ledger(client, db, alice, bob):
    before = snapshot(db, alice)
    version = cache.user_version(alice.id)

    post_trade(client, bob, "BBBUSDT", "SELL", "2", "20", days_ago(1))            # recomputes Bob's realized P&L
    post_trade(client, bob, "AAAUSDT", "BUY", "5", "1", days_ago(1))              # Bob may trade the same asset
    client.delete(f"/api/trades/manual/{bob.buy}", headers=bob.headers)          # rebuilds Bob's holdings
    csv_text = "executed_at,symbol,side,quantity,price,external_id\n2026-01-05T10:00:00Z,AAAUSDT,BUY,1,50,shared-id\n"
    assert client.post("/api/trades/import/csv", json={"csv": csv_text}, headers=bob.headers).status_code == 200
    post_transfer(client, bob, "AAA", "deposit", "3", days_ago(10))               # identical to Alice's deposit
    client.delete(f"/api/transfers/manual/{bob.transfer}", headers=bob.headers)

    assert snapshot(db, alice) == before
    assert cache.user_version(alice.id) == version  # her cached answers were not even invalidated
    pnl = client.get("/api/pnl", headers=alice.headers).json()["summary"]
    assert_money(pnl["total_portfolio_value"], "6000")
    assert_money(pnl["total_realized_pnl"], "765.44")


def test_the_same_record_can_exist_once_per_account(client, db, alice, bob):
    csv_text = "executed_at,symbol,side,quantity,price,external_id\n2026-01-05T10:00:00Z,CCCUSDT,BUY,1,50,same-id\n"

    for who in (alice, bob):
        response = client.post("/api/trades/import/csv", json={"csv": csv_text}, headers=who.headers)
        assert response.status_code == 200, response.text
    again = client.post("/api/trades/import/csv", json={"csv": csv_text}, headers=bob.headers)

    owners = [t.user_id for t in db.query(Trade).filter(Trade.symbol == "CCCUSDT").order_by(Trade.user_id)]
    assert owners == sorted([alice.id, bob.id])  # one each; Bob's second import added nothing
    assert again.status_code == 200


def test_a_user_id_in_the_request_is_never_trusted(client, db, alice, bob):
    before = snapshot(db, alice)

    listed = client.get(f"/api/trades?user_id={alice.id}", headers=bob.headers).json()["data"]["trades"]
    transfers = client.get(f"/api/transfers?user_id={alice.id}", headers=bob.headers).json()["data"]["transfers"]
    exported = client.get(f"/api/account/export?user_id={alice.id}", headers=bob.headers)
    body = manual_trade("BBBUSDT", "BUY", "1", "12", days_ago(1))
    created = client.post("/api/trades/manual", json={**body, "user_id": alice.id}, headers=bob.headers)
    moved = client.post(
        "/api/transfers/manual", headers=bob.headers,
        json={**manual_transfer("BBB", "deposit", "1", days_ago(1)), "user_id": alice.id},
    )

    assert {t["id"] for t in listed} == {bob.buy} and {t["id"] for t in transfers} == {bob.transfer}
    assert leaks(exported) == []
    assert created.status_code in (201, 422) and moved.status_code in (201, 422)
    assert snapshot(db, alice) == before  # whatever happened, it did not happen to Alice
    assert db.query(Trade).filter(Trade.user_id == alice.id).count() == 2


# ── Sessions ────────────────────────────────────────────────────────────────

def test_sessions_are_listed_and_ended_only_by_their_owner(client, db, alice, bob):
    listed = client.get("/api/auth/sessions", headers=bob.headers)

    assert [s["id"] for s in listed.json()["sessions"]] == [bob.session] and leaks(listed) == []
    assert_error(client.delete(f"/api/auth/sessions/{alice.session}", headers=bob.headers), 404, "NOT_FOUND")
    assert client.get("/api/auth/profile", headers=alice.headers).status_code == 200

    # "Log out everywhere" and a password change end Bob's sessions only.
    assert client.post("/api/auth/logout-all", headers=bob.headers).status_code == 200
    assert client.get("/api/auth/profile", headers=bob.headers).status_code == 401
    assert client.get("/api/auth/profile", headers=alice.headers).status_code == 200
    refreshed = client.post("/api/auth/refresh", json={"refresh_token": alice.account.tokens["refresh_token"]})
    assert refreshed.status_code == 200


def test_bobs_access_token_does_not_work_with_alices_session_id(client, alice, bob):
    # The session id travels in the token; sending someone else's in the URL revokes nothing.
    response = client.delete(f"/api/auth/sessions/{alice.session}", headers=bob.headers)

    assert response.status_code == 404
    assert client.get("/api/auth/sessions", headers=alice.headers).status_code == 200
    profile = client.get("/api/auth/profile", headers=bob.headers).json()
    assert profile["username"] == "bob" and "alice_marker" not in str(profile)


# ── Cached responses ────────────────────────────────────────────────────────

CACHED = [
    ("/api/pnl", lambda body: body["summary"]["total_portfolio_value"]),
    ("/api/pnl/summary", lambda body: body["summary"]["total_portfolio_value"]),
    ("/api/portfolio/summary", lambda body: body["portfolio_summary"]["total_portfolio_value_usd"]),
    ("/api/overview", lambda body: body["summary"]["total_value_usd"]),
    ("/api/portfolio/kpis", lambda body: body["kpis"]["portfolio_value_usd"]),
    ("/api/pnl/comprehensive?days=0", lambda body: body["pnl_summary"]["total_portfolio_value"]),
    ("/api/pnl/unrealized", lambda body: body["summary"]["total_current_value_usd"]),
]


@pytest.mark.parametrize("path, value", CACHED, ids=[path for path, _ in CACHED])
def test_a_cached_answer_is_never_served_to_another_account(client, alice, bob, path, value):
    hers = client.get(path, headers=alice.headers)       # computed and cached for Alice
    his = client.get(path, headers=bob.headers)          # must be computed for Bob, not read from her entry
    hers_again = client.get(path, headers=alice.headers)

    assert_money(value(hers.json()), "6000")
    assert_money(value(his.json()), "91")
    assert leaks(his) == []
    assert hers_again.json() == hers.json()  # hers really was cached: byte for byte the same answer


def test_one_accounts_write_leaves_the_others_cached_answer_alone(client, db, alice, bob):
    path = "/api/pnl"
    first = client.get(path, headers=alice.headers).json()
    bobs_first = client.get(path, headers=bob.headers).json()

    post_trade(client, bob, "BBBUSDT", "BUY", "3", "13", days_ago(1))

    assert client.get(path, headers=alice.headers).json() == first      # still her cached answer
    bobs_now = client.get(path, headers=bob.headers).json()
    assert bobs_now != bobs_first
    assert_money(bobs_now["summary"]["total_portfolio_value"], "130")   # 10 BBB at 13: his own cache was dropped


# ── Exchange connections ────────────────────────────────────────────────────

def test_an_exchange_connection_belongs_to_one_account(client, db, alice, bob, exchange):
    fake = exchange.connect(alice.account, FakeBinance(balances={"AAA": "2"}, prices={"AAAUSDT": "2000"}))

    shown = client.get("/api/binance/connection", headers=bob.headers)
    synced = client.post("/api/portfolio/sync", headers=bob.headers)
    imported = client.post("/api/trades/import", headers=bob.headers)
    transfers = client.post("/api/transfers/import", headers=bob.headers)
    switched = client.put("/api/sync/auto", json={"enabled": False}, headers=bob.headers)
    removed = client.delete("/api/binance/connection", headers=bob.headers)

    assert shown.json() == {"success": True, "connected": False, "testnet": None}
    for response in (synced, imported, transfers, switched):
        assert_error(response, 409, "BINANCE_NOT_CONNECTED")
    assert removed.json()["was_connected"] is False
    assert fake.calls == []  # Bob's requests never reached Alice's exchange account
    db.expire_all()
    assert client.get("/api/binance/connection", headers=alice.headers).json()["connected"] is True
    assert client.get("/api/sync/auto", headers=alice.headers).json()["auto_sync"]["enabled"] is True
