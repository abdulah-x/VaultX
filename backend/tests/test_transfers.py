"""Deposits and withdrawals: manual entry, the list and its totals, and the
Binance import (through a fake client; nothing here reaches Binance)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from api import transfers as transfers_api
from database.models import AuditLog, Holding, ImportRun, Trade, Transfer
from services.ledger import transfers as ledger
from services.ledger.import_runs import KIND_TRANSFERS, record_import_run

from tests.support import (
    assert_error, assert_money, days_ago, exchange_transfer, iso, manual_transfer, post_trade, post_transfer,
    price_point,
)

URL = "/api/transfers"
MANUAL_URL = "/api/transfers/manual"
IMPORT_URL = "/api/transfers/import"


def create(client, account, body):
    return client.post(MANUAL_URL, json=body, headers=account.headers)


def listing(client, account, **params) -> dict:
    response = client.get(URL, params=params, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def stored(db, account) -> list:
    db.expire_all()
    return db.query(Transfer).filter(Transfer.user_id == account.id).order_by(Transfer.id).all()


def comparable(transfer: dict) -> dict:
    """A transfer payload with its amounts as numbers ("0" and "0.00000000" are the same fee)."""
    return {
        key: Decimal(value) if key in ("amount", "fee", "usd_value") and value is not None else value
        for key, value in transfer.items()
    }


def field_errors(response) -> dict:
    error = assert_error(response, 422, "VALIDATION_ERROR")
    return {e["field"]: e["message"] for e in error["details"]["errors"]}


# ── Recording a transfer by hand ────────────────────────────────────────────

def test_a_manual_deposit_is_stored_as_entered(client, db, user):
    when = days_ago(5)

    response = create(client, user, manual_transfer(
        "btc", "Deposit", "0.12345678", when, fee="0.0001", network="BTC", tx_id="abc123", notes=" from cold storage ",
    ))

    assert response.status_code == 201
    body = response.json()
    assert body["success"] is True
    transfer = body["transfer"]
    assert transfer["asset"] == "BTC" and transfer["direction"] == "deposit"
    assert_money(transfer["amount"], "0.12345678")
    assert_money(transfer["fee"], "0.0001")
    assert transfer["fee_asset"] == "BTC"
    assert transfer["network"] == "BTC" and transfer["tx_id"] == "abc123"
    assert transfer["notes"] == "from cold storage"
    assert transfer["source"] == "manual" and transfer["editable"] is True
    assert transfer["occurred_at"] == when.isoformat() + "Z"
    # A transfer with no status given is a completed one, completed when it happened.
    assert transfer["status"] == "completed" and transfer["completed_at"] == transfer["occurred_at"]
    assert transfer["usd_value"] is None  # no price is stored around that time

    (row,) = stored(db, user)
    assert row.id == transfer["id"] and row.amount == Decimal("0.12345678") and row.fee == Decimal("0.0001")
    assert row.source == "manual" and row.external_id


def test_a_transfer_without_a_fee_names_no_fee_asset(client, user):
    transfer = post_transfer(client, user, "ETH", "withdrawal", "2", days_ago(2))

    assert_money(transfer["fee"], "0")
    assert transfer["fee_asset"] is None
    assert transfer["direction"] == "withdrawal"


def test_a_pending_transfer_has_no_completion_time(client, user):
    transfer = post_transfer(client, user, "ETH", "withdrawal", "2", days_ago(2), status="Pending")

    assert transfer["status"] == "pending" and transfer["completed_at"] is None


def test_an_explicit_completion_time_is_kept(client, user):
    sent, arrived = days_ago(4, hour=9), days_ago(4, hour=11)

    transfer = post_transfer(client, user, "ETH", "deposit", "2", sent, completed_at=iso(arrived))

    assert transfer["occurred_at"] == sent.isoformat() + "Z"
    assert transfer["completed_at"] == arrived.isoformat() + "Z"


def test_times_with_an_offset_or_as_a_unix_timestamp_are_read_as_utc(client, user):
    moment = days_ago(6, hour=14)
    with_offset = (moment + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S") + "+02:00"
    epoch = int(moment.replace(tzinfo=timezone.utc).timestamp())

    first = create(client, user, {**manual_transfer("BTC", "deposit", "1", moment), "occurred_at": with_offset})
    second = create(client, user, {**manual_transfer("ETH", "deposit", "1", moment), "occurred_at": epoch})

    assert first.status_code == second.status_code == 201
    first, second = first.json()["transfer"], second.json()["transfer"]

    assert first["occurred_at"] == second["occurred_at"] == moment.isoformat() + "Z"


def test_the_usd_value_comes_from_the_stored_price_nearest_the_transfer(client, db, user):
    when = days_ago(10)
    price_point(db, "BTC", "40000", when - timedelta(hours=30))
    price_point(db, "BTC", "41000", when + timedelta(hours=2))

    transfer = post_transfer(client, user, "BTC", "deposit", "0.5", when)

    assert_money(transfer["usd_value"], "20500")  # 0.5 x 41000, the closer of the two prices


def test_a_price_more_than_two_days_away_is_not_used(client, db, user):
    when = days_ago(10)
    price_point(db, "BTC", "40000", when - timedelta(hours=49))

    transfer = post_transfer(client, user, "BTC", "deposit", "0.5", when)

    assert transfer["usd_value"] is None


def test_a_usd_value_given_by_the_caller_wins_over_the_price_history(client, db, user):
    when = days_ago(10)
    price_point(db, "BTC", "40000", when)

    transfer = post_transfer(client, user, "BTC", "deposit", "0.5", when, usd_value="19999.99")

    assert_money(transfer["usd_value"], "19999.99")


def test_a_usd_stablecoin_is_worth_its_face_value(client, user):
    transfer = post_transfer(client, user, "USDT", "deposit", "250.5", days_ago(3))

    assert_money(transfer["usd_value"], "250.5")


def test_recording_a_transfer_is_audited(client, db, user):
    transfer = post_transfer(client, user, "BTC", "deposit", "1", days_ago(3))

    entry = db.query(AuditLog).filter(AuditLog.action_type == "manual_transfer_create").one()
    assert entry.user_id == user.id and entry.entity_type == "transfer" and entry.entity_id == transfer["id"]
    assert "deposit" in entry.action_description and "BTC" in entry.action_description


@pytest.mark.parametrize("changes, field", [
    ({"asset": "BTC-USD"}, "asset"),
    ({"asset": "   "}, "asset"),
    ({"asset": "ABCDEFGHIJKLMNOP"}, "asset"),  # 16 characters
    ({"direction": "sideways"}, "direction"),
    ({"amount": "0"}, "amount"),
    ({"amount": "-1"}, "amount"),
    ({"amount": "1e5"}, "amount"),
    ({"amount": "NaN"}, "amount"),
    ({"amount": ""}, "amount"),
    ({"amount": "0.123456789"}, "amount"),  # nine decimal places
    ({"amount": "1000000000000"}, "amount"),  # does not fit DECIMAL(20, 8)
    ({"fee": "-0.1"}, "fee"),
    ({"occurred_at": "yesterday"}, "occurred_at"),
    ({"occurred_at": "2999-01-01T00:00:00Z"}, "occurred_at"),
    ({"occurred_at": "1999-01-01T00:00:00Z"}, "occurred_at"),
    ({"status": "done"}, "status"),
    ({"completed_at": "2020-01-01T00:00:00Z"}, "completed_at"),  # before occurred_at
    ({"usd_value": "-5"}, "usd_value"),
    ({"network": "n" * 51}, "network"),
    ({"tx_id": "t" * 256}, "tx_id"),
    ({"notes": "n" * 2001}, "notes"),
])
def test_an_invalid_transfer_is_refused_and_names_the_field(client, db, user, changes, field):
    body = manual_transfer("BTC", "deposit", "1", days_ago(3))
    body.update(changes)

    errors = field_errors(create(client, user, body))

    assert list(errors) == [field]
    assert stored(db, user) == []


def test_every_problem_is_reported_at_once(client, user):
    body = manual_transfer("BTC!", "up", "nothing", days_ago(3), status="maybe")

    errors = field_errors(create(client, user, body))

    assert set(errors) == {"asset", "direction", "amount", "status"}


def test_a_missing_required_field_is_a_validation_error(client, user):
    body = manual_transfer("BTC", "deposit", "1", days_ago(3))
    del body["asset"]

    error = assert_error(create(client, user, body), 422, "VALIDATION_ERROR")

    assert "asset" in str(error["details"])


def test_recording_a_transfer_needs_a_signed_in_user(client, db):
    response = client.post(MANUAL_URL, json=manual_transfer("BTC", "deposit", "1", days_ago(3)))

    assert_error(response, 401, "AUTH_ERROR")
    assert_error(client.get(URL), 401, "AUTH_ERROR")
    assert db.query(Transfer).count() == 0


# ── Duplicates ──────────────────────────────────────────────────────────────

def test_an_identical_transfer_is_refused_unless_it_is_declared_separate(client, db, user):
    when = days_ago(3)
    first = post_transfer(client, user, "BTC", "deposit", "1", when)

    again = create(client, user, manual_transfer("BTC", "deposit", "1.00000000", when, notes="typed twice"))

    error = assert_error(again, 409, "DUPLICATE_TRANSFER")
    assert error["details"]["existing_transfer_ids"] == [first["id"]]
    assert len(stored(db, user)) == 1

    declared = create(client, user, manual_transfer("BTC", "deposit", "1", when, allow_duplicate=True))

    assert declared.status_code == 201
    assert len(stored(db, user)) == 2


@pytest.mark.parametrize("changes", [
    {"asset": "ETH"},
    {"direction": "withdrawal"},
    {"amount": "1.00000001"},
    {"occurred_at": "later"},
])
def test_a_transfer_that_differs_in_one_respect_is_not_a_duplicate(client, db, user, changes):
    when = days_ago(3)
    post_transfer(client, user, "BTC", "deposit", "1", when)
    body = manual_transfer("BTC", "deposit", "1", when)
    body.update(changes)
    if changes.get("occurred_at") == "later":
        body["occurred_at"] = iso(when + timedelta(seconds=1))

    assert create(client, user, body).status_code == 201
    assert len(stored(db, user)) == 2


def test_a_transfer_the_exchange_already_reported_counts_as_a_duplicate(client, db, user):
    when = days_ago(3)
    imported = exchange_transfer(db, user, "BTC", "deposit", "1", when)

    response = create(client, user, manual_transfer("BTC", "deposit", "1", when))

    error = assert_error(response, 409, "DUPLICATE_TRANSFER")
    assert error["details"]["existing_transfer_ids"] == [imported.id]


def test_somebody_elses_identical_transfer_is_not_a_duplicate(client, db, user, other_user):
    when = days_ago(3)
    post_transfer(client, other_user, "BTC", "deposit", "1", when)

    post_transfer(client, user, "BTC", "deposit", "1", when)

    assert len(stored(db, user)) == 1 and len(stored(db, other_user)) == 1


# ── The list ────────────────────────────────────────────────────────────────

def test_the_list_is_newest_first_with_totals_per_direction(client, db, user):
    price_point(db, "BTC", "100", days_ago(9))
    post_transfer(client, user, "BTC", "deposit", "2", days_ago(9))                  # worth 200
    post_transfer(client, user, "USDT", "deposit", "50", days_ago(7))                # worth 50
    post_transfer(client, user, "XYZ", "deposit", "5", days_ago(5))                  # no price
    post_transfer(client, user, "USDT", "withdrawal", "30.25", days_ago(3))          # worth 30.25

    data = listing(client, user)

    assert [(t["asset"], t["direction"]) for t in data["transfers"]] == [
        ("USDT", "withdrawal"), ("XYZ", "deposit"), ("USDT", "deposit"), ("BTC", "deposit"),
    ]
    deposits, withdrawals = data["summary"]["deposit"], data["summary"]["withdrawal"]
    assert deposits["count"] == 3 and deposits["without_usd_value"] == 1
    assert_money(deposits["usd_value"], "250")
    assert withdrawals["count"] == 1 and withdrawals["without_usd_value"] == 0
    assert_money(withdrawals["usd_value"], "30.25")
    assert data["pagination"] == {
        "total_count": 4, "page": 1, "page_size": 50, "total_pages": 1, "has_next": False, "has_previous": False,
    }
    assert data["last_import"] is None


def test_an_account_without_transfers_gets_an_empty_list(client, user):
    data = listing(client, user)

    assert data["transfers"] == []
    for direction in ("deposit", "withdrawal"):
        assert data["summary"][direction]["count"] == 0
        assert_money(data["summary"][direction]["usd_value"], "0")
    assert data["pagination"]["total_count"] == 0 and data["pagination"]["total_pages"] == 0


def test_the_list_is_paged_and_the_totals_cover_every_page(client, user):
    for day in range(5):
        post_transfer(client, user, "USDT", "deposit", str(10 + day), days_ago(10 - day))

    second = listing(client, user, page=2, page_size=2)

    assert [Decimal(t["amount"]) for t in second["transfers"]] == [Decimal("12"), Decimal("11")]
    assert second["pagination"] == {
        "total_count": 5, "page": 2, "page_size": 2, "total_pages": 3, "has_next": True, "has_previous": True,
    }
    assert second["summary"]["deposit"]["count"] == 5
    assert_money(second["summary"]["deposit"]["usd_value"], "60")
    assert listing(client, user, page=4, page_size=2)["transfers"] == []


def test_the_list_can_be_filtered(client, db, user):
    post_transfer(client, user, "BTC", "deposit", "1", days_ago(9))
    post_transfer(client, user, "ETH", "deposit", "2", days_ago(7), status="pending")
    post_transfer(client, user, "BTC", "withdrawal", "3", days_ago(5))
    exchange_transfer(db, user, "ETH", "withdrawal", "4", days_ago(3))

    def amounts(**params):
        data = listing(client, user, **params)
        assert data["pagination"]["total_count"] == len(data["transfers"])
        return sorted(int(Decimal(t["amount"])) for t in data["transfers"])

    assert amounts(direction="deposit") == [1, 2]
    assert amounts(asset="btc") == [1, 3]
    assert amounts(status="pending") == [2]
    assert amounts(source="binance") == [4]
    assert amounts(source="manual") == [1, 2, 3]
    assert amounts(direction="withdrawal", asset="ETH") == [4]
    # Dates are whole UTC days and the end date is included.
    day = lambda moment: moment.date().isoformat()
    assert amounts(start_date=day(days_ago(7)), end_date=day(days_ago(5))) == [2, 3]
    assert amounts(start_date=day(days_ago(3))) == [4]
    assert amounts(end_date=day(days_ago(8))) == [1]

    filters = listing(client, user, asset="btc", direction="deposit")["filters"]
    assert filters["asset"] == "BTC" and filters["direction"] == "deposit" and filters["status"] is None


@pytest.mark.parametrize("params", [
    {"direction": "sideways"},
    {"status": "done"},
    {"source": "kraken"},
    {"page": 0},
    {"page_size": 1001},
    {"start_date": "not-a-date"},
    {"start_date": "2026-03-02", "end_date": "2026-03-01"},
])
def test_bad_list_filters_are_validation_errors(client, user, params):
    assert_error(client.get(URL, params=params, headers=user.headers), 422, "VALIDATION_ERROR")


# ── Changing and deleting ───────────────────────────────────────────────────

def test_an_edit_replaces_every_field(client, db, user):
    when = days_ago(8)
    price_point(db, "ETH", "2000", when)
    original = post_transfer(
        client, user, "BTC", "deposit", "1", days_ago(9), fee="0.001", network="BTC", tx_id="abc", notes="first",
        usd_value="123",
    )

    response = client.put(
        f"{MANUAL_URL}/{original['id']}", json=manual_transfer("ETH", "withdrawal", "2.5", when, status="failed"),
        headers=user.headers,
    )

    assert response.status_code == 200
    changed = response.json()["transfer"]
    assert changed["id"] == original["id"]
    assert changed["asset"] == "ETH" and changed["direction"] == "withdrawal" and changed["status"] == "failed"
    assert_money(changed["amount"], "2.5")
    # Fields the edit left out are cleared, not kept from the old version.
    assert_money(changed["fee"], "0")
    assert changed["fee_asset"] is None and changed["network"] is None and changed["tx_id"] is None
    assert changed["notes"] is None and changed["completed_at"] is None
    assert_money(changed["usd_value"], "5000")  # priced again: 2.5 x 2000
    (row,) = stored(db, user)
    assert row.amount == Decimal("2.5") and row.status == "failed"
    (listed,) = listing(client, user)["transfers"]
    assert comparable(listed) == comparable(changed)


def test_an_edit_may_not_turn_a_transfer_into_a_copy_of_another(client, db, user):
    when = days_ago(4)
    first = post_transfer(client, user, "BTC", "deposit", "1", when)
    second = post_transfer(client, user, "BTC", "deposit", "2", when)
    url = f"{MANUAL_URL}/{second['id']}"

    refused = client.put(url, json=manual_transfer("BTC", "deposit", "1", when), headers=user.headers)

    error = assert_error(refused, 409, "DUPLICATE_TRANSFER")
    assert error["details"]["existing_transfer_ids"] == [first["id"]]
    db.expire_all()
    assert db.get(Transfer, second["id"]).amount == Decimal("2")
    # Saving a transfer unchanged is not a duplicate of itself.
    same = client.put(url, json=manual_transfer("BTC", "deposit", "2", when, notes="checked"), headers=user.headers)
    assert same.status_code == 200 and same.json()["transfer"]["notes"] == "checked"
    declared = client.put(
        url, json=manual_transfer("BTC", "deposit", "1", when, allow_duplicate=True), headers=user.headers,
    )
    assert declared.status_code == 200


def test_an_invalid_edit_changes_nothing(client, db, user):
    original = post_transfer(client, user, "BTC", "deposit", "1", days_ago(4))

    response = client.put(
        f"{MANUAL_URL}/{original['id']}", json=manual_transfer("BTC", "deposit", "-1", days_ago(4)),
        headers=user.headers,
    )

    assert list(field_errors(response)) == ["amount"]
    assert stored(db, user)[0].amount == Decimal("1")


def test_a_manual_transfer_can_be_deleted(client, db, user):
    keep = post_transfer(client, user, "BTC", "deposit", "1", days_ago(4))
    gone = post_transfer(client, user, "ETH", "deposit", "2", days_ago(3))

    response = client.delete(f"{MANUAL_URL}/{gone['id']}", headers=user.headers)

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True and comparable(body["deleted"]) == comparable(gone)
    assert [row.id for row in stored(db, user)] == [keep["id"]]
    assert_error(client.delete(f"{MANUAL_URL}/{gone['id']}", headers=user.headers), 404, "NOT_FOUND")


@pytest.mark.parametrize("transfer_id", [999999, 0, -1, 2_147_483_648, 99_999_999_999_999_999_999])
def test_a_transfer_that_does_not_exist_cannot_be_changed_or_deleted(client, user, transfer_id):
    body = manual_transfer("BTC", "deposit", "1", days_ago(4))

    assert_error(client.put(f"{MANUAL_URL}/{transfer_id}", json=body, headers=user.headers), 404, "NOT_FOUND")
    assert_error(client.delete(f"{MANUAL_URL}/{transfer_id}", headers=user.headers), 404, "NOT_FOUND")


def test_an_imported_transfer_is_read_only(client, db, user):
    imported = exchange_transfer(db, user, "BTC", "deposit", "1", days_ago(4))
    url = f"{MANUAL_URL}/{imported.id}"

    edit = client.put(url, json=manual_transfer("BTC", "deposit", "9", days_ago(4)), headers=user.headers)
    delete = client.delete(url, headers=user.headers)

    assert_error(edit, 409, "IMPORTED_RECORD_READ_ONLY")
    assert_error(delete, 409, "IMPORTED_RECORD_READ_ONLY")
    (row,) = stored(db, user)
    assert row.amount == Decimal("1") and row.source == "binance"
    assert listing(client, user)["transfers"][0]["editable"] is False


def test_transfers_move_a_ledger_accounts_holdings_and_never_add_trades(client, db, user):
    # More in tests/test_transfers_cost_basis.py.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(9))

    def position():
        db.expire_all()
        rows = db.query(Holding).filter(Holding.user_id == user.id).all()
        return sorted((row.asset.symbol, row.total_quantity, row.total_cost_usd) for row in rows)

    before = position()
    assert before == [("BTC", Decimal("1"), Decimal("100"))]

    # 1 @ 100, plus 1 worth 300: 2, cost 400; 0.5 withdrawn at the average: 1.5, cost 300
    deposit = post_transfer(client, user, "BTC", "deposit", "1", days_ago(5), usd_value="300")
    post_transfer(client, user, "BTC", "withdrawal", "0.5", days_ago(4))
    assert position() == [("BTC", Decimal("1.5"), Decimal("300"))]

    # Without the deposit: 1 @ 100, 0.5 withdrawn: 0.5, cost 50
    client.delete(f"{MANUAL_URL}/{deposit['id']}", headers=user.headers)

    assert position() == [("BTC", Decimal("0.5"), Decimal("50"))]
    assert db.query(Trade).filter(Trade.user_id == user.id).count() == 1


def test_writes_are_rate_limited_per_account(client, user, other_user, monkeypatch):
    monkeypatch.setattr(transfers_api, "TRANSFER_WRITES_PER_MINUTE", 3)
    first = post_transfer(client, user, "BTC", "deposit", "1", days_ago(3))
    client.put(f"{MANUAL_URL}/{first['id']}", json=manual_transfer("BTC", "deposit", "2", days_ago(3)), headers=user.headers)
    client.delete(f"{MANUAL_URL}/{first['id']}", headers=user.headers)

    response = create(client, user, manual_transfer("BTC", "deposit", "1", days_ago(3)))

    assert_error(response, 429, "RATE_LIMITED")
    assert int(response.headers["retry-after"]) > 0
    post_transfer(client, other_user, "BTC", "deposit", "1", days_ago(3))  # somebody else is unaffected


# ── Import from Binance (fake client) ───────────────────────────────────────

def millis(moment: datetime) -> int:
    return int(moment.replace(tzinfo=timezone.utc).timestamp() * 1000)


def deposit(record_id, coin, amount, when, status=1, **extra) -> dict:
    """A row of Binance's deposit history."""
    return {"id": record_id, "coin": coin, "amount": amount, "insertTime": millis(when), "status": status,
            "network": coin, "txId": f"tx-{record_id}", **extra}


