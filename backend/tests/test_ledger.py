"""Manual trades and CSV import: validation, duplicates, edits, and when the
holdings follow the trade list ("ledger mode") or are left alone."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from api import manual_trades as manual_trades_api
from database.models import Asset, AuditLog, Holding, ImportRun, Trade, User
from services.ledger import csv_import

from tests.support import (
    assert_error, assert_money, days_ago, exchange_trade, holding, iso, manual_trade, post_trade,
)

URL = "/api/trades/manual"
CSV_URL = "/api/trades/import/csv"


def create(client, account, body):
    return client.post(URL, json=body, headers=account.headers)


def quantities(db, account) -> dict:
    """{asset symbol: quantity} of the account's non-empty holdings."""
    db.expire_all()
    rows = db.query(Holding).filter(Holding.user_id == account.id, Holding.total_quantity != 0).all()
    return {row.asset.symbol: row.total_quantity for row in rows}


def trade_count(db, account) -> int:
    return db.query(Trade).filter(Trade.user_id == account.id).count()


def field_errors(response) -> dict:
    error = assert_error(response, 422, "VALIDATION_ERROR")
    return {e["field"]: e["message"] for e in error["details"]["errors"]}


# ── Creating a trade ────────────────────────────────────────────────────────

def test_a_manual_trade_is_stored_and_the_holdings_follow(client, db, user):
    when = days_ago(3)

    response = create(client, user, manual_trade("btcusdt", "buy", "0.5", "30000.12345678", when, notes=" first buy "))

    assert response.status_code == 201
    body = response.json()
    trade = body["trade"]
    assert trade["symbol"] == "BTCUSDT" and trade["side"] == "BUY"
    assert trade["base_asset"] == "BTC" and trade["quote_asset"] == "USDT"
    assert_money(trade["quantity"], "0.5")
    assert_money(trade["price"], "30000.12345678")
    assert_money(trade["quote_quantity"], "15000.06172839")  # quantity x price
    assert_money(trade["commission"], "0")
    assert trade["executed_at"] == when.isoformat()
    assert trade["notes"] == "first buy"
    assert trade["import_source"] == "manual" and trade["editable"] is True
    assert trade["order_type"] == "UNKNOWN" and trade["realized_pnl_usd"] is None
    assert body["holdings"]["mode"] == "ledger" and body["holdings"]["updated"] is True
    assert body["new_assets"] == ["BTC", "USDT"] and body["warnings"] == []
    assert quantities(db, user) == {"BTC": Decimal("0.5")}
    audit = db.query(AuditLog).filter(AuditLog.action_type == "manual_trade_create").one()
    assert audit.user_id == user.id and audit.entity_id == trade["id"]


@pytest.mark.parametrize("change,field", [
    ({"quantity": "0"}, "quantity"),
    ({"quantity": "-1"}, "quantity"),
    ({"quantity": "1e3"}, "quantity"),
    ({"quantity": "NaN"}, "quantity"),
    ({"quantity": "0.123456789"}, "quantity"),          # nine decimal places
    ({"quantity": "1000000001"}, "quantity"),
    ({"price": "0"}, "price"),
    ({"price": "twelve"}, "price"),
    ({"side": "HOLD"}, "side"),
    ({"symbol": "BTC"}, "symbol"),                      # which half is the quote?
    ({"symbol": "BTC/USDT/ETH"}, "symbol"),
    ({"symbol": "USDTUSDT", "base_asset": "USDT", "quote_asset": "USDT"}, "symbol"),
    ({"symbol": None, "base_asset": "BTC"}, "symbol"),  # a base without a quote
    ({"executed_at": "not a date"}, "executed_at"),
    ({"executed_at": "2008-12-31T00:00:00Z"}, "executed_at"),
    ({"executed_at": "2999-01-01T00:00:00Z"}, "executed_at"),
    ({"fee": "0.1"}, "fee_asset"),                      # a fee needs its asset
    ({"fee": "1", "fee_asset": "BTC"}, "fee"),          # a base-asset fee as large as the trade
    ({"fee": "0.1", "fee_asset": "not an asset"}, "fee_asset"),
    ({"quote_quantity": "150"}, "quote_quantity"),      # 1 x 100 is not 150
    ({"order_type": "STOP"}, "order_type"),
    ({"notes": "x" * 2001}, "notes"),
])
def test_an_invalid_trade_is_refused_with_the_field_at_fault(client, db, user, change, field):
    body = manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1))
    body.update(change)

    errors = field_errors(create(client, user, body))

    assert field in errors
    assert trade_count(db, user) == 0


def test_every_problem_is_reported_at_once(client, user):
    body = manual_trade("BTCUSDT", "HOLD", "-1", "0", days_ago(1))
    body["executed_at"] = "tomorrow"

    errors = field_errors(create(client, user, body))

    assert set(errors) == {"side", "quantity", "price", "executed_at"}


