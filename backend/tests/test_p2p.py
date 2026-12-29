"""P2P orders (from Binance, from its exported file, by hand) and opening
balances: what is stored, what is refused, and the holdings that result.
Nothing here reaches Binance (tests/fake_binance.py)."""
import csv
import io
import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from api import transfers as transfers_api
from database.models import AuditLog, Holding, ImportRun, Transfer
from services.ledger import p2p
from services.ledger import transfers as ledger
from services.ledger.import_runs import KIND_P2P, KIND_TRANSFERS, record_import_run

from tests.fake_binance import FakeBinance, binance_error, millis
from tests.support import (
    assert_error, assert_money, asset, days_ago, iso, manual_transfer,
    post_trade, post_transfer, price_point, utc_now,
)

URL = "/api/transfers"
IMPORT_URL = "/api/transfers/import"
MANUAL_URL = "/api/transfers/manual"
FILE_URL = "/api/transfers/p2p/import/csv"
OPENING_URL = "/api/transfers/opening-balance"
DAY_MS = 86_400_000


def stored(db, account, **filters) -> list:
    db.expire_all()
    return (
        db.query(Transfer).filter(Transfer.user_id == account.id).filter_by(**filters)
        .order_by(Transfer.occurred_at, Transfer.id).all()
    )


def quantity(db, account, symbol):
    db.expire_all()
    row = db.query(Holding).filter(Holding.user_id == account.id, Holding.asset_id == asset(db, symbol).id).first()
    return row.total_quantity if row else None


def run_import(client, account, **params):
    return client.post(IMPORT_URL, params={"days_back": 30, **params}, headers=account.headers)


def imported(client, account, **params) -> dict:
    response = run_import(client, account, **params)
    assert response.status_code == 200, response.text
    return response.json()


def field_errors(response) -> dict:
    error = assert_error(response, 422, "VALIDATION_ERROR")
    return {e["field"]: e["message"] for e in error["details"]["errors"]}


@pytest.fixture
def fake(exchange, user):
    return exchange.connect(user, FakeBinance())


# ── Import from Binance ─────────────────────────────────────────────────────

def test_a_p2p_buy_and_sale_are_stored_with_the_fiat_that_was_paid(client, db, user, fake):
    # Bought 100 USDT for 28150 PKR, commission 0.5: 99.5 arrive.
    # Sold 40 USDT for 11300 PKR, commission 0.1: 40.1 leave.
    bought, sold = days_ago(9), days_ago(4)
    fake.add_p2p("200001", "BUY", "100", "28150", bought, commission="0.5")
    fake.add_p2p("200002", "SELL", "40", "11300", sold, commission="0.1")

    body = imported(client, user)

    assert body["status"] == "success" and body["unavailable"] == []
    assert (body["p2p_found"], body["imported"], body["skipped_records"]) == (2, 2, 0)
    buy, sale = stored(db, user)
    assert (buy.direction, buy.kind, buy.source, buy.external_id) == ("deposit", "p2p", "binance_p2p", "200001")
    assert (buy.amount, buy.fee) == (Decimal("99.5"), Decimal("0.5"))
    assert (buy.fiat_currency, buy.fiat_amount) == ("PKR", Decimal("28150"))
    assert (buy.status, buy.source_status, buy.occurred_at) == ("completed", "COMPLETED", bought)
    assert buy.usd_value == Decimal("99.5")
    assert (sale.direction, sale.kind, sale.external_id) == ("withdrawal", "p2p", "200002")
    assert (sale.amount, sale.fee) == (Decimal("40"), Decimal("0.1"))
    assert (sale.fiat_currency, sale.fiat_amount) == ("PKR", Decimal("11300"))


def test_nothing_about_the_other_person_is_kept(client, db, user, fake, caplog):
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(9))
    imported(client, user)

    listed = client.get(URL, headers=user.headers).text
    exported = client.get("/api/account/export", headers=user.headers).text
    for secret in ("Someone Private", "SecretBank"):
        assert secret not in listed and secret not in exported and secret not in caplog.text