def withdrawal(record_id, coin, amount, when, status=6, **extra) -> dict:
    """A row of Binance's withdrawal history (its times are text, in UTC)."""
    return {"id": record_id, "coin": coin, "amount": amount, "applyTime": when.strftime("%Y-%m-%d %H:%M:%S"),
            "status": status, "transactionFee": "0", "network": coin, "txId": f"tx-{record_id}", **extra}


class FakeWallet:
    """Stands in for the python-binance client: only the history calls. It has
    no P2P orders (tests/test_p2p.py)."""

    def __init__(self, deposits=(), withdrawals=(), failing=()):
        self.deposits, self.withdrawals, self.failing = list(deposits), list(withdrawals), set(failing)
        self.calls = []

    def _page(self, name, rows, moment_of, startTime, endTime, offset, limit):
        self.calls.append({"history": name, "startTime": startTime, "endTime": endTime, "offset": offset, "limit": limit})
        if name in self.failing:
            raise RuntimeError("Binance did not answer")
        inside = [row for row in rows if startTime <= moment_of(row) <= endTime]
        return inside[offset:offset + limit]

    def get_deposit_history(self, **params):
        return self._page("deposits", self.deposits, lambda row: row["insertTime"], **params)

    def get_withdraw_history(self, **params):
        applied = lambda row: millis(datetime.strptime(row["applyTime"], "%Y-%m-%d %H:%M:%S"))
        return self._page("withdrawals", self.withdrawals, applied, **params)

    def get_c2c_trade_history(self, **params):
        if "p2p" in self.failing:
            raise RuntimeError("Binance did not answer")
        return {"code": "000000", "message": "success", "data": [], "total": 0, "success": True}