def test_missing_required_fields_are_a_validation_error(client, user):
    assert_error(create(client, user, {"symbol": "BTCUSDT"}), 422, "VALIDATION_ERROR")


def test_accepted_ways_of_writing_a_trade(client, db, user):
    # A JSON number, a grouped number, an epoch timestamp, an offset, split assets.
    moment = days_ago(4).replace(tzinfo=timezone.utc)
    as_number = create(client, user, {
        "symbol": "BTC/USDT", "side": "buy", "quantity": 0.1, "price": "1,234.50",
        "executed_at": int(moment.timestamp()),
    })
    with_offset = create(client, user, {
        "base_asset": "eth", "quote_asset": "usdt", "side": "BUY", "quantity": "2", "price": "10",
        "executed_at": (moment + timedelta(hours=2)).astimezone(timezone(timedelta(hours=2))).isoformat(),
        "quote_quantity": "20.1",          # within 1% of 2 x 10: the exchange's own rounding
        "order_type": "limit",
    })

    assert as_number.status_code == 201 and with_offset.status_code == 201
    first, second = as_number.json()["trade"], with_offset.json()["trade"]
    assert_money(first["quantity"], "0.1")               # exactly, not 0.1000000000000000055
    assert_money(first["price"], "1234.5")
    assert first["executed_at"] == moment.replace(tzinfo=None).isoformat()
    assert second["symbol"] == "ETHUSDT" and second["order_type"] == "LIMIT"
    assert_money(second["quote_quantity"], "20.1")
    # 16:00+02:00 is 14:00 UTC.
    assert second["executed_at"] == (moment + timedelta(hours=2)).replace(tzinfo=None).isoformat()


# ── Duplicates ──────────────────────────────────────────────────────────────

def test_an_identical_trade_is_refused(client, db, user):
    body = manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(2))
    first = create(client, user, body).json()["trade"]

    again = create(client, user, body)

    error = assert_error(again, 409, "DUPLICATE_TRADE")
    assert error["details"]["existing_trade_ids"] == [first["id"]]
    assert "allow_duplicate=true" in error["message"]
    # Written differently, still the same trade.
    assert_error(create(client, user, {**body, "symbol": "btc/usdt", "quantity": "1.00"}), 409, "DUPLICATE_TRADE")
    assert trade_count(db, user) == 1 and quantities(db, user) == {"BTC": Decimal("1")}


def test_a_second_identical_fill_can_be_recorded_with_allow_duplicate(client, db, user):
    body = manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(2))
    create(client, user, body)

    allowed = create(client, user, {**body, "allow_duplicate": True})

    assert allowed.status_code == 201, allowed.text
    assert quantities(db, user) == {"BTC": Decimal("2")}


def test_an_edit_can_make_a_second_identical_fill_with_allow_duplicate(client, db, user):
    when = days_ago(2)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", when)
    other = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", when)["trade"]

    response = client.put(f"{URL}/{other['id']}", headers=user.headers,
                          json={**manual_trade("BTCUSDT", "BUY", "1", "100", when), "allow_duplicate": True})

    assert response.status_code == 200, response.text
    assert quantities(db, user) == {"BTC": Decimal("2")}


def test_a_trade_already_imported_from_the_exchange_is_a_duplicate_too(client, db, user):
    when = days_ago(2)
    stored = exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", when)

    response = create(client, user, manual_trade("BTCUSDT", "BUY", "1", "100", when))

    assert assert_error(response, 409, "DUPLICATE_TRADE")["details"]["existing_trade_ids"] == [stored.id]


def test_a_different_second_price_or_side_is_a_different_trade(client, db, user):
    when = days_ago(2)
    create(client, user, manual_trade("BTCUSDT", "BUY", "1", "100", when))

    for body in (
        manual_trade("BTCUSDT", "BUY", "1", "100", when + timedelta(seconds=1)),
        manual_trade("BTCUSDT", "BUY", "1", "100.00000001", when),
        manual_trade("BTCUSDT", "SELL", "1", "100", when),
        manual_trade("BTCUSDC", "BUY", "1", "100", when),
    ):
        assert create(client, user, body).status_code == 201
    assert trade_count(db, user) == 5


# ── Editing and deleting ────────────────────────────────────────────────────

