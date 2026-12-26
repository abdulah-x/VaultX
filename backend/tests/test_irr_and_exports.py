"""The growth rate net of fees, no growth rate on a guess, and the tax export
from stored records.

Growth rate (services/analytics/irr.py). Money put in is negative, money taken
out positive, and what is still held counts at today's price. Every fee is
money that left, counted once:

  * a fee in a USD stablecoin adds to what a buy cost / comes off a sale;
  * a fee in the traded (base) or quote coin shrinks that leg;
  * a fee in a third coin comes out of that coin's ledger position as far as
    the ledger holds it (no cash flow: those coins were already paid for), and
    is a cash outflow at the coin's price at that moment for the rest.

A rate is null, with a note naming the coins, whenever an amount in it is
unknown. Each test states its arithmetic. Dates are at 00:00 so that "365 days
ago" is 365 whole days at whatever time of day the test runs; a single round
trip over one year then has the rate (money back / money in) - 1.

Tax export (api/exports.py): trades, deposits and withdrawals come from what
the account has stored, so it needs no Binance connection.
"""
import csv
import io
from datetime import datetime
from decimal import Decimal

import pytest

from api.exports import TAX_COLUMNS, TRADE_COLUMNS
from database.models import User

from tests.fake_binance import FakeBinance
from tests.support import (
    assert_error, assert_money, days_ago, exchange_trade, exchange_transfer, holding, iso, post_trade,
    post_transfer, price_point, set_price,
)

YEAR_AGO = 365
TAX_URL = "/api/export/tax"


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


def growth(client, account):
    return get(client, account, "/api/portfolio/kpis")["kpis"]["growth_rate"]


def assert_rate(actual, expected: str):
    assert actual is not None and abs(Decimal(actual) - Decimal(expected)) < Decimal("0.001"), actual


def assert_no_rate(rate, *named):
    assert rate["irr_percent"] is None and rate["period_return_percent"] is None, rate
    for name in named:
        assert name in rate["note"], rate["note"]


def synced(db, account) -> None:
    """Make the account one whose holdings come from a balance sync."""
    db.query(User).filter(User.id == account.id).update({"last_sync_at": datetime.utcnow()})
    db.commit()


# ── Growth rate: net of fees ────────────────────────────────────────────────

def test_without_a_fee_the_round_trip_earns_21_percent(client, db, user):
    # 100 in a year ago, worth 121 now: 121 / 100 - 1 = 21%. The baseline the
    # fee tests below are measured against.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0))
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "21")
    assert_money(rate["period_return_percent"], "21")
    assert rate["note"] is None


def test_a_fee_in_the_quote_stablecoin_adds_to_what_the_buy_cost(client, db, user):
    # buy 1 BTC @ 100, fee 10 USDT      money in 100 + 10 = 110
    # worth 121 now                      121 / 110 - 1 = 10%   (21% without the fee)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0), fee="10", fee_asset="USDT")
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "10")
    assert_money(rate["period_return_percent"], "10")
    assert rate["note"] is None


def test_a_fee_in_the_quote_stablecoin_comes_off_what_a_sale_returned(client, db, user):
    # two years ago  buy 1 BTC @ 100                 -100
    # one year ago   sell 1 @ 144, fee 23 USDT       +144 - 23 = +121
    # nothing held now.   -100 + 121 / (1 + r) = 0  ->  r = 21%   (44% without the fee)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(730, hour=0))
    post_trade(client, user, "BTCUSDT", "SELL", "1", "144", days_ago(YEAR_AGO, hour=0), fee="23", fee_asset="USDT")
    set_price(db, "BTC", "500")  # nothing is held, so today's price changes nothing

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "21")
    assert_money(rate["period_return_percent"], "21")  # (0 + 121 - 100) / 100
    assert rate["period_days"] == 730


def test_a_fee_in_the_bought_coin_reduces_what_is_held(client, db, user):
    # buy 1 BTC @ 100, fee 0.1 BTC      money in 100, 0.9 BTC arrives
    # 0.9 x 121 = 108.9 now              108.9 / 100 - 1 = 8.9%   (21% without the fee)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0), fee="0.1", fee_asset="BTC")
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "8.9")
    assert_money(rate["period_return_percent"], "8.9")
    assert rate["note"] is None