@pytest.fixture
def connect(monkeypatch):
    """Give every caller of the import route a connection to the given fake wallet."""
    def _connect(wallet, testnet=False):
        async def connection_for(user, **kwargs):
            return SimpleNamespace(client=wallet, testnet=testnet)

        monkeypatch.setattr(transfers_api, "get_user_connection", connection_for)
        return wallet
    return _connect


def run_import(client, account, **params):
    return client.post(IMPORT_URL, params={"days_back": 30, **params}, headers=account.headers)


def test_import_without_a_connected_account_is_refused(client, db, user):
    response = client.post(IMPORT_URL, headers=user.headers)

    assert_error(response, 409, "BINANCE_NOT_CONNECTED")
    assert stored(db, user) == []


def test_import_stores_deposits_and_withdrawals(client, db, user, connect):
    arrived, left = days_ago(6), days_ago(2)
    price_point(db, "BTC", "50000", arrived)
    wallet = connect(FakeWallet(
        deposits=[deposit("d1", "BTC", "0.5", arrived)],
        withdrawals=[withdrawal("w1", "ETH", "3", left, transactionFee="0.005", completeTime="")],
    ))

    response = run_import(client, user)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True and body["status"] == "success" and body["days_back"] == 30
    assert (body["imported"], body["updated"], body["unchanged"]) == (2, 0, 0)
    assert (body["deposits_found"], body["withdrawals_found"], body["skipped_records"]) == (1, 1, 0)
    assert body["unavailable"] == []
    assert {call["history"] for call in wallet.calls} == {"deposits", "withdrawals"}

    data = listing(client, user)
    out, into = data["transfers"]
    assert (into["asset"], into["direction"], into["status"]) == ("BTC", "deposit", "completed")
    assert_money(into["amount"], "0.5")
    assert_money(into["usd_value"], "25000")
    assert into["external_id"] == "d1" and into["tx_id"] == "tx-d1" and into["source"] == "binance"
    assert into["editable"] is False and into["occurred_at"] == arrived.isoformat() + "Z"
    assert (out["asset"], out["direction"], out["status"]) == ("ETH", "withdrawal", "completed")
    assert_money(out["fee"], "0.005")
    assert out["fee_asset"] == "ETH" and out["usd_value"] is None
    assert data["last_import"]["status"] == "success" and data["last_import"]["source"] == "binance"
    assert data["last_import"]["imported_new"] == 2
    run = db.query(ImportRun).filter(ImportRun.user_id == user.id, ImportRun.kind == KIND_TRANSFERS).one()
    assert (run.kind, run.status, run.imported_count) == ("transfers", "success", 2)