def test_editing_a_trade_rederives_pnl_and_holdings(client, db, user):
    buy = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(5))["trade"]
    sell = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(4))["trade"]
    assert_money(sell["realized_pnl_usd"], "50")

    # The purchase was really 4 BTC at 120.
    response = client.put(f"{URL}/{buy['id']}", headers=user.headers,
                          json=manual_trade("BTCUSDT", "BUY", "4", "120", days_ago(5), notes="corrected"))

    assert response.status_code == 200
    edited = response.json()
    assert edited["trade"]["id"] == buy["id"] and edited["trade"]["notes"] == "corrected"
    assert_money(edited["trade"]["quantity"], "4")
    assert edited["holdings"]["mode"] == "ledger" and edited["holdings"]["updated"] is True
    db.expire_all()
    assert db.query(Trade.realized_pnl_usd).filter(Trade.id == sell["id"]).scalar() == Decimal("30")  # 150 - 120
    rows = {h.asset.symbol: (h.total_quantity, h.total_cost_usd)
            for h in db.query(Holding).filter(Holding.user_id == user.id).all()}
    # 3 BTC left at 120 each, and the 150 USDT the sale brought in (cash, 1 USD a unit).
    assert rows == {"BTC": (Decimal("3"), Decimal("360")), "USDT": (Decimal("150"), Decimal("150"))}
    assert trade_count(db, user) == 2


def test_an_edit_may_not_turn_a_trade_into_a_copy_of_another(client, db, user):
    when = days_ago(5)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", when)
    other = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", when)["trade"]

    response = client.put(f"{URL}/{other['id']}", headers=user.headers,
                          json=manual_trade("BTCUSDT", "BUY", "1", "100", when))

    assert_error(response, 409, "DUPLICATE_TRADE")
    # Saving a trade unchanged is not a duplicate of itself.
    unchanged = client.put(f"{URL}/{other['id']}", headers=user.headers,
                           json=manual_trade("BTCUSDT", "BUY", "2", "100", when))
    assert unchanged.status_code == 200


def test_an_invalid_edit_changes_nothing(client, db, user):
    buy = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(5))["trade"]

    response = client.put(f"{URL}/{buy['id']}", headers=user.headers,
                          json=manual_trade("BTCUSDT", "BUY", "-4", "120", days_ago(5)))

    assert "quantity" in field_errors(response)
    assert quantities(db, user) == {"BTC": Decimal("2")}


def test_deleting_a_trade_rederives_what_depended_on_it(client, db, user):
    buy = post_trade(client, user, "BTCUSDT", "BUY", "2", "100", days_ago(5))["trade"]
    sell = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(4))["trade"]

    response = client.delete(f"{URL}/{buy['id']}", headers=user.headers)

    assert response.status_code == 200
    assert response.json()["deleted"]["id"] == buy["id"]
    assert response.json()["holdings"]["updated"] is True
    db.expire_all()
    # The sale now sells something the ledger never bought: unknown, not a gain.
    assert db.query(Trade.realized_pnl_usd).filter(Trade.id == sell["id"]).scalar() is None
    # No BTC; the 150 USDT the remaining sale brought in are still cash.
    assert quantities(db, user) == {"USDT": Decimal("150")}
    assert trade_count(db, user) == 1
    assert_error(client.delete(f"{URL}/{buy['id']}", headers=user.headers), 404, "NOT_FOUND")


@pytest.mark.parametrize("trade_id", ["999999", "0", "99999999999"])
def test_editing_or_deleting_a_trade_that_does_not_exist(client, user, trade_id):
    body = manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(1))

    assert_error(client.put(f"{URL}/{trade_id}", headers=user.headers, json=body), 404, "NOT_FOUND")
    assert_error(client.delete(f"{URL}/{trade_id}", headers=user.headers), 404, "NOT_FOUND")


def test_trades_imported_from_an_exchange_are_read_only_except_for_notes(client, db, user):
    imported = exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(3))
    body = manual_trade("BTCUSDT", "BUY", "5", "1", days_ago(3))

    assert_error(client.put(f"{URL}/{imported.id}", headers=user.headers, json=body),
                 409, "IMPORTED_RECORD_READ_ONLY")
    assert_error(client.delete(f"{URL}/{imported.id}", headers=user.headers), 409, "IMPORTED_RECORD_READ_ONLY")
    db.expire_all()
    assert db.query(Trade).filter(Trade.id == imported.id).one().quantity == Decimal("1")

    noted = client.patch(f"/api/trades/{imported.id}/notes", headers=user.headers, json={"notes": "airdrop sale"})
    assert noted.status_code == 200 and noted.json()["trade"]["notes"] == "airdrop sale"
    assert noted.json()["trade"]["editable"] is False


def test_notes_can_be_set_and_cleared_with_patch_or_put(client, db, user):
    trade = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))["trade"]
    url = f"/api/trades/{trade['id']}/notes"

    set_ = client.put(url, headers=user.headers, json={"notes": "  tidy\x00 me\x07 \n second line "})
    assert set_.json()["trade"]["notes"] == "tidy me \n second line"  # control characters dropped

    cleared = client.patch(url, headers=user.headers, json={"notes": "   "})
    assert cleared.status_code == 200 and cleared.json()["trade"]["notes"] is None

    assert_error(client.patch(url, headers=user.headers, json={"notes": "x" * 2001}), 422, "VALIDATION_ERROR")
    assert_error(client.patch("/api/trades/999999/notes", headers=user.headers, json={"notes": "x"}),
                 404, "NOT_FOUND")