def test_a_fee_in_a_third_coin_the_account_holds_is_taken_from_that_coin_once(client, db, user):
    # a year ago  buy 1 BNB @ 10                      -10
    #             buy 1 BTC @ 100, fee 0.5 BNB       -100, and 0.5 BNB is gone
    # now         BTC 121, BNB 12.1                   121 + 0.5 x 12.1 = 127.05
    # 127.05 / 110 - 1 = 15.5%      (21% without the fee: 121 + 12.1 = 133.1 on 110)
    # The fee is NOT a cash outflow as well: the 10 paid for the BNB already
    # left. Booking 0.5 BNB again would give 127.05 on 116.05, about 9.5%.
    post_trade(client, user, "BNBUSDT", "BUY", "1", "10", days_ago(YEAR_AGO, hour=0))
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0), fee="0.5", fee_asset="BNB")
    set_price(db, "BTC", "121")
    set_price(db, "BNB", "12.1")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "15.5")
    assert_money(rate["period_return_percent"], "15.5")
    assert rate["note"] is None


@pytest.mark.parametrize("bnb_balance", ["0.5", "1"])
def test_the_third_coin_fee_rate_is_the_same_for_a_synced_account(client, db, user, bnb_balance):
    # The same ledger as above on an exchange account. Binance has taken the
    # fee out of the balance (0.5 BNB left); a holding that was never reduced
    # (1 BNB) is explained by the fee too. Either way 0.5 BNB counts: 15.5%.
    synced(db, user)
    at = days_ago(YEAR_AGO, hour=0)
    exchange_trade(db, user, "BNBUSDT", "BNB", "USDT", "BUY", "1", "10", at)
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", at,
                   commission=Decimal("0.5"), commission_asset="BNB")
    holding(db, user, "BTC", "1", "100")
    holding(db, user, "BNB", bnb_balance, "10")
    set_price(db, "BTC", "121")
    set_price(db, "BNB", "12.1")

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "15.5")
    assert_money(rate["period_return_percent"], "15.5")


@pytest.mark.parametrize("bnb_balance", ["0.3", "2"])
def test_fees_do_not_explain_a_balance_the_history_cannot(client, db, user, bnb_balance):
    # Ledger 0.5 BNB after a 0.5 BNB fee: a balance between 0.5 and 1 is
    # explained. 0.3 (coins gone) and 2 (coins from nowhere) are not.
    synced(db, user)
    at = days_ago(YEAR_AGO, hour=0)
    exchange_trade(db, user, "BNBUSDT", "BNB", "USDT", "BUY", "1", "10", at)
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", at,
                   commission=Decimal("0.5"), commission_asset="BNB")
    holding(db, user, "BTC", "1", "100")
    holding(db, user, "BNB", bnb_balance, "10")
    set_price(db, "BTC", "121")
    set_price(db, "BNB", "12.1")

    rate = growth(client, user)

    assert_no_rate(rate, "BNB", "do not account for the current holdings")
    assert "BTC" not in rate["note"]


def test_a_fee_in_a_third_coin_the_account_never_bought_is_money_spent_at_its_price_then(client, db, user):
    # buy 1 BTC @ 100, fee 0.5 BNB; BNB was 20 that day and none was ever bought,
    # so it came from outside and was spent at once: 100 + 0.5 x 20 = 110 in.
    # worth 121 now: 121 / 110 - 1 = 10%      (21% without the fee)
    at = days_ago(YEAR_AGO, hour=0)
    price_point(db, "BNB", "20", days_ago(YEAR_AGO + 1, hour=23))  # an hour before the trade
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", at, fee="0.5", fee_asset="BNB")
    set_price(db, "BTC", "121")
    set_price(db, "BNB", "999")  # today's BNB price is not what the fee cost

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "10")
    assert_money(rate["period_return_percent"], "10")
    assert rate["note"] is None


def test_a_third_coin_fee_larger_than_the_position_takes_the_rest_at_market(client, db, user):
    # a year ago  buy 0.2 BNB @ 10                     -2
    #             buy 1 BTC @ 100, fee 0.5 BNB: 0.2 from the position (no cash),
    #             0.3 from outside at 10 each          -100 - 3 = -103
    # now         no BNB left to count, BTC 126        126 / 105 - 1 = 20%
    at = days_ago(YEAR_AGO, hour=0)
    price_point(db, "BNB", "10", days_ago(YEAR_AGO + 1, hour=23))
    post_trade(client, user, "BNBUSDT", "BUY", "0.2", "10", at)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", at, fee="0.5", fee_asset="BNB")
    set_price(db, "BTC", "126")
    set_price(db, "BNB", "50")  # the 0.2 BNB the fee used up must not count: 0.2 x 50 would add 10

    rate = growth(client, user)

    assert_rate(rate["irr_percent"], "20")
    assert_money(rate["period_return_percent"], "20")
    assert rate["note"] is None