def test_importing_again_updates_what_changed_and_duplicates_nothing(client, db, user, connect):
    when = days_ago(6)
    wallet = connect(FakeWallet(
        deposits=[deposit("d1", "BTC", "0.5", when, status=0), deposit("d2", "ETH", "1", when)],
    ))
    assert run_import(client, user).json()["imported"] == 2
    assert {row.external_id: row.status for row in stored(db, user)} == {"d1": "pending", "d2": "completed"}

    wallet.deposits[0]["status"] = 1  # the pending deposit has arrived
    wallet.deposits.append(deposit("d3", "SOL", "7", days_ago(1)))
    body = run_import(client, user).json()

    assert (body["imported"], body["updated"], body["unchanged"]) == (1, 1, 1)
    rows = stored(db, user)
    assert {row.external_id: row.status for row in rows} == {"d1": "completed", "d2": "completed", "d3": "completed"}
    assert listing(client, user)["last_import"]["updated_existing"] == 1

    body = run_import(client, user).json()

    assert (body["imported"], body["updated"], body["unchanged"]) == (0, 0, 3)
    assert len(stored(db, user)) == 3


def test_records_binance_sends_without_the_essentials_are_skipped(client, db, user, connect):
    when = days_ago(6)
    connect(FakeWallet(deposits=[
        deposit("d1", "BTC", "0.5", when),
        deposit("d2", "", "1", when),        # no coin
        deposit("d3", "ETH", "0", when),     # nothing moved
        deposit("d4", "ETH", "many", when),  # not a number
    ]))

    body = run_import(client, user).json()

    assert (body["deposits_found"], body["imported"], body["skipped_records"]) == (4, 1, 3)
    assert [row.external_id for row in stored(db, user)] == ["d1"]