def test_the_first_import_reads_all_binance_keeps_in_windows_it_accepts(client, user, fake):
    now = millis(utc_now())

    imported(client, user, days_back=1)

    for side in ("BUY", "SELL"):
        calls = [c for c in fake.p2p_requests if c["tradeType"] == side]
        assert len(calls) == 6  # 179 days in windows of 30
        assert all(c["endTimestamp"] - c["startTimestamp"] < 30 * DAY_MS and c["rows"] == 100 for c in calls)
        for earlier, later in zip(calls, calls[1:]):
            assert later["startTimestamp"] == earlier["endTimestamp"] + 1  # no gap, no overlap
        # Inside six months (181 days at least), and not much less.
        assert 178 * DAY_MS < now - calls[0]["startTimestamp"] < 180 * DAY_MS


def test_a_long_range_never_asks_for_more_than_binance_keeps(client, user, fake):
    imported(client, user, days_back=1000)

    oldest = min(c["startTimestamp"] for c in fake.p2p_requests)
    assert millis(utc_now()) - oldest < 180 * DAY_MS


def test_an_account_that_imported_transfers_before_p2p_existed_still_gets_all_of_it(client, db, user, fake):
    record_import_run(db, user.id, KIND_TRANSFERS, "binance", "success", utc_now() - timedelta(days=1))
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(170))

    response = client.post("/api/portfolio/sync", headers=user.headers)

    assert response.status_code == 200, response.text
    assert response.json()["transfers"]["p2p_found"] == 1
    assert [row.external_id for row in stored(db, user)] == ["200001"]

    # From then on only what is new.
    fake.p2p_requests.clear()
    imported(client, user, days_back=1)
    oldest = min(c["startTimestamp"] for c in fake.p2p_requests)
    assert millis(utc_now()) - oldest < 8 * DAY_MS
    assert len(fake.p2p_requests) == 2


def test_a_file_import_does_not_count_as_having_read_binance(client, db, user, fake):
    record_import_run(db, user.id, KIND_P2P, "csv", "success", utc_now())

    imported(client, user, days_back=1)

    assert millis(utc_now()) - min(c["startTimestamp"] for c in fake.p2p_requests) > 178 * DAY_MS


def test_a_busy_month_is_read_page_by_page(client, db, user, fake):
    for n in range(205):
        fake.add_p2p(f"3{n:05d}", "BUY", "1", "281", days_ago(5) + timedelta(minutes=n))

    assert imported(client, user)["imported"] == 205

    pages = [c["page"] for c in fake.p2p_requests if c["tradeType"] == "BUY"]
    assert pages[-3:] == [1, 2, 3]
    assert len(stored(db, user)) == 205


def test_pages_without_end_are_cut_off_and_reported(client, db, user, fake, monkeypatch):
    monkeypatch.setattr(p2p, "P2P_MAX_PAGES", 2)
    for n in range(250):
        fake.add_p2p(f"3{n:05d}", "BUY", "1", "281", days_ago(5) + timedelta(minutes=n))

    body = imported(client, user)

    assert body["status"] == "partial" and body["unavailable"] == ["p2p"]
    assert body["imported"] == 200  # what was read is kept


@pytest.mark.parametrize("binance, ours", [
    ("COMPLETED", "completed"), ("CANCELLED", "cancelled"), ("CANCELLED_BY_SYSTEM", "cancelled"),
    ("PENDING", "pending"), ("TRADING", "pending"), ("BUYER_PAYED", "pending"), ("DISTRIBUTING", "pending"),
    ("IN_APPEAL", "pending"), ("SOMETHING_NEW", "pending"), (None, "pending"),
])
def test_order_states(binance, ours):
    record = p2p.api_record({
        "orderNumber": "1", "tradeType": "BUY", "asset": "USDT", "fiat": "PKR", "amount": "1", "totalPrice": "281",
        "orderStatus": binance, "createTime": 1_760_000_000_000,
    })

    assert record["status"] == ours
    assert (record["completed_at"] is not None) == (ours == "completed")


def test_a_pending_order_is_read_again_until_it_is_settled(client, db, user, fake):
    order = fake.add_p2p("200001", "BUY", "100", "28150", days_ago(60), status="BUYER_PAYED")
    imported(client, user)
    assert [row.status for row in stored(db, user)] == ["pending"]
    assert client.get(URL, params={"status": "completed"}, headers=user.headers).json()["data"]["transfers"] == []

    order["orderStatus"] = "COMPLETED"
    body = imported(client, user, days_back=1)

    assert (body["imported"], body["updated"]) == (0, 1)
    (row,) = stored(db, user)
    assert row.status == "completed" and row.completed_at == row.occurred_at