def test_a_fee_in_the_quote_coin_of_a_crypto_pair_reduces_that_coin(client, db, user):
    # a year ago  buy 1 BTC @ 100 USDT                              -100
    #             buy 2 ETH @ 0.25 BTC (0.5 BTC), fee 0.1 BTC       no cash: BTC 1 - 0.5 - 0.1 = 0.4, ETH 2
    # now         BTC 110, ETH 30.25      0.4 x 110 + 2 x 30.25 = 44 + 60.5 = 104.5
    # 104.5 / 100 - 1 = 4.5%      (15.5% without the fee: 0.5 x 110 + 60.5 = 115.5)
    # The holding rebuilt from the trade list keeps the 0.1 BTC (0.5 BTC); the
    # growth rate does not count it, and the 0.1 difference is explained.
    at = days_ago(YEAR_AGO, hour=0)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", at)
    post_trade(client, user, "ETHBTC", "BUY", "2", "0.25", at, fee="0.1", fee_asset="BTC")
    set_price(db, "BTC", "110")
    set_price(db, "ETH", "30.25")

    rate = growth(client, user)

    assert rate["note"] is None, rate
    assert_rate(rate["irr_percent"], "4.5")
    assert_money(rate["period_return_percent"], "4.5")


def test_a_fee_of_zero_changes_nothing(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0), fee="0", fee_asset="BNB")
    set_price(db, "BTC", "121")

    assert_rate(growth(client, user)["irr_percent"], "21")


# ── Growth rate: nothing on a guess ─────────────────────────────────────────

def test_a_fee_in_a_coin_with_no_price_means_no_growth_rate(client, db, user):
    # 1 ZZZ was paid on top of the 100, and nobody knows what a ZZZ was worth:
    # 121 back on "100 and something" is not a rate.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0), fee="1", fee_asset="ZZZ")
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_no_rate(rate, "ZZZ", "fee")
    assert rate["period_days"] is None


def test_a_fee_recorded_without_its_coin_means_no_growth_rate(client, db, user):
    synced(db, user)
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0),
                   commission=Decimal("1"), commission_asset=None)
    holding(db, user, "BTC", "1", "100")
    set_price(db, "BTC", "121")

    assert_no_rate(growth(client, user), "fee", "unrecorded asset")


def test_a_withdrawal_nobody_can_value_means_no_growth_rate(client, db, user):
    # 2 XYZ bought for 20; 1 left the account and XYZ has no price anywhere, so
    # what was taken out is unknown.
    post_trade(client, user, "XYZUSDT", "BUY", "2", "10", days_ago(YEAR_AGO, hour=0))
    post_transfer(client, user, "XYZ", "withdrawal", "1", days_ago(200, hour=0))

    assert_no_rate(growth(client, user), "XYZ", "no known USD value")


def test_a_holding_without_a_price_means_no_growth_rate(client, db, user):
    # BTC is worth 121, but 5 XYZ bought for 20 have no price: the current
    # value is "121 and something", so there is no rate and no period return.
    at = days_ago(YEAR_AGO, hour=0)
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", at)
    post_trade(client, user, "XYZUSDT", "BUY", "5", "4", at)
    set_price(db, "BTC", "121")

    rate = growth(client, user)

    assert_no_rate(rate, "XYZ", "No current price")
    assert "BTC" not in rate["note"]


def test_the_growth_rate_follows_a_fee_that_is_edited_in(client, db, user):
    # The replayed cash flows are cached per data version: a changed fee must
    # not be answered from the flows computed before it.
    bought = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(YEAR_AGO, hour=0))
    set_price(db, "BTC", "121")
    assert_rate(growth(client, user)["irr_percent"], "21")

    edited = client.put(
        f"/api/trades/manual/{bought['trade']['id']}", headers=user.headers,
        json={"symbol": "BTCUSDT", "side": "BUY", "quantity": "1", "price": "100",
              "executed_at": iso(days_ago(YEAR_AGO, hour=0)), "fee": "10", "fee_asset": "USDT"},
    )

    assert edited.status_code == 200, edited.text
    assert_rate(growth(client, user)["irr_percent"], "10")