def test_one_history_failing_is_a_partial_import(client, db, user, connect):
    connect(FakeWallet(deposits=[deposit("d1", "BTC", "0.5", days_ago(6))], failing={"withdrawals"}))

    response = run_import(client, user)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partial" and body["unavailable"] == ["withdrawals"] and body["imported"] == 1
    assert len(stored(db, user)) == 1
    last = listing(client, user)["last_import"]
    assert last["status"] == "partial" and last["error"] == "withdrawals"


def test_every_history_failing_is_an_upstream_error(client, db, user, connect):
    connect(FakeWallet(failing={"deposits", "withdrawals", "p2p"}))

    response = run_import(client, user)

    error = assert_error(response, 502, "EXTERNAL_API_ERROR")
    assert error["details"]["unavailable"] == ["deposits", "withdrawals", "p2p"]
    assert stored(db, user) == []
    assert listing(client, user)["last_import"]["status"] == "failed"
    audit = db.query(AuditLog).filter(AuditLog.action_type == "transfer_import").one()
    assert audit.success is False and audit.user_id == user.id


def test_a_testnet_key_has_no_transfer_history(client, db, user, connect):
    wallet = connect(FakeWallet(deposits=[deposit("d1", "BTC", "0.5", days_ago(6))]), testnet=True)

    response = run_import(client, user)

    assert_error(response, 409, "BINANCE_TESTNET_UNSUPPORTED")
    assert wallet.calls == [] and stored(db, user) == []