def test_importing_again_changes_nothing(client, db, user, fake):
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(9), commission="0.5")
    imported(client, user)

    body = imported(client, user)

    assert (body["imported"], body["updated"], body["unchanged"]) == (0, 0, 1)
    assert len(stored(db, user)) == 1


@pytest.mark.parametrize("broken", [
    {"orderNumber": None}, {"tradeType": "SWAP"}, {"asset": ""}, {"fiat": "P"}, {"amount": "0"}, {"amount": "many"},
    {"totalPrice": "-1"}, {"totalPrice": None}, {"createTime": None}, {"commission": "x"}, {"commission": "100"},
])
def test_an_unusable_order_is_skipped_and_counted(client, db, user, fake, broken):
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(9))
    row = {**fake.add_p2p("200002", "BUY", "100", "28150", days_ago(8)), **broken}
    fake.p2p_orders.pop()
    fake.get_c2c_trade_history = lambda **params: {
        "code": "000000", "success": True,
        "data": [*fake.p2p_orders, row, "junk"] if params["tradeType"] == "BUY" and params["page"] == 1 else [],
    }

    body = imported(client, user)

    assert body["status"] == "success"
    assert body["skipped_records"] == 2 * 6  # the bad order and the junk, once per window of this fake
    assert [r.external_id for r in stored(db, user)] == ["200001"]


@pytest.mark.parametrize("answer", [
    {"code": "100001", "message": "no", "data": [], "success": False},
    {"code": "000000", "success": False, "data": []},
    {"code": "000000", "success": True, "data": "text"},
    [], None,
])
def test_an_answer_that_is_not_a_history_leaves_the_rest_of_the_import_standing(client, db, user, fake, answer):
    fake.add_deposit("d1", "USDT", "5", days_ago(3))
    fake.get_c2c_trade_history = lambda **params: answer

    body = imported(client, user)

    assert body["status"] == "partial" and body["unavailable"] == ["p2p"]
    assert [row.external_id for row in stored(db, user)] == ["d1"]


def test_a_p2p_failure_does_not_move_either_window(client, db, user, fake):
    fake.fail("get_c2c_trade_history", binance_error(-2015, "no permission"))
    assert imported(client, user)["status"] == "partial"

    data = client.get(URL, headers=user.headers).json()["data"]
    assert data["last_import"]["status"] == "success"
    assert data["last_p2p_import"]["status"] == "failed" and data["last_p2p_import"]["error"] == "p2p"
    # Deposits go on from here; P2P is still to be read from the start.
    now = utc_now()
    assert ledger.sync_window_start(db, user.id, now) > now - timedelta(days=8)
    assert p2p.window_start(db, user.id, now) == now - timedelta(days=p2p.P2P_MAX_DAYS)


def test_p2p_alone_answering_is_a_partial_import(client, db, user, fake):
    fake.fail("get_deposit_history", RuntimeError("down"))
    fake.fail("get_withdraw_history", RuntimeError("down"))
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(9))

    body = imported(client, user)

    assert body["status"] == "partial" and body["unavailable"] == ["deposits", "withdrawals"]
    assert body["imported"] == 1


def test_the_testnet_has_no_p2p(client, db, user, exchange):
    fake = exchange.connect(user, FakeBinance(), testnet=True)

    assert_error(run_import(client, user), 409, "BINANCE_TESTNET_UNSUPPORTED")
    assert fake.p2p_requests == []


def test_the_scheduler_and_the_budget_know_what_a_p2p_read_weighs():
    from services.binance.budget import weight_of

    assert weight_of("get_c2c_trade_history", {}) == 1


# ── The exported file ───────────────────────────────────────────────────────

HEADER = ("Order Number,Order Type,Asset Type,Fiat Type,Total Price,Price,Quantity,Exchange rate,"
          "Couterparty,Status,Created Time")


def line(number="90000001", side="Buy", quantity_="100", total="22000", when=None, status="Completed",
         asset_="USDT", fiat="PKR") -> str:
    when = when or days_ago(400)
    return f"{number},{side},{asset_},{fiat},{total},220,{quantity_},1,Someone Private,{status},{when:%Y-%m-%d %H:%M:%S}"