def test_the_manual_trade_list_is_paged_newest_first(client, db, user):
    for n in range(5):
        post_trade(client, user, "BTCUSDT", "BUY", "1", str(100 + n), days_ago(10 - n))
    exchange_trade(db, user, "ETHUSDT", "ETH", "USDT", "BUY", "1", "100", days_ago(1))  # not a manual trade

    page = client.get(f"{URL}?page=1&page_size=2", headers=user.headers).json()["data"]
    last = client.get(f"{URL}?page=3&page_size=2", headers=user.headers).json()["data"]

    assert [Decimal(t["price"]) for t in page["trades"]] == [Decimal("104"), Decimal("103")]
    assert page["pagination"] == {
        "total_count": 5, "page": 1, "page_size": 2, "total_pages": 3, "has_next": True, "has_previous": False,
    }
    assert [Decimal(t["price"]) for t in last["trades"]] == [Decimal("100")]
    assert last["pagination"]["has_next"] is False and last["pagination"]["has_previous"] is True
    assert client.get(f"{URL}?source=csv", headers=user.headers).json()["data"]["trades"] == []
    assert_error(client.get(f"{URL}?source=binance", headers=user.headers), 422, "VALIDATION_ERROR")
    assert_error(client.get(f"{URL}?page_size=1001", headers=user.headers), 422, "VALIDATION_ERROR")


def test_manual_trades_appear_in_the_ordinary_trade_endpoints(client, db, user):
    trade = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3), notes="hello")["trade"]

    history = client.get("/api/trades", headers=user.headers).json()["data"]
    by_id = client.get(f"/api/trades/{trade['id']}", headers=user.headers)
    by_symbol = client.get("/api/trades/BTC", headers=user.headers).json()

    assert [t["id"] for t in history["trades"]] == [trade["id"]]
    assert history["trades"][0]["import_source"] == "manual" and history["trades"][0]["notes"] == "hello"
    assert by_id.status_code == 200 and by_id.json()["trade"]["symbol"] == "BTCUSDT"
    assert by_symbol["total_trades"] == 1
    assert_error(client.get("/api/trades/999999", headers=user.headers), 404, "NOT_FOUND")


def test_writes_are_rate_limited_per_account(client, user, other_user, monkeypatch):
    monkeypatch.setattr(manual_trades_api, "TRADE_WRITES_PER_MINUTE", 3)
    for n in range(3):
        post_trade(client, user, "BTCUSDT", "BUY", "1", str(100 + n), days_ago(3))

    response = create(client, user, manual_trade("BTCUSDT", "BUY", "1", "200", days_ago(3)))

    assert_error(response, 429, "RATE_LIMITED")
    assert int(response.headers["retry-after"]) > 0
    post_trade(client, other_user, "BTCUSDT", "BUY", "1", "100", days_ago(3))  # somebody else is unaffected


# ── Ledger mode or exchange mode ────────────────────────────────────────────

def test_an_account_with_exchange_trades_keeps_its_holdings_as_they_are(client, db, user):
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(9))
    holding(db, user, "BTC", "7", "90")  # what the balance sync saw: more than the trades show

    response = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", days_ago(3))

    assert response["holdings"]["mode"] == "exchange" and response["holdings"]["updated"] is False
    assert "not entered by hand" in response["holdings"]["reason"]
    assert quantities(db, user) == {"BTC": Decimal("7")}
    # Trade history and realized P&L still follow.
    assert_money(response["trade"]["realized_pnl_usd"], "50")


def test_an_account_that_has_synced_keeps_its_holdings(client, db, user):
    db.query(User).filter(User.id == user.id).update({"last_sync_at": datetime.utcnow()})
    db.commit()

    response = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))

    assert response["holdings"]["mode"] == "exchange" and "synced" in response["holdings"]["reason"]
    assert quantities(db, user) == {}


def test_an_account_with_a_connected_exchange_keeps_its_holdings(client, db, user):
    db.query(User).filter(User.id == user.id).update({"encrypted_api_key": "x", "encrypted_api_secret": "y"})
    db.commit()

    response = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))

    assert response["holdings"]["mode"] == "exchange" and "connected" in response["holdings"]["reason"]
    assert quantities(db, user) == {}


def test_holdings_that_did_not_come_from_the_trade_list_are_never_overwritten(client, db, user):
    holding(db, user, "DOGE", "1000", "0.1")  # seeded, no trade behind it

    response = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(3))

    assert response["holdings"]["mode"] == "exchange"
    assert quantities(db, user) == {"DOGE": Decimal("1000")}