def test_each_account_imports_into_its_own_list(client, db, user, other_user, connect):
    when = days_ago(6)
    connect(FakeWallet(deposits=[deposit("d1", "BTC", "0.5", when)]))
    assert run_import(client, user).json()["imported"] == 1

    # A second account whose exchange happens to use the same record id.
    connect(FakeWallet(deposits=[deposit("d1", "BTC", "0.5", when)]))
    assert run_import(client, other_user).json()["imported"] == 1

    assert len(stored(db, user)) == 1 and len(stored(db, other_user)) == 1


def test_a_long_import_is_read_in_windows_binance_accepts(client, user, connect):
    wallet = connect(FakeWallet())

    response = run_import(client, user, days_back=200)

    assert response.status_code == 200
    deposits = [call for call in wallet.calls if call["history"] == "deposits"]
    assert len(deposits) == 3  # 89 + 89 + 22 days
    for call in deposits:
        assert call["endTime"] - call["startTime"] < 89 * 86_400_000  # under Binance's 90-day limit
    for earlier, later in zip(deposits, deposits[1:]):
        assert later["startTime"] == earlier["endTime"] + 1  # no gap and no overlap


@pytest.mark.parametrize("days_back", [0, 1826, "soon"])
def test_the_import_range_is_bounded(client, user, connect, days_back):
    wallet = connect(FakeWallet())

    assert_error(run_import(client, user, days_back=days_back), 422, "VALIDATION_ERROR")
    assert wallet.calls == []