def upload(client, account, *lines, header=HEADER, **options):
    return client.post(FILE_URL, json={"csv": "\n".join([header, *lines]), **options}, headers=account.headers)


def test_a_file_fills_in_the_older_orders_and_holdings_follow(client, db, user):
    # +100 bought, -30 sold, a cancelled order moves nothing: 70 USDT held.
    response = upload(
        client, user, line("90000001", "Buy", "100", '"22,000.00"', days_ago(400)),
        line("90000002", "Sell", "30", "6900", days_ago(390)),
        line("90000003", "Buy", "500", "110000", days_ago(380), status="Cancelled"),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["imported"], body["updated"], body["unchanged"], body["invalid_rows"]) == (3, 0, 0, 0)
    assert body["holdings"]["mode"] == "ledger" and body["holdings"]["updated"] is True
    buy, sale, cancelled = stored(db, user)
    assert (buy.kind, buy.source, buy.external_id) == ("p2p", "binance_p2p", "90000001")
    assert (buy.fiat_currency, buy.fiat_amount, buy.occurred_at) == ("PKR", Decimal("22000"), days_ago(400))
    assert sale.direction == "withdrawal" and cancelled.status == "cancelled"
    assert quantity(db, user, "USDT") == Decimal("70")

    # The account is still one whose holdings follow its own records.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "50", days_ago(5))
    assert quantity(db, user, "USDT") == Decimal("20") and quantity(db, user, "BTC") == Decimal("1")
    data = client.get(URL, headers=user.headers).json()["data"]
    assert data["last_p2p_import"]["source"] == "csv" and data["last_p2p_import"]["imported_new"] == 3


def test_an_order_moves_the_balance_only_once_completed(client, db, user):
    upload(client, user, line(status="Pending"))
    assert [row.status for row in stored(db, user)] == ["pending"]
    assert not quantity(db, user, "USDT")

    body = upload(client, user, line(status="Completed")).json()

    assert (body["imported"], body["updated"]) == (0, 1) and body["holdings"]["updated"] is True
    assert quantity(db, user, "USDT") == Decimal("100")


def test_the_file_header_may_vary_and_fees_are_read(client, db, user):
    header = "\ufefforder number;ORDER TYPE;Asset  Type;fiat_type;Total Price;Quantity;Maker Fee;Taker Fee;status;Created Time(UTC)"
    row = "90000001;SELL;usdt;pkr;22000 PKR;100 USDT;;0.25;COMPLETED;2025-03-01 10:00:00"

    response = upload(client, user, row, header=header)

    assert response.status_code == 200, response.text
    (sale,) = stored(db, user)
    assert (sale.amount, sale.fee, sale.fiat_amount) == (Decimal("100"), Decimal("0.25"), Decimal("22000"))
    assert sale.occurred_at == datetime(2025, 3, 1, 10)


def test_a_raw_csv_body_is_accepted(client, db, user):
    response = client.post(
        FILE_URL, content=f"{HEADER}\n{line()}\n", headers={**user.headers, "Content-Type": "text/csv"},
    )

    assert response.status_code == 200, response.text
    assert len(stored(db, user)) == 1


def test_an_order_in_both_is_stored_once_and_binance_has_the_last_word(client, db, user, fake):
    when = days_ago(20)
    # The file (rounded, an hour off) arrives first, then Binance reports it.
    assert upload(client, user, line("200001", "Buy", "100", "28000", when + timedelta(hours=1))).status_code == 200
    fake.add_p2p("200001", "BUY", "100", "28150", when, commission="0.5")

    body = imported(client, user)

    assert (body["imported"], body["updated"]) == (0, 1)
    (row,) = stored(db, user)
    assert (row.amount, row.fiat_amount, row.occurred_at) == (Decimal("99.5"), Decimal("28150"), when)
    assert row.usd_value == Decimal("99.5") and row.source_status == "COMPLETED"

    # The same file again changes nothing Binance reported.
    again = upload(client, user, line("200001", "Buy", "7", "1", days_ago(300), status="Cancelled")).json()
    assert (again["imported"], again["updated"], again["unchanged"]) == (0, 0, 1)
    (row,) = stored(db, user)
    assert (row.amount, row.status, row.occurred_at) == (Decimal("99.5"), "completed", when)