def test_ledger_holdings_survive_any_sequence_of_writes(client, db, user):
    a = post_trade(client, user, "BTCUSDT", "BUY", "3", "100", days_ago(9))["trade"]
    post_trade(client, user, "ETHUSDT", "BUY", "5", "10", days_ago(8))
    b = post_trade(client, user, "BTCUSDT", "SELL", "1", "130", days_ago(7))["trade"]
    # Cash: the two buys found none to take; the sale brought in 130 USDT.
    assert quantities(db, user) == {"BTC": Decimal("2"), "ETH": Decimal("5"), "USDT": Decimal("130")}

    client.delete(f"{URL}/{b['id']}", headers=user.headers)
    assert quantities(db, user) == {"BTC": Decimal("3"), "ETH": Decimal("5")}

    client.put(f"{URL}/{a['id']}", headers=user.headers,
               json=manual_trade("BTCUSDT", "BUY", "0.5", "100", days_ago(9)))
    last = post_trade(client, user, "ETHUSDT", "SELL", "5", "12", days_ago(6))

    assert last["holdings"]["mode"] == "ledger"  # still derived from the list, after all of that
    assert quantities(db, user) == {"BTC": Decimal("0.5"), "USDT": Decimal("60")}  # 5 ETH sold @ 12


# ── CSV import ──────────────────────────────────────────────────────────────

HEADER = "executed_at,symbol,side,quantity,price,quote_quantity,fee,fee_asset,notes,external_id"


def row(when, symbol="BTCUSDT", side="BUY", quantity="1", price="100", quote_quantity="", fee="",
        fee_asset="", notes="", external_id="") -> str:
    return ",".join([iso(when), symbol, side, quantity, price, quote_quantity, fee, fee_asset, notes, external_id])


def csv_of(*rows: str, header: str = HEADER) -> str:
    return "\n".join([header, *rows]) + "\n"


def import_csv(client, account, text, **options):
    return client.post(CSV_URL, headers=account.headers, json={"csv": text, **options})


THREE_ROWS = (
    lambda: csv_of(
        row(days_ago(9), quantity="2", price="100", fee="0.002", fee_asset="BTC", notes="first"),
        row(days_ago(8), symbol="ETH/USDT", quantity="10", price="20"),
        row(days_ago(7), side="SELL", quantity="1", price="150", fee="0.1", fee_asset="BNB"),
    )
)


def test_the_template_describes_the_layout(client, user):
    described = client.get(f"{CSV_URL}/template", headers=user.headers).json()["template"]
    example = client.get(f"{CSV_URL}/template?format=csv", headers=user.headers)

    assert described["header"] == HEADER
    assert described["limits"] == {"max_rows": 5000, "max_bytes": 2 * 1024 * 1024}
    assert {c["name"] for c in described["columns"] if c["required"]} == {
        "executed_at", "symbol", "side", "quantity", "price"}
    assert example.headers["content-type"].startswith("text/csv")
    assert example.text.splitlines()[0] == HEADER


def test_the_documented_example_file_imports_cleanly(client, db, user):
    response = import_csv(client, user, csv_import.GENERIC_EXAMPLE, dry_run=True)

    body = response.json()
    assert response.status_code == 200 and body["valid"] is True
    assert body["would_import"] == 3 and body["errors"] == []


def test_a_dry_run_reports_and_writes_nothing(client, db, user):
    response = import_csv(client, user, THREE_ROWS(), dry_run=True)

    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True and body["valid"] is True
    assert body["format"] == "generic" and body["rows_total"] == 3 and body["valid_rows"] == 3
    assert body["would_import"] == 3 and "imported" not in body and "trade_ids" not in body
    assert body["duplicates"]["count"] == 0
    assert body["holdings"]["mode"] == "ledger" and body["holdings"]["would_update"] is True
    assert sorted(body["new_assets"]) == ["BTC", "ETH", "USDT"]
    preview = body["preview"]
    assert [p["row"] for p in preview] == [1, 2, 3]
    assert preview[1]["symbol"] == "ETHUSDT" and preview[1]["base_asset"] == "ETH"
    assert_money(preview[1]["quote_quantity"], "200")
    assert_money(preview[0]["commission"], "0.002")
    # Nothing was written, not even a record of the run.
    assert trade_count(db, user) == 0 and quantities(db, user) == {}
    assert db.query(ImportRun).count() == 0
    assert db.query(AuditLog).filter(AuditLog.action_type == "trade_csv_import").count() == 0