def test_imports_are_rate_limited(client, user, connect, monkeypatch):
    monkeypatch.setattr(transfers_api, "TRANSFER_IMPORTS_PER_MINUTE", 2)
    wallet = connect(FakeWallet())
    assert run_import(client, user).status_code == 200
    assert run_import(client, user).status_code == 200
    calls = len(wallet.calls)

    response = run_import(client, user)

    assert_error(response, 429, "RATE_LIMITED")
    assert len(wallet.calls) == calls  # refused before Binance was asked


# ── The pieces of the import, on their own ──────────────────────────────────

def test_a_deposit_row_becomes_a_transfer():
    when = datetime(2026, 3, 1, 14, 30, 0)

    record = ledger.deposit_record({
        "id": 769800519366885376, "coin": "usdt", "amount": "100.5", "insertTime": millis(when),
        "status": 1, "network": "TRX", "txId": "0xabc", "completeTime": millis(when + timedelta(minutes=5)),
    })

    assert record == {
        "asset": "USDT", "direction": "deposit", "amount": Decimal("100.50000000"), "fee": Decimal("0"),
        "network": "TRX", "tx_id": "0xabc", "status": "completed", "source_status": "1",
        "occurred_at": when, "completed_at": when + timedelta(minutes=5),
        "source": "binance", "external_id": "769800519366885376",
    }


@pytest.mark.parametrize("code, status", [
    (0, "pending"), (1, "completed"), (2, "rejected"), (6, "completed"), (7, "failed"), (8, "pending"),
    (99, "pending"), ("1", "pending"), (None, "pending"),
])
def test_deposit_status_codes(code, status):
    record = ledger.deposit_record({"id": "d", "coin": "BTC", "amount": "1", "insertTime": 1_760_000_000_000, "status": code})

    assert record["status"] == status
    # A completed deposit without a completion time completed when it was seen.
    assert record["completed_at"] == (record["occurred_at"] if status == "completed" else None)


@pytest.mark.parametrize("code, status", [
    (0, "pending"), (1, "cancelled"), (2, "pending"), (3, "rejected"), (4, "pending"), (5, "failed"),
    (6, "completed"), (42, "pending"),
])
def test_withdrawal_status_codes(code, status):
    record = ledger.withdrawal_record(
        {"id": "w", "coin": "BTC", "amount": "1", "applyTime": "2026-03-01 14:30:00", "status": code}
    )

    assert record["status"] == status


def test_a_withdrawal_row_becomes_a_transfer():
    record = ledger.withdrawal_record({
        "id": "b6ae22b3aa844210a7041aee7589627c", "coin": "ETH", "amount": "8.91000000",
        "applyTime": "2026-03-01 14:30:00", "completeTime": "2026-03-01 15:00:00", "status": 6,
        "transactionFee": "0.004", "network": "ETH", "txId": "0xdef",
    })

    assert record["direction"] == "withdrawal" and record["asset"] == "ETH"
    assert record["amount"] == Decimal("8.91") and record["fee"] == Decimal("0.004")
    assert record["occurred_at"] == datetime(2026, 3, 1, 14, 30)
    assert record["completed_at"] == datetime(2026, 3, 1, 15, 0)
    assert record["external_id"] == "b6ae22b3aa844210a7041aee7589627c"