def test_a_dry_run_reports_and_writes_nothing(client, db, user):
    body = upload(client, user, line("90000001"), line("90000002"), dry_run=True).json()

    assert body["dry_run"] is True and body["valid"] is True and body["would_import"] == 2
    assert stored(db, user) == [] and quantity(db, user, "USDT") is None
    assert db.query(ImportRun).count() == 0


def test_bad_rows_block_the_file_unless_skipped(client, db, user):
    rows = [
        line("90000001"),
        line("2.04E+19"),                         # a spreadsheet ate the order number
        line("90000003", side="Swap"),
        line("90000004", quantity_="many"),
        line("90000005", fiat="R$"),
        line("90000006", status=""),
        line("90000007") + ",extra",
        line("90000008").rsplit(",", 1)[0] + ",yesterday",
        line("90000009", total="0"),
    ]

    error = assert_error(upload(client, user, *rows), 422, "VALIDATION_ERROR")

    assert error["details"]["invalid_rows"] == 8
    assert [(e["row"], e["field"]) for e in error["details"]["errors"]] == [
        (2, "order_number"), (3, "order_type"), (4, "quantity"), (5, "fiat"), (6, "status"), (7, None),
        (8, "created_time"), (9, "total_price"),
    ]
    assert stored(db, user) == []

    body = upload(client, user, *rows, skip_invalid=True).json()
    assert body["imported"] == 1 and body["valid"] is False
    assert db.query(ImportRun).order_by(ImportRun.id.desc()).first().status == "partial"


def test_a_file_that_is_not_a_p2p_history_is_refused(client, db, user):
    error = assert_error(upload(client, user, "1,2", header="Date,Someone Private"), 422, "VALIDATION_ERROR")

    assert "order_number" in error["message"]
    assert_error(upload(client, user), 422, "VALIDATION_ERROR")            # a header and nothing else
    assert_error(client.post(FILE_URL, json={"csv": ""}, headers=user.headers), 422, "VALIDATION_ERROR")
    # Nothing of the file is kept with the failed runs or in the audit log.
    kept = [run.error_message for run in db.query(ImportRun).all()] + [
        f"{entry.action_description} {entry.error_message}" for entry in db.query(AuditLog).all()
    ]
    assert kept and not any("Private" in (text or "") for text in kept)


def test_file_limits(client, db, user, monkeypatch):
    from services.ledger import csv_import

    monkeypatch.setattr(csv_import, "MAX_CSV_ROWS", 2)
    assert_error(upload(client, user, *(line(f"9000000{n}") for n in range(3))), 413, "PAYLOAD_TOO_LARGE")
    monkeypatch.setattr(ledger, "MAX_MANUAL_TRANSFERS", 1)
    assert_error(upload(client, user, line("90000001"), line("90000002")), 422, "VALIDATION_ERROR")
    assert stored(db, user) == []

    monkeypatch.setattr(transfers_api, "CSV_IMPORTS_PER_MINUTE", 2)
    assert_error(upload(client, user, line("90000001")), 429, "RATE_LIMITED")


def test_a_wrong_order_from_a_file_can_be_deleted_but_not_one_from_binance(client, db, user, fake):
    fake.add_p2p("200001", "BUY", "100", "28150", days_ago(9))
    imported(client, user)
    upload(client, user, line("90000001"))
    listed = {t["external_id"]: t for t in client.get(URL, headers=user.headers).json()["data"]["transfers"]}
    from_file, from_binance = listed["90000001"], listed["200001"]
    assert (from_file["editable"], from_file["deletable"]) == (False, True)
    assert (from_binance["editable"], from_binance["deletable"]) == (False, False)

    change = manual_transfer("USDT", "deposit", "1", days_ago(1))
    for transfer in (from_file, from_binance):
        assert_error(client.put(f"{MANUAL_URL}/{transfer['id']}", json=change, headers=user.headers),
                     409, "IMPORTED_RECORD_READ_ONLY")
    assert_error(client.delete(f"{MANUAL_URL}/{from_binance['id']}", headers=user.headers),
                 409, "IMPORTED_RECORD_READ_ONLY")
    assert client.delete(f"{MANUAL_URL}/{from_file['id']}", headers=user.headers).status_code == 200
    assert [row.external_id for row in stored(db, user)] == ["200001"]