def test_a_real_import_stores_the_trades_and_rebuilds_the_holdings(client, db, user):
    response = import_csv(client, user, THREE_ROWS())

    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is False and body["imported"] == 3 and len(body["trade_ids"]) == 3
    assert body["holdings"] == {
        "mode": "ledger", "updated": True,
        "reason": "Holdings are derived from this account's manual and CSV trades and its manual transfers.",
    }
    stored = db.query(Trade).filter(Trade.user_id == user.id).order_by(Trade.executed_at).all()
    assert [t.import_source for t in stored] == ["csv"] * 3
    assert stored[0].notes == "first" and stored[0].commission_asset == "BTC"
    # Bought 2 less the 0.002 BTC fee = 1.998 at a cost of 200; sold 1 for 150:
    # cost out 200/1.998 = 100.1001..., realized 49.8998999 (rounded to 8 places).
    assert stored[2].realized_pnl_usd == Decimal("49.89989990")
    # ... and the 150 USDT of that sale are cash.
    assert quantities(db, user) == {"BTC": Decimal("0.998"), "ETH": Decimal("10"), "USDT": Decimal("150")}
    run = db.query(ImportRun).one()
    assert (run.user_id, run.kind, run.source, run.status) == (user.id, "trades", "csv", "success")
    assert (run.imported_count, run.skipped_count) == (3, 0)
    assert db.query(AuditLog).filter(AuditLog.action_type == "trade_csv_import").one().success is True


def test_importing_the_same_file_again_adds_nothing(client, db, user):
    import_csv(client, user, THREE_ROWS())
    before = quantities(db, user)

    again = import_csv(client, user, THREE_ROWS())

    assert again.status_code == 200
    body = again.json()
    assert body["imported"] == 0 and body["trade_ids"] == []
    assert body["duplicates"]["count"] == 3 and body["duplicates"]["already_recorded"] == 3
    assert {d["reason"] for d in body["duplicates"]["rows"]} == {"already_recorded"}
    assert all(d["existing_trade_id"] for d in body["duplicates"]["rows"])
    assert trade_count(db, user) == 3 and quantities(db, user) == before


def test_rows_repeated_within_a_file_are_skipped_or_kept_on_request(client, db, user, other_user):
    when = days_ago(5)
    text = csv_of(row(when), row(when), row(when, price="101"))

    skipped = import_csv(client, user, text)
    kept = import_csv(client, other_user, text, duplicate_rows="keep")

    body = skipped.json()
    assert body["imported"] == 2 and body["duplicates"]["repeated_in_file"] == 1
    assert body["duplicates"]["rows"] == [{"row": 2, "reason": "repeated_in_file", "first_row": 1}]
    assert trade_count(db, user) == 2

    assert kept.json()["imported"] == 3 and kept.json()["duplicates"]["count"] == 0
    assert trade_count(db, other_user) == 3
    # "keep" stores each fill once, however often the file comes back.
    assert import_csv(client, other_user, text, duplicate_rows="keep").json()["imported"] == 0
    assert trade_count(db, other_user) == 3
    assert_error(import_csv(client, user, text, duplicate_rows="maybe"), 422, "VALIDATION_ERROR")


def test_an_external_id_identifies_a_row_instead_of_its_content(client, db, user):
    when = days_ago(5)
    first = import_csv(client, user, csv_of(row(when, external_id="ord-1"), row(when, external_id="ord-2")))
    assert first.json()["imported"] == 2  # same content, two ids: two trades

    again = import_csv(client, user, csv_of(row(when, price="999", external_id="ord-1")))

    assert again.json()["imported"] == 0
    assert again.json()["duplicates"]["rows"][0]["reason"] == "already_recorded"
    assert trade_count(db, user) == 2


def test_one_bad_row_stops_the_whole_import_by_default(client, db, user):
    text = csv_of(
        row(days_ago(9)),
        row(days_ago(8), side="HOLD", quantity="-1"),
        row(days_ago(7), symbol="BTC"),
        row(days_ago(6), fee="0.1"),
    )

    response = import_csv(client, user, text)

    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert "3 of 4 rows are not valid" in error["message"]
    details = error["details"]
    assert details["rows_total"] == 4 and details["valid_rows"] == 1 and details["invalid_rows"] == 3
    reported = {(e["row"], e["field"]) for e in details["errors"]}
    assert reported == {(2, "side"), (2, "quantity"), (3, "symbol"), (4, "fee_asset")}
    assert trade_count(db, user) == 0 and quantities(db, user) == {}
    run = db.query(ImportRun).one()
    assert run.status == "failed" and run.imported_count == 0


def test_skip_invalid_imports_the_good_rows_and_lists_the_bad(client, db, user):
    text = csv_of(row(days_ago(9)), row(days_ago(8), side="HOLD"), row(days_ago(7), price="110"))

    response = import_csv(client, user, text, skip_invalid=True)

    body = response.json()
    assert response.status_code == 200
    assert body["imported"] == 2 and body["valid"] is False and body["invalid_rows"] == 1
    assert [(e["row"], e["field"]) for e in body["errors"]] == [(2, "side")]
    assert trade_count(db, user) == 2
    assert db.query(ImportRun).one().status == "partial"


def test_a_dry_run_of_a_bad_file_is_a_report_not_an_error(client, db, user):
    text = csv_of(row(days_ago(9)), row(days_ago(8), side="HOLD"))

    response = import_csv(client, user, text, dry_run=True)

    body = response.json()
    assert response.status_code == 200
    assert body["valid"] is False and body["would_import"] == 0 and body["invalid_rows"] == 1
    assert db.query(ImportRun).count() == 0