@pytest.mark.parametrize("raw", [
    {"coin": "BTC", "amount": "1"},                                    # no time
    {"coin": "BTC", "insertTime": 1_760_000_000_000},                  # no amount
    {"amount": "1", "insertTime": 1_760_000_000_000},                  # no coin
    {"coin": "BTC", "amount": "-1", "insertTime": 1_760_000_000_000},
    {"coin": "BTC", "amount": "NaN", "insertTime": 1_760_000_000_000},
    {"coin": "BTC", "amount": "1", "insertTime": "soon"},
])
def test_an_unusable_deposit_row_is_dropped(raw):
    assert ledger.deposit_record(raw) is None


def test_a_record_without_an_id_is_identified_by_its_transaction_or_its_content():
    base = {"coin": "BTC", "amount": "1", "insertTime": 1_760_000_000_000, "status": 1}

    by_transaction = ledger.deposit_record({**base, "txId": "0xabc"})
    by_content = ledger.deposit_record(base)
    same_content = ledger.deposit_record(dict(base))
    other_content = ledger.deposit_record({**base, "amount": "2"})

    assert by_transaction["external_id"] == "0xabc"
    assert by_content["external_id"].startswith("h:") and len(by_content["external_id"]) == 42
    assert same_content["external_id"] == by_content["external_id"] != other_content["external_id"]


def test_history_is_read_page_by_page(monkeypatch):
    monkeypatch.setattr(ledger, "TRANSFER_PAGE_LIMIT", 2)
    start = datetime(2026, 1, 1)
    rows = [{"n": n} for n in range(5)]
    calls = []

    def history(startTime, endTime, offset, limit):
        calls.append((offset, limit))
        return {"depositList": rows[offset:offset + limit]}  # the older, wrapped answer shape

    records = ledger.fetch_paged(history, "depositList", start, start + timedelta(days=10))

    assert records == rows
    assert calls == [(0, 2), (2, 2), (4, 2)]


def test_an_empty_answer_ends_the_read():
    start = datetime(2026, 1, 1)

    assert ledger.fetch_paged(lambda **params: None, "depositList", start, start + timedelta(days=10)) == []
    assert ledger.fetch_paged(lambda **params: [], "depositList", start, start) == []


def test_storing_the_same_record_twice_in_one_batch_keeps_the_later_one(db, user):
    when = days_ago(6)
    older = ledger.deposit_record(deposit("d1", "BTC", "0.5", when, status=0))
    newer = ledger.deposit_record(deposit("d1", "BTC", "0.5", when, status=1))

    counts = ledger.store_binance_transfers(db, user.id, [older, newer])

    assert counts == {"imported": 1, "updated": 0, "unchanged": 0}
    (row,) = stored(db, user)
    assert row.status == "completed"
    assert ledger.store_binance_transfers(db, user.id, []) == {"imported": 0, "updated": 0, "unchanged": 0}


def test_a_usd_value_found_later_fills_a_blank_but_never_replaces_one(db, user):
    when = days_ago(6)
    record = lambda: ledger.deposit_record(deposit("d1", "BTC", "0.5", when))
    ledger.store_binance_transfers(db, user.id, [record()])
    assert stored(db, user)[0].usd_value is None

    price_point(db, "BTC", "50000", when)
    assert ledger.store_binance_transfers(db, user.id, [record()])["updated"] == 1
    assert stored(db, user)[0].usd_value == Decimal("25000")

    price_point(db, "BTC", "60000", when + timedelta(minutes=1))
    assert ledger.store_binance_transfers(db, user.id, [record()])["unchanged"] == 1
    assert stored(db, user)[0].usd_value == Decimal("25000")


def test_the_first_sync_reads_a_year_and_later_ones_only_what_is_new(db, user):
    now = datetime(2026, 6, 1, 12, 0, 0)

    assert ledger.sync_window_start(db, user.id, now) == now - timedelta(days=ledger.SYNC_INITIAL_DAYS)

    started = now - timedelta(days=2)
    record_import_run(db, user.id, KIND_TRANSFERS, "binance", "failed", now - timedelta(days=1))
    record_import_run(db, user.id, KIND_TRANSFERS, "binance", "success", started)
    # A week before the last successful run began; failed runs do not count.
    assert ledger.sync_window_start(db, user.id, now) == started - timedelta(days=7)

    exchange_transfer(db, user, "BTC", "deposit", "1", now - timedelta(days=20), status="pending")
    assert ledger.sync_window_start(db, user.id, now) == now - timedelta(days=20)

    exchange_transfer(db, user, "BTC", "deposit", "2", now - timedelta(days=200), status="pending")
    # Never further back than one Binance window.
    assert ledger.sync_window_start(db, user.id, now) == now - timedelta(days=89)