# ── By hand ─────────────────────────────────────────────────────────────────

def test_a_p2p_order_can_be_recorded_by_hand(client, db, user):
    transfer = post_transfer(client, user, "USDT", "deposit", "100", days_ago(5),
                             kind="p2p", fiat_currency="pkr", fiat_amount="28150.50")

    assert (transfer["kind"], transfer["fiat_currency"], transfer["editable"]) == ("p2p", "PKR", True)
    assert_money(transfer["fiat_amount"], "28150.50")
    assert quantity(db, user, "USDT") == Decimal("100")

    # Editing replaces every field: a plain transfer has no fiat.
    response = client.put(f"{MANUAL_URL}/{transfer['id']}", json=manual_transfer("USDT", "deposit", "90", days_ago(5)),
                          headers=user.headers)
    assert response.status_code == 200, response.text
    changed = response.json()["transfer"]
    assert (changed["kind"], changed["fiat_currency"], changed["fiat_amount"]) == ("transfer", None, None)
    assert quantity(db, user, "USDT") == Decimal("90")


@pytest.mark.parametrize("extra, fields", [
    ({"kind": "p2p"}, {"fiat_currency", "fiat_amount"}),
    ({"kind": "p2p", "fiat_currency": "PKR"}, {"fiat_amount"}),
    ({"kind": "p2p", "fiat_amount": "5"}, {"fiat_currency"}),
    ({"kind": "p2p", "fiat_currency": "R$", "fiat_amount": "5"}, {"fiat_currency"}),
    ({"kind": "p2p", "fiat_currency": "ABCDEFGHIJK", "fiat_amount": "5"}, {"fiat_currency"}),
    ({"kind": "p2p", "fiat_currency": "PKR", "fiat_amount": "0"}, {"fiat_amount"}),
    ({"kind": "p2p", "fiat_currency": "PKR", "fiat_amount": "-5"}, {"fiat_amount"}),
    ({"kind": "p2p", "fiat_currency": "PKR", "fiat_amount": "NaN"}, {"fiat_amount"}),
    ({"kind": "p2p", "fiat_currency": "PKR", "fiat_amount": "1" + "0" * 16}, {"fiat_amount"}),
    ({"fiat_currency": "PKR", "fiat_amount": "5"}, {"fiat_currency", "fiat_amount"}),
    ({"kind": "opening"}, {"kind"}),
    ({"kind": "gift"}, {"kind"}),
])
def test_what_a_manual_p2p_order_must_carry(client, db, user, extra, fields):
    response = client.post(MANUAL_URL, json=manual_transfer("USDT", "deposit", "100", days_ago(5), **extra),
                           headers=user.headers)

    assert set(field_errors(response)) == fields
    assert stored(db, user) == []


def test_the_list_filters_by_kind(client, user):
    post_transfer(client, user, "USDT", "deposit", "10", days_ago(5))
    post_transfer(client, user, "USDT", "deposit", "20", days_ago(4), kind="p2p", fiat_currency="PKR", fiat_amount="5")
    set_opening(client, user, "USDT", "30")

    for kind, amount in (("transfer", "10"), ("p2p", "20"), ("opening", "30")):
        data = client.get(URL, params={"kind": kind}, headers=user.headers).json()["data"]
        (transfer,) = data["transfers"]
        assert transfer["kind"] == kind and data["filters"]["kind"] == kind
        assert_money(transfer["amount"], amount)
    assert_error(client.get(URL, params={"kind": "gift"}, headers=user.headers), 422, "VALIDATION_ERROR")


# ── Opening balances ────────────────────────────────────────────────────────

def put_opening(client, account, asset_, amount, **extra):
    return client.put(OPENING_URL, json={"asset": asset_, "amount": amount, **extra}, headers=account.headers)


def set_opening(client, account, asset_, amount, **extra) -> dict:
    response = put_opening(client, account, asset_, amount, **extra)
    assert response.status_code == 200, response.text
    return response.json()