# ── Tax export from stored records ──────────────────────────────────────────

def tax_csv(client, account, query: str = ""):
    response = client.get(f"{TAX_URL}?format=csv{query}", headers=account.headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    reader = csv.DictReader(io.StringIO(response.text))
    assert reader.fieldnames == TAX_COLUMNS
    return response, list(reader)


def number(cell: str) -> Decimal:
    assert cell != "", "expected a number, found an empty cell"
    return Decimal(cell)


@pytest.fixture
def ledger(client, db, user):
    """An account that never connected Binance, kept by hand:

      10 days ago  deposit 2 BTC worth 300                 position 2, cost 300, average 150
       9 days ago  buy 1 ETH @ 50, fee 0.5 USDT
       8 days ago  sell 1 BTC @ 200                        cost out 150 -> realized +50
       7 days ago  withdraw 0.5 BTC, fee 0.01, worth 90
    and two transfers that never happened (pending, failed).
    """
    post_transfer(client, user, "BTC", "deposit", "2", days_ago(10), usd_value="300")
    post_trade(client, user, "ETHUSDT", "BUY", "1", "50", days_ago(9), fee="0.5", fee_asset="USDT")
    post_trade(client, user, "BTCUSDT", "SELL", "1", "200", days_ago(8))
    post_transfer(client, user, "BTC", "withdrawal", "0.5", days_ago(7), fee="0.01", usd_value="90",
                  tx_id="0xabc123")
    post_transfer(client, user, "BTC", "deposit", "7", days_ago(6), status="pending", usd_value="777")
    post_transfer(client, user, "BTC", "withdrawal", "8", days_ago(5), status="failed", usd_value="888")
    return user


def test_an_account_without_binance_gets_its_whole_tax_sheet(client, ledger):
    response, rows = tax_csv(client, ledger)

    assert "x-export-warnings" not in response.headers  # nothing is missing
    assert [(r["record_type"], r["side"]) for r in rows] == [
        ("DEPOSIT", ""), ("TRADE", "BUY"), ("TRADE", "SELL"), ("WITHDRAWAL", ""),
    ]
    deposit, buy, sell, withdrawal = rows

    assert deposit["asset"] == "BTC" and number(deposit["amount"]) == 2
    assert number(deposit["usd_value"]) == 300
    assert deposit["fee"] == "" and deposit["fee_asset"] == "" and deposit["realized_pnl_usd"] == ""
    assert deposit["status"] == "completed" and deposit["datetime"] == iso(days_ago(10))[:-1] + ".000Z"

    assert buy["asset"] == "ETH" and buy["quote_asset"] == "USDT"
    assert (number(buy["amount"]), number(buy["price"]), number(buy["quote_amount"])) == (1, 50, 50)
    assert number(buy["fee"]) == Decimal("0.5") and buy["fee_asset"] == "USDT"
    assert number(buy["usd_value"]) == 50
    assert buy["realized_pnl_usd"] == ""  # a buy realizes nothing: empty, not 0

    assert sell["asset"] == "BTC" and number(sell["usd_value"]) == 200
    assert number(sell["realized_pnl_usd"]) == 50

    assert withdrawal["asset"] == "BTC" and number(withdrawal["amount"]) == Decimal("0.5")
    assert number(withdrawal["fee"]) == Decimal("0.01") and withdrawal["fee_asset"] == "BTC"
    assert number(withdrawal["usd_value"]) == 90 and withdrawal["reference"] == "0xabc123"
    assert withdrawal["realized_pnl_usd"] == ""

    # The sheet's realized column adds up to what the account's P&L says.
    realized = sum(number(r["realized_pnl_usd"]) for r in rows if r["realized_pnl_usd"])
    summary = get(client, ledger, "/api/pnl")["summary"]
    assert realized == Decimal(summary["total_realized_pnl"]) == 50


def test_transfers_that_did_not_complete_are_left_out(client, ledger):
    _, rows = tax_csv(client, ledger)

    amounts = {(r["record_type"], number(r["amount"])) for r in rows if r["record_type"] != "TRADE"}
    assert amounts == {("DEPOSIT", Decimal("2")), ("WITHDRAWAL", Decimal("0.5"))}
    assert "777" not in "".join(r["usd_value"] for r in rows)


def test_the_period_selects_trades_and_transfers_alike(client, ledger):
    start, end = iso(days_ago(9, hour=0)), iso(days_ago(8, hour=0))

    _, rows = tax_csv(client, ledger, f"&start_date={start}&end_date={end}")

    # 9 and 8 days ago: the buy and the sale. The deposit (10) and the withdrawal (7) are outside.
    assert [(r["record_type"], r["side"]) for r in rows] == [("TRADE", "BUY"), ("TRADE", "SELL")]


@pytest.mark.parametrize("format", ["csv", "pdf"])
def test_an_account_with_nothing_recorded_gets_a_valid_empty_sheet(client, user, format):
    for path, columns in ((TAX_URL, TAX_COLUMNS), ("/api/export/transactions", TRADE_COLUMNS)):
        response = client.get(f"{path}?format={format}", headers=user.headers)

        assert response.status_code == 200, response.text
        assert "x-export-warnings" not in response.headers
        if format == "csv":
            assert response.text.splitlines() == [",".join(columns)]  # the header row and nothing else
        else:
            assert response.content.startswith(b"%PDF")


def test_the_tax_sheet_is_also_a_pdf(client, ledger):
    response = client.get(f"{TAX_URL}?format=pdf", headers=ledger.headers)

    assert response.status_code == 200 and response.content.startswith(b"%PDF")
    assert response.headers["content-disposition"].endswith('.pdf"')


def test_what_is_unknown_is_an_empty_cell_not_a_zero(client, db, user):
    # ABC has no price anywhere and nothing behind it:
    #   a deposit nobody valued                  -> usd_value empty
    #   a sale of coins with no known cost       -> realized P&L empty (unknown, not 0)
    #   ABC sold for XBT, which has no USD price -> usd_value empty
    post_transfer(client, user, "ABC", "deposit", "5", days_ago(10))
    post_trade(client, user, "ABCUSDT", "SELL", "1", "30", days_ago(9))
    exchange_trade(db, user, "ABCXBT", "ABC", "XBT", "SELL", "1", "2", days_ago(8))

    _, rows = tax_csv(client, user)

    deposit, sale, swap = rows
    assert (deposit["record_type"], deposit["usd_value"]) == ("DEPOSIT", "")
    assert number(sale["usd_value"]) == 30 and sale["realized_pnl_usd"] == ""
    assert (swap["quote_asset"], swap["usd_value"], swap["realized_pnl_usd"]) == ("XBT", "", "")
    transactions = client.get("/api/export/transactions?format=csv", headers=user.headers)
    listed = list(csv.DictReader(io.StringIO(transactions.text)))
    assert [r["realized_pnl_usd"] for r in listed] == ["", ""]


def test_each_account_exports_only_its_own_records(client, db, user, other_user):
    post_trade(client, user, "AAAUSDT", "BUY", "1", "10", days_ago(5))
    post_transfer(client, user, "AAA", "deposit", "3", days_ago(4), usd_value="30", tx_id="tx-of-the-first")
    post_trade(client, other_user, "BBBUSDT", "BUY", "2", "20", days_ago(5))
    post_transfer(client, other_user, "BBB", "withdrawal", "1", days_ago(4), usd_value="20", tx_id="tx-of-the-second")

    mine, my_rows = tax_csv(client, user)
    theirs, their_rows = tax_csv(client, other_user)

    assert {r["asset"] for r in my_rows} == {"AAA"} and {r["asset"] for r in their_rows} == {"BBB"}
    assert "BBB" not in mine.text and "tx-of-the-second" not in mine.text
    assert "AAA" not in theirs.text and "tx-of-the-first" not in theirs.text
    assert len(my_rows) == len(their_rows) == 2


@pytest.mark.parametrize("typed", [
    '=HYPERLINK("http://evil.example","x")',
    "+1+1",
    "-2+3",
    "@SUM(A1:A9)",
])
def test_text_that_a_spreadsheet_would_run_is_neutralised(client, user, typed):
    post_transfer(client, user, "BTC", "deposit", "1", days_ago(3), usd_value="100", tx_id=typed)

    _, rows = tax_csv(client, user)

    assert rows[0]["reference"] == "'" + typed


def test_a_negative_amount_stays_a_number(client, user):
    # buy 1 @ 100, sell 1 @ 70: realized -30. A leading minus on a plain number
    # is not a formula and must not be quoted.
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(4))
    post_trade(client, user, "BTCUSDT", "SELL", "1", "70", days_ago(3))

    _, rows = tax_csv(client, user)

    assert number(rows[1]["realized_pnl_usd"]) == -30 and not rows[1]["realized_pnl_usd"].startswith("'")


