"""The current price of a fiat holding.

A balance in lira or rupiah has no XXXUSDT market the price stream could
subscribe to, so `current_prices` never has a row for it. It is valued at the
currency's newest stored DAILY CLOSE, as the last step of the shared price
precedence (services/analytics/fiat_prices.py), under the same 48-hour window
as every other stored price: a close older than that is no price, and the
holding is unpriced again, never shown at a stale value.

The closes are kept up to date outside requests: by the worker
(`daily_closes.refresh_held_fiat_closes`), and by the holder's own writes and
the refresh route (a held fiat balance is one of `daily_closes.user_needs`).

Every test states its arithmetic and asserts exact amounts.
"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from core.cache import user_version
from database.models import HistoricDailyClose, User
from services.analytics.historic_prices import latest_closes
from services.analytics.valuation import load_positions, summarize_positions
from services.binance import daily_closes
from services.scheduler.auto_sync import AutoSyncScheduler

from tests.support import asset, assert_money, days_ago, exchange_trade, holding, post_transfer, set_price

REFRESH_URL = "/api/trades/historic-prices/refresh"


def day_of(days_back: int):
    return datetime.now(timezone.utc).date() - timedelta(days=days_back)


def close(db, symbol: str, day, price: str, source: str = "test") -> None:
    """One stored daily close."""
    db.add(HistoricDailyClose(asset_id=asset(db, symbol).id, day=day, close_usd=Decimal(price), source=source))
    db.commit()


def synced(db, account) -> None:
    """Make the account an exchange-mode one: its holdings are the synced
    rows, not rebuilt from the trade list."""
    db.query(User).filter(User.id == account.id).update({"last_sync_at": datetime.utcnow()})
    db.commit()


def summary(client, account) -> dict:
    response = client.get("/api/portfolio/summary", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["portfolio_summary"]


def held(body: dict, symbol: str) -> dict:
    return next(row for row in body["holdings"] if row["asset_symbol"] == symbol)


def worker_pass() -> None:
    """What `AutoSyncScheduler.run_forever` does between ticks for held fiat."""
    asyncio.run(AutoSyncScheduler()._refresh_fiat_closes())


# ── The price ───────────────────────────────────────────────────────────────

def test_a_lira_balance_is_valued_at_yesterdays_close(client, db, user, candles):
    # 40,000 TRY bought at 0.03 (cost 1200); the lira closed yesterday at 0.025.
    #   TRY: 40000 x 0.025 = 1000, unrealized 1000 - 1200 = -200 (-200/1200 = -16.6667%)
    #   BTC: 1 bought at 20000, live at 30000: value 30000, unrealized +10000
    #   portfolio: value 31000, cost 21200, unrealized 9800
    holding(db, user, "TRY", "40000", "0.03")
    holding(db, user, "BTC", "1", "20000")
    set_price(db, "BTC", "30000")
    close(db, "TRY", day_of(1), "0.025")

    body = summary(client, user)

    lira = held(body, "TRY")
    assert lira["price_available"] is True and lira["price_source"] == "daily_close"
    assert_money(lira["current_price_usd"], "0.025")
    assert_money(lira["current_value_usd"], "1000")
    assert_money(lira["unrealized_pnl_usd"], "-200")
    assert_money(lira["unrealized_pnl_percentage"], "-16.6667")
    assert held(body, "BTC")["price_source"] == "live"
    assert_money(body["total_portfolio_value_usd"], "31000")
    assert_money(body["total_cost_usd"], "21200")
    assert_money(body["total_unrealized_pnl_usd"], "9800")
    assert body["unpriced_assets"] == [] and body["asset_count"] == 2
    assert candles.calls == []   # reading a portfolio asks Binance nothing

    # The P&L endpoints read the same positions: same price, same source.
    pnl = client.get("/api/pnl", headers=user.headers).json()
    row = next(a for a in pnl["assets"] if a["symbol"] == "TRY")
    assert row["price_available"] is True and row["price_source"] == "daily_close"
    assert_money(row["current_value"], "1000")
    assert_money(pnl["summary"]["total_portfolio_value"], "31000")


def test_a_close_older_than_two_days_is_no_price(client, db, user, candles):
    # The newest lira close is of four days ago: it closed three days ago, more
    # than 48 hours. The balance is unpriced, exactly as with no close at all:
    # no value, left out of the totals, its cost named. 40000 x 0.03 = 1200.
    holding(db, user, "TRY", "40000", "0.03")
    holding(db, user, "BTC", "1", "20000")
    set_price(db, "BTC", "30000")
    close(db, "TRY", day_of(4), "0.025")

    body = summary(client, user)

    lira = held(body, "TRY")
    assert lira["price_available"] is False and lira["price_source"] is None
    assert lira["current_price_usd"] is None and lira["current_value_usd"] is None
    assert lira["unrealized_pnl_usd"] is None
    assert_money(body["total_portfolio_value_usd"], "30000")
    assert_money(body["total_cost_usd"], "20000")
    assert body["unpriced_assets"] == ["TRY"]
    assert_money(body["unpriced_cost_basis"], "1200")
    assert candles.calls == []   # and nothing is fetched to fill the gap inside the request


def test_the_window_is_48_hours_from_the_closing_time(db):
    # The close of day D is the price at 00:00 of D + 1.
    day = date(2025, 6, 10)
    lira = asset(db, "TRY").id
    real = asset(db, "BRL").id

    def at(hour: int, second: int = 0) -> datetime:
        return datetime(2025, 6, 10, hour, 0, second, tzinfo=timezone.utc)

    close(db, "TRY", day - timedelta(days=3), "0.030")   # closed 8 June 00:00
    close(db, "BRL", day - timedelta(days=1), "0")       # a zero is not a price
    # 10 June 00:00:00 is exactly 48 h later: still inside. One second on: outside.
    assert latest_closes(db, [lira, real], now=at(0)) == {lira: (Decimal("0.03"), day - timedelta(days=3))}
    assert latest_closes(db, [lira, real], now=at(0, 1)) == {}

    close(db, "TRY", day - timedelta(days=2), "0.031")   # closed 9 June 00:00: 34 h before 10:00
    assert latest_closes(db, [lira], now=at(10)) == {lira: (Decimal("0.031"), day - timedelta(days=2))}

    close(db, "TRY", day - timedelta(days=1), "0.032")   # closed 10 June 00:00: 10 h before; the newest wins
    close(db, "TRY", day, "0.9")                         # closes 11 June 00:00: not a price yet at 10:00
    assert latest_closes(db, [lira], now=at(10)) == {lira: (Decimal("0.032"), day - timedelta(days=1))}
    assert latest_closes(db, [], now=at(10)) == {}


def test_the_close_is_only_the_last_step_and_only_for_fiat(client, db, user):
    # EUR has a live price (EURUSDT is streamed): 1.10 wins over the close 1.05.
    #   1000 EUR x 1.10 = 1100
    # GBP has the snapshot the sync stored on the holding: 1.25 wins over 1.30.
    #   100 GBP x 1.25 = 125
    # BNB is not a fiat currency: its stored close (300) is history, not a
    # current price, and with no live price it stays unpriced.
    holding(db, user, "EUR", "1000", "1")
    holding(db, user, "GBP", "100", "1.2", current_price_usd=Decimal("1.25"))
    holding(db, user, "BNB", "2", "250")
    set_price(db, "EUR", "1.10")
    for symbol, price in (("EUR", "1.05"), ("GBP", "1.30"), ("BNB", "300")):
        close(db, symbol, day_of(1), price)

    positions = {p.symbol: p for p in load_positions(db, user.id)}

    assert (positions["EUR"].price, positions["EUR"].price_source) == (Decimal("1.10"), "live")
    assert (positions["GBP"].price, positions["GBP"].price_source) == (Decimal("1.25"), "snapshot")
    assert (positions["BNB"].price, positions["BNB"].price_source) == (None, None)
    totals = summarize_positions(positions.values())
    assert totals.total_value == Decimal("1225")          # 1100 + 125
    assert totals.unpriced_assets == ["BNB"]
    assert totals.unpriced_cost_basis == Decimal("500")   # 2 x 250


def test_a_rupiah_balance_keeps_the_digits_of_the_inverted_close(client, db, user):
    # USDTIDRT closed at 15,000: one rupiah is 1/15000 = 0.000066666666666667
    # (18 places). 250,000,000 IDRT bought at 0.00006 (cost 15000):
    #   value      250000000 x 0.000066666666666667 = 16666.66666666675
    #   unrealized 16666.66666666675 - 15000        =  1666.66666666675
    # A current price kept in an 8-place column would be 0.00006667 and the
    # value 16667.50: 83 cents out on 16,667 dollars.
    holding(db, user, "IDRT", "250000000", "0.00006")
    close(db, "IDRT", day_of(1), "0.000066666666666667", source="binance:1/USDTIDRT")

    (position,) = load_positions(db, user.id)

    assert position.price == Decimal("0.000066666666666667") and position.price_source == "daily_close"
    assert position.value == Decimal("16666.66666666675")
    assert position.unrealized == Decimal("1666.66666666675")
    # Serialized as money, 8 places.
    row = held(summary(client, user), "IDRT")
    assert row["current_value_usd"] == "16666.66666667"
    assert row["unrealized_pnl_usd"] == "1666.66666667"
    assert row["current_price_usd"] == "0.00006667"


# ── Keeping the close up to date ────────────────────────────────────────────

def test_a_held_fiat_balance_is_a_need_of_its_holder(db, user, other_user):
    # Yesterday's close is the one that prices a balance now. A zero balance,
    # a coin and somebody else's balance are not this account's needs.
    holding(db, user, "TRY", "40000", "0.03")
    holding(db, user, "BRL", "0", "0.2")
    holding(db, user, "BTC", "1", "20000")
    holding(db, other_user, "IDRT", "1000000", "0.00006")

    assert daily_closes.user_needs(db, user.id) == {"TRY": day_of(1)}
    assert daily_closes.held_fiat_needs(db) == {"TRY": day_of(1), "IDRT": day_of(1)}

    # An older need of the same currency (a TRY-quoted trade ten days ago
    # needs it from the day before) is the one that counts.
    exchange_trade(db, user, "BTCTRY", "BTC", "TRY", "BUY", "1", "600000", days_ago(10))
    assert daily_closes.user_needs(db, user.id) == {"TRY": day_of(11)}


def test_the_worker_fetches_the_close_and_the_balance_is_priced(client, db, user, other_user, candles):
    # Two accounts hold lira; USDTTRY closed yesterday at 40: one lira is 0.025.
    #   40000 x 0.025 = 1000        8000 x 0.025 = 200
    synced(db, user)
    holding(db, user, "TRY", "40000", "0.03")
    holding(db, other_user, "TRY", "8000", "0.03")
    candles.add("USDTTRY", day_of(1), ["40"])
    assert held(summary(client, user), "TRY")["price_available"] is False   # nothing stored yet
    assert candles.calls == []
    versions = user_version(user.id), user_version(other_user.id)

    worker_pass()

    # The three direct markets do not exist, then the inverse one answers.
    assert [call["symbol"] for call in candles.calls] == ["TRYUSDT", "TRYBUSD", "TRYUSDC", "USDTTRY"]
    stored = db.query(HistoricDailyClose.day, HistoricDailyClose.close_usd, HistoricDailyClose.source).all()
    assert [tuple(row) for row in stored] == [(day_of(1), Decimal("0.025"), "binance:1/USDTTRY")]
    # Both holders' cached portfolios were dropped, so the price shows at once.
    assert user_version(user.id) != versions[0] and user_version(other_user.id) != versions[1]
    lira = held(summary(client, user), "TRY")
    assert lira["price_source"] == "daily_close"
    assert_money(lira["current_value_usd"], "1000")
    assert_money(held(summary(client, other_user), "TRY")["current_value_usd"], "200")

    # The next pass is inside the interval: it does not even look. And a look
    # finds yesterday's close stored: nothing to ask until tomorrow.
    worker_pass()
    assert len(candles.calls) == 4
    assert daily_closes.ensure_held_fiat_closes() == {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }
    assert len(candles.calls) == 4


def test_the_worker_does_nothing_while_binance_is_switched_off_or_nobody_holds_fiat(db, user, candles, monkeypatch):
    holding(db, user, "BTC", "1", "20000")
    worker_pass()
    assert candles.calls == []   # no fiat balance anywhere

    holding(db, user, "TRY", "40000", "0.03")
    candles.add("USDTTRY", day_of(1), ["40"])
    monkeypatch.setattr(daily_closes, "FETCH_ENABLED", False)
    worker_pass()
    assert daily_closes.refresh_held_fiat_closes() is None
    assert candles.calls == [] and db.query(HistoricDailyClose).count() == 0


def test_a_currency_with_no_market_stays_unpriced_and_the_refresh_says_so(client, db, user, candles):
    # No UAHUSDT and no USDTUAH (nor the BUSD and USDC ones).
    synced(db, user)
    holding(db, user, "UAH", "10000", "0.025")

    worker_pass()

    assert [call["symbol"] for call in candles.calls] == [
        "UAHUSDT", "UAHBUSD", "UAHUSDC", "USDTUAH", "BUSDUAH", "USDCUAH",
    ]
    hryvnia = held(summary(client, user), "UAH")
    assert hryvnia["price_available"] is False and hryvnia["price_source"] is None

    response = client.post(REFRESH_URL, headers=user.headers)
    assert response.status_code == 200, response.text
    report = response.json()["historic_prices"]
    assert report["status"] == "partial" and report["stored_days"] == 0
    assert report["unavailable"] == [{
        "asset": "UAH", "from": day_of(1).isoformat(), "to": day_of(1).isoformat(), "days": 1,
        "reason": "not_listed_on_binance",
    }]


def test_the_refresh_route_prices_the_callers_fiat_balance(client, db, user, candles):
    # An exchange-mode account whose lira close was never fetched (no worker
    # pass yet). USDTTRY closed yesterday at 32: 1/32 = 0.03125.
    #   40000 x 0.03125 = 1250, against a cost of 40000 x 0.03 = 1200: +50
    synced(db, user)
    holding(db, user, "TRY", "40000", "0.03")
    candles.add("USDTTRY", day_of(1), ["32"])

    response = client.post(REFRESH_URL, headers=user.headers)

    assert response.status_code == 200, response.text
    assert response.json()["historic_prices"] == {
        "status": "complete", "stored_days": 1, "requests": 4, "assets": ["TRY"],
        "unavailable": [], "unavailable_truncated": False,
    }
    lira = held(summary(client, user), "TRY")
    assert lira["price_source"] == "daily_close"
    assert_money(lira["current_price_usd"], "0.03125")
    assert_money(lira["current_value_usd"], "1250")
    assert_money(lira["unrealized_pnl_usd"], "50")


def test_a_manual_lira_deposit_is_priced_after_the_write(client, db, user, candles):
    # A ledger-mode account records a deposit of 40,000 TRY worth 1300 dollars
    # at the time. The write's background refresh fetches yesterday's close
    # (USDTTRY at 40, so 0.025) because the account now holds lira.
    #   value 40000 x 0.025 = 1000, cost 1300, unrealized -300
    candles.add("USDTTRY", day_of(1), ["40"])

    post_transfer(client, user, "TRY", "deposit", "40000", days_ago(30), usd_value="1300")

    lira = held(summary(client, user), "TRY")
    assert lira["price_available"] is True and lira["price_source"] == "daily_close"
    assert_money(lira["current_value_usd"], "1000")
    assert_money(lira["cost_basis_usd"], "1300")
    assert_money(lira["unrealized_pnl_usd"], "-300")