def test_an_opening_balance_is_set_replaced_and_deleted(client, db, user):
    # Spent 300 USDT that no record explains: with 1000 at the start, 700 are left.
    post_trade(client, user, "BTCUSDT", "BUY", "3", "100", days_ago(10))
    assert quantity(db, user, "USDT") in (None, Decimal("0"))

    first = set_opening(client, user, "usdt", "1000")

    assert first["created"] is True and first["auto_dated"] is True and first["holdings"]["updated"] is True
    transfer = first["transfer"]
    assert (transfer["kind"], transfer["direction"], transfer["source"]) == ("opening", "deposit", "manual")
    assert transfer["occurred_at"] == (days_ago(10) - timedelta(seconds=1)).isoformat() + "Z"
    assert_money(transfer["usd_value"], "1000")
    assert quantity(db, user, "USDT") == Decimal("700")

    second = set_opening(client, user, "USDT", "400")
    assert second["created"] is False and second["transfer"]["id"] == transfer["id"]
    assert len(stored(db, user)) == 1 and quantity(db, user, "USDT") == Decimal("100")

    response = client.delete(OPENING_URL, params={"asset": "usdt"}, headers=user.headers)
    assert response.status_code == 200, response.text
    assert stored(db, user) == [] and quantity(db, user, "USDT") == Decimal("0")
    assert_error(client.delete(OPENING_URL, params={"asset": "USDT"}, headers=user.headers), 404, "NOT_FOUND")


def test_an_opening_balance_without_any_history_is_dated_now(client, user):
    moment = datetime.fromisoformat(set_opening(client, user, "USDT", "5")["transfer"]["occurred_at"].rstrip("Z"))

    assert abs(utc_now() - moment) < timedelta(minutes=1)


def test_the_date_may_not_be_after_the_first_record(client, db, user):
    post_transfer(client, user, "USDT", "deposit", "5", days_ago(10))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "1", days_ago(20))

    error = assert_error(put_opening(client, user, "USDT", "9", occurred_at=iso(days_ago(15))), 422, "VALIDATION_ERROR")

    assert error["details"]["first_record_at"] == days_ago(20).isoformat() + "Z"
    assert set_opening(client, user, "USDT", "9", occurred_at=iso(days_ago(20)))["auto_dated"] is False
    assert set_opening(client, user, "USDT", "9", occurred_at=iso(days_ago(30)))["transfer"]["occurred_at"] == (
        days_ago(30).isoformat() + "Z"
    )
    # Another opening balance is not a record that limits this one.
    assert put_opening(client, user, "BTC", "1", occurred_at=iso(days_ago(25))).status_code == 200


@pytest.mark.parametrize("older", ["manual trade", "manual transfer", "p2p file", "binance"])
def test_an_undated_opening_balance_stays_first_when_older_history_arrives(client, db, user, exchange, older):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(10))
    set_opening(client, user, "USDT", "1000")
    dated = set_opening(client, user, "ETH", "2", occurred_at=iso(days_ago(12)))["transfer"]["occurred_at"]

    when = days_ago(100)
    if older == "manual trade":
        post_trade(client, user, "BTCUSDT", "BUY", "1", "100", when)
    elif older == "manual transfer":
        post_transfer(client, user, "USDT", "deposit", "1", when)
    elif older == "p2p file":
        assert upload(client, user, line(when=when)).status_code == 200
    else:
        fake = exchange.connect(user, FakeBinance())
        fake.add_p2p("200001", "BUY", "100", "28150", when)
        assert imported(client, user)["imported"] == 1

    openings = {row.usd_value == Decimal("1000"): row for row in stored(db, user, kind="opening")}
    assert openings[True].occurred_at == openings[True].completed_at == when - timedelta(seconds=1)
    assert openings[False].occurred_at.isoformat() + "Z" == dated  # the user's own date is theirs


def test_what_a_coin_was_worth_follows_the_date_unless_the_user_said(client, db, user):
    # BTC was 100 a hundred days ago and 500 ten days ago.
    price_point(db, "BTC", "100", days_ago(100))
    price_point(db, "BTC", "500", days_ago(10))
    price_point(db, "ETH", "10", days_ago(100))
    post_transfer(client, user, "USDT", "deposit", "1", days_ago(10))
    assert_money(set_opening(client, user, "BTC", "2")["transfer"]["usd_value"], "1000")
    assert_money(set_opening(client, user, "ETH", "3", usd_value="77")["transfer"]["usd_value"], "77")

    post_transfer(client, user, "USDT", "deposit", "1", days_ago(100))

    values = {row.asset.symbol: row.usd_value for row in stored(db, user, kind="opening")}
    assert values == {"BTC": Decimal("200"), "ETH": Decimal("77")}