@pytest.mark.parametrize("query", [
    "&start_date=2026-03-01&end_date=2026-02-01",    # reversed
    "&start_date=2019-01-01&end_date=2023-01-01",    # four years: more than three tax years
    "&start_date=2016-12-31",                        # before anything can have happened
    "&start_date=not-a-date",
])
def test_the_period_is_still_validated(client, user, query):
    assert_error(client.get(f"{TAX_URL}?format=csv{query}", headers=user.headers), 422, "VALIDATION_ERROR")


def test_a_guest_reads_the_demo_accounts_sheet_and_binance_is_not_asked(client, db, demo_user, guest_headers,
                                                                        exchange):
    # Guests have always been allowed this read; it must stay a read of stored
    # records, even when the demo account has Binance keys.
    fake = exchange.connect(demo_user, FakeBinance())
    exchange_trade(db, demo_user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(3))
    exchange_transfer(db, demo_user, "BTC", "deposit", "2", days_ago(4), usd_value=Decimal("150"))
    fake.calls.clear()

    response = client.get(f"{TAX_URL}?format=csv", headers=guest_headers)

    assert response.status_code == 200, response.text
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert [r["record_type"] for r in rows] == ["DEPOSIT", "TRADE"]
    assert fake.calls == [] and "x-export-warnings" not in response.headers