@pytest.mark.parametrize("text,fragment", [
    ("", "empty"),
    ("\n\n  \n", "empty"),
    (HEADER + "\n", "no trades"),
    ("when,what,how much\n2026-01-01,BTC,1\n", "Unrecognised CSV layout"),
    ("executed_at,symbol,side,quantity,price,price\n", "repeats a column"),
    ("date,timestamp,symbol,side,quantity,price\n2026-01-01,x,BTCUSDT,BUY,1,1\n", "two columns for executed_at"),
    (HEADER + "\n2026-01-01T00:00:00Z,BTCUSDT,BUY,1,\x00100,,,,,\n", "NUL"),
])
def test_a_file_that_cannot_be_read_is_refused_with_the_reason(client, db, user, text, fragment):
    response = import_csv(client, user, text)

    assert fragment in assert_error(response, 422, "VALIDATION_ERROR")["message"]
    assert trade_count(db, user) == 0


def test_an_unknown_layout_names_the_columns_found_and_expected(client, user):
    response = import_csv(client, user, "when,what\n2026-01-01,BTC\n")

    details = assert_error(response, 422, "VALIDATION_ERROR")["details"]
    assert details["found_columns"] == ["when", "what"]
    assert details["expected"]["generic"] == HEADER


def test_a_row_with_the_wrong_number_of_columns_is_a_row_error(client, user):
    text = HEADER + "\n" + row(days_ago(3)) + "\n2026-01-01T00:00:00Z,BTCUSDT,BUY\n"

    details = assert_error(import_csv(client, user, text), 422, "VALIDATION_ERROR")["details"]

    assert details["errors"] == [{"row": 2, "field": None, "message": "expected 10 columns, found 3"}]


def test_csv_as_a_raw_body_with_options_in_the_query(client, db, user):
    when = days_ago(4)
    # Semicolons, a byte-order mark, free column order, aliases and an unknown column.
    text = "\ufeffDate;Pair;Type;Qty;Price;Mood\n" + ";".join([iso(when), "BTCUSDT", "buy", "1", "100", "happy"]) + "\n"

    dry = client.post(f"{CSV_URL}?dry_run=true", headers={**user.headers, "Content-Type": "text/csv"},
                      content=text.encode("utf-8"))
    real = client.post(CSV_URL, headers={**user.headers, "Content-Type": "text/csv; charset=utf-8"},
                       content=text.encode("utf-8"))

    assert dry.status_code == 200 and dry.json()["dry_run"] is True and dry.json()["would_import"] == 1
    assert real.status_code == 200 and real.json()["imported"] == 1
    assert quantities(db, user) == {"BTC": Decimal("1")}


def test_options_in_a_json_body_win_over_the_query(client, db, user):
    response = client.post(f"{CSV_URL}?dry_run=false", headers=user.headers,
                           json={"csv": csv_of(row(days_ago(3))), "dry_run": True})

    assert response.json()["dry_run"] is True
    assert trade_count(db, user) == 0


def test_bodies_that_are_not_csv(client, user):
    headers = user.headers
    assert_error(client.post(CSV_URL, headers={**headers, "Content-Type": "application/xml"}, content=b"<csv/>"),
                 415, "UNSUPPORTED_MEDIA_TYPE")
    assert_error(client.post(CSV_URL, headers={**headers, "Content-Type": "application/json"}, content=b"{not json"),
                 422, "VALIDATION_ERROR")
    assert_error(client.post(CSV_URL, headers=headers, json={"file": "x"}), 422, "VALIDATION_ERROR")
    assert_error(client.post(CSV_URL, headers=headers, json=["a", "b"]), 422, "VALIDATION_ERROR")
    assert_error(client.post(CSV_URL, headers={**headers, "Content-Type": "text/csv"}, content=b"\xff\xfe\x00bad"),
                 422, "VALIDATION_ERROR")
    assert_error(client.post(CSV_URL, headers=headers, json={"csv": csv_of(row(days_ago(1))), "format": "kraken"}),
                 422, "VALIDATION_ERROR")
    assert_error(client.post(CSV_URL, headers=headers, json={"csv": csv_of(row(days_ago(1))), "dry_run": "perhaps"}),
                 422, "VALIDATION_ERROR")