def test_opening_balance_validation(client, db, user):
    assert set(field_errors(put_opening(client, user, "US DT", "-1"))) == {"asset", "amount"}
    assert set(field_errors(put_opening(client, user, "USDT", "5", usd_value="4"))) == {"usd_value"}
    assert set(field_errors(put_opening(client, user, "USDT", "5", occurred_at="soon"))) == {"occurred_at"}
    assert stored(db, user) == []


def test_an_opening_balance_cannot_be_turned_into_something_else(client, db, user):
    opening = set_opening(client, user, "USDT", "5")["transfer"]
    assert opening["editable"] is False and opening["deletable"] is True

    response = client.put(f"{MANUAL_URL}/{opening['id']}", headers=user.headers,
                          json=manual_transfer("BTC", "withdrawal", "1", days_ago(1)))

    assert_error(response, 409, "OPENING_BALANCE_READ_ONLY")
    (row,) = stored(db, user)
    assert (row.kind, row.direction, row.amount) == ("opening", "deposit", Decimal("5"))


# ── Who may do what ─────────────────────────────────────────────────────────

def test_accounts_do_not_see_or_touch_each_other(client, db, user, other_user, exchange):
    for account in (user, other_user):  # the same order number in two accounts
        exchange.connect(account, FakeBinance()).add_p2p("200001", "BUY", "100", "28150", days_ago(9))
        assert imported(client, account)["imported"] == 1
    set_opening(client, user, "USDT", "5")

    assert len(stored(db, user)) == 2 and len(stored(db, other_user)) == 1
    assert_error(client.delete(OPENING_URL, params={"asset": "USDT"}, headers=other_user.headers), 404, "NOT_FOUND")
    set_opening(client, other_user, "USDT", "6")
    assert [row.amount for row in stored(db, user, kind="opening")] == [Decimal("5")]


def test_guests_and_strangers_cannot_write(client, db, guest_headers):
    calls = [
        ("post", FILE_URL, {"json": {"csv": f"{HEADER}\n{line()}"}}),
        ("put", OPENING_URL, {"json": {"asset": "USDT", "amount": "5"}}),
        ("delete", OPENING_URL, {"params": {"asset": "USDT"}}),
    ]
    for method, url, body in calls:
        assert_error(client.request(method, url, headers=guest_headers, **body), 403, "GUEST_RESTRICTED")
        assert client.request(method, url, **body).status_code in (401, 403)
    assert db.query(Transfer).count() == 0


# ── Exports ─────────────────────────────────────────────────────────────────

def test_the_tax_export_names_p2p_orders_and_opening_balances(client, user):
    post_transfer(client, user, "USDT", "deposit", "100", days_ago(9), kind="p2p", fiat_currency="PKR", fiat_amount="28150")
    post_transfer(client, user, "USDT", "withdrawal", "40", days_ago(8), kind="p2p", fiat_currency="PKR",
                  fiat_amount="11300", fee="0.1")
    post_transfer(client, user, "USDT", "withdrawal", "5", days_ago(7))
    set_opening(client, user, "USDT", "7")

    response = client.get("/api/export/tax", headers=user.headers)

    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert [(r["record_type"], r["side"], r["fiat_currency"]) for r in rows] == [
        ("OPENING_BALANCE", "", ""), ("P2P_BUY", "BUY", "PKR"), ("P2P_SELL", "SELL", "PKR"), ("WITHDRAWAL", "", ""),
    ]
    assert [Decimal(r["fiat_amount"]) for r in rows[1:3]] == [Decimal("28150"), Decimal("11300")]
    assert rows[3]["fiat_amount"] == "" and all(r["quote_amount"] == "" for r in rows)


def test_the_account_export_carries_the_kind_and_the_fiat(client, user):
    post_transfer(client, user, "USDT", "deposit", "100", days_ago(9), kind="p2p", fiat_currency="PKR", fiat_amount="28150")

    (transfer,) = json.loads(client.get("/api/account/export", headers=user.headers).text)["data"]["transfers"]

    assert (transfer["kind"], transfer["fiat_currency"]) == ("p2p", "PKR")
    assert Decimal(transfer["fiat_amount"]) == Decimal("28150")