def test_signing_in_is_still_required(client):
    assert client.get(f"{TAX_URL}?format=csv").status_code in (401, 403)


# ── Tax export: conversions are the one live part ───────────────────────────

class ConvertingBinance(FakeBinance):
    """A fake exchange account that also has Convert and dust history."""

    def __init__(self, when: datetime, **kwargs):
        super().__init__(**kwargs)
        self.when_ms = int(when.timestamp() * 1000) if when.tzinfo else int(
            (when - datetime(1970, 1, 1)).total_seconds() * 1000
        )

    def get_convert_trade_history(self, **params):
        self._called("get_convert_trade_history")
        if not params["startTime"] <= self.when_ms <= params["endTime"]:
            return {"list": [], "moreData": False}
        return {"moreData": False, "list": [{
            "quoteId": "q-1", "orderStatus": "SUCCESS", "createTime": self.when_ms,
            "fromAsset": "USDT", "fromAmount": "100", "toAsset": "BTC", "toAmount": "0.002",
        }]}

    def get_dust_log(self, **params):
        self._called("get_dust_log")
        return {"userAssetDribblets": []}


def test_a_connected_account_reads_transfers_from_the_database_and_conversions_from_binance(
        client, db, user, exchange):
    fake = exchange.connect(user, ConvertingBinance(days_ago(2)))
    fake.add_deposit("live-only", "ETH", "9", days_ago(6))  # on Binance, never imported
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(5))
    exchange_transfer(db, user, "BTC", "deposit", "2", days_ago(4), usd_value=Decimal("150"), tx_id="tx-stored")
    fake.calls.clear()

    response, rows = tax_csv(client, user)

    assert [r["record_type"] for r in rows] == ["TRADE", "DEPOSIT", "CONVERT_OUT", "CONVERT_IN"]
    assert rows[1]["reference"] == "tx-stored" and number(rows[1]["usd_value"]) == 150
    assert (rows[2]["asset"], rows[3]["asset"]) == ("USDT", "BTC")
    assert rows[2]["usd_value"] == "" and rows[2]["realized_pnl_usd"] == ""
    # Deposits and withdrawals are the stored ones: Binance is not asked for them.
    assert "get_deposit_history" not in fake.calls and "get_withdraw_history" not in fake.calls
    assert "get_convert_trade_history" in fake.calls and "get_dust_log" in fake.calls
    assert "ETH" not in response.text
    assert "x-export-warnings" not in response.headers


def test_conversions_that_cannot_be_read_are_named_and_the_sheet_still_arrives(client, db, user, exchange):
    exchange.connect(user, FakeBinance())  # this account type has no Convert or dust history to call
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(5))

    response, rows = tax_csv(client, user)

    assert [r["record_type"] for r in rows] == ["TRADE"]
    assert response.headers["x-export-warnings"] == "conversions,dust_conversions"