def test_binance_spot_export_layout(client, db, user):
    when = days_ago(6).strftime("%Y-%m-%d %H:%M:%S")
    text = (
        "Date(UTC),Pair,Side,Price,Executed,Amount,Fee\n"
        f"{when},BTCUSDT,BUY,60000,0.05000000BTC,\"3,000.00000000USDT\",0.00005000BTC\n"
        f"{when},1INCHUSDT,SELL,0.5,10.000000001INCH,5.00000000USDT,0.00100000BNB\n"
        f"{when},ETHBTC,BUY,0.05,1ETH,0.05USDT,\n"
    )

    response = import_csv(client, user, text, dry_run=True, skip_invalid=True)

    body = response.json()
    assert body["format"] == "binance_spot" and body["valid_rows"] == 2
    first, second = body["preview"]
    assert (first["base_asset"], first["quote_asset"], first["commission_asset"]) == ("BTC", "USDT", "BTC")
    assert_money(first["quantity"], "0.05")
    assert_money(first["quote_quantity"], "3000")
    assert_money(first["commission"], "0.00005")
    # An asset that starts with a digit is read from the pair, not guessed.
    assert second["base_asset"] == "1INCH"
    assert_money(second["quantity"], "10")
    assert second["commission_asset"] == "BNB"
    # The Amount asset must be the pair's quote asset.
    assert [(e["row"], e["field"]) for e in body["errors"]] == [(3, "Pair")]
    assert_error(import_csv(client, user, text, format="binance_spot_legacy"), 422, "VALIDATION_ERROR")


def test_legacy_binance_export_layout(client, db, user):
    when = days_ago(6).strftime("%Y-%m-%d %H:%M:%S")
    text = (
        "Date(UTC),Market,Type,Price,Amount,Total,Fee,Fee Coin\n"
        f"{when},BTCUSDT,BUY,60000,0.05,3000,0.00005,BTC\n"
    )

    response = import_csv(client, user, text)

    assert response.status_code == 200
    assert response.json()["format"] == "binance_spot_legacy" and response.json()["imported"] == 1
    assert quantities(db, user) == {"BTC": Decimal("0.04995")}


def test_exchange_mode_accounts_import_trades_without_touching_holdings(client, db, user):
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(20))
    holding(db, user, "BTC", "7", "90")

    body = import_csv(client, user, THREE_ROWS()).json()

    assert body["imported"] == 3 and body["holdings"]["mode"] == "exchange" and body["holdings"]["updated"] is False
    assert quantities(db, user) == {"BTC": Decimal("7")}


# ── Limits ──────────────────────────────────────────────────────────────────

def test_more_than_five_thousand_rows_is_too_large(client, db, user):
    when = days_ago(3)
    rows = [row(when + timedelta(seconds=n)) for n in range(5001)]

    response = import_csv(client, user, csv_of(*rows))

    error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert error["details"] == {"rows": 5001, "max_rows": 5000}
    assert trade_count(db, user) == 0


def test_more_than_two_mebibytes_of_csv_is_too_large(client, db, user):
    oversized = csv_of(row(days_ago(3), notes="x" * 1000)) * 2200  # ~2.4 MiB

    as_json = import_csv(client, user, oversized)
    as_text = client.post(CSV_URL, headers={**user.headers, "Content-Type": "text/csv"}, content=oversized.encode())

    for response in (as_json, as_text):
        error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
        assert error["details"]["max_bytes"] == 2 * 1024 * 1024
    assert trade_count(db, user) == 0


def test_a_request_may_not_flood_the_shared_asset_table(client, db, user):
    rows = [row(days_ago(3), symbol=f"NEW{n}/USDT") for n in range(26)]

    response = import_csv(client, user, csv_of(*rows))

    error = assert_error(response, 422, "VALIDATION_ERROR")
    assert error["details"]["limit"] == 25
    assert db.query(Trade).count() == 0
    assert db.query(Asset).count() == 0  # nothing from the refused request was kept


def test_csv_imports_are_rate_limited_per_account(client, user, monkeypatch):
    monkeypatch.setattr(manual_trades_api, "CSV_IMPORTS_PER_MINUTE", 2)
    text = csv_of(row(days_ago(3)))
    for _ in range(2):
        assert import_csv(client, user, text, dry_run=True).status_code == 200

    assert_error(import_csv(client, user, text, dry_run=True), 429, "RATE_LIMITED")


def test_a_few_hundred_rows_import_in_one_go(client, db, user):
    start = days_ago(30)
    rows = [row(start + timedelta(minutes=n), quantity="0.01", price=str(100 + n % 7)) for n in range(400)]
    rows += [row(start + timedelta(days=1, minutes=n), side="SELL", quantity="0.01", price="120") for n in range(150)]

    body = import_csv(client, user, csv_of(*rows)).json()

    assert body["imported"] == 550 and body["duplicates"]["count"] == 0
    assert trade_count(db, user) == 550
    # 400 x 0.01 bought, 150 x 0.01 sold; the sells brought in 150 x 0.01 x 120 = 180 USDT.
    assert quantities(db, user) == {"BTC": Decimal("2.5"), "USDT": Decimal("180")}
    realized = db.query(Trade).filter(Trade.user_id == user.id, Trade.side == "SELL",
                                      Trade.realized_pnl_usd.is_(None)).count()
    assert realized == 0
