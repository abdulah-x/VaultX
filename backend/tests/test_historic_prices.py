"""The USD price of an asset at a past moment, and the daily closes behind it.

One rule (services/analytics/historic_prices.py) values every amount that is
not in dollars: a stored tick within 48 hours of the moment, else the nearest
stored daily close within 48 hours, else the current price when the moment
itself is in the last 48 hours, else unknown. The recorded realized P&L and
the replayed one both read it, so they cannot disagree, and a years-old trade
is never valued at today's price.

The daily closes come from Binance's public candles
(services/binance/daily_closes.py), fetched for the assets and days one user's
history needs. The `candles` fixture is that market-data client, faked.

Every test states its arithmetic and asserts exact amounts.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from api.trade_import import history_usd_rate, recompute_realized_pnl
from core.cache import user_version
from database.models import HistoricDailyClose, Trade, Transfer
from services.analytics.historic_prices import HistoricPrices
from services.analytics.valuation import QuoteConverter
from services.binance import client as binance_client
from services.binance import daily_closes
from services.scheduler.throttle import MeteredClient

from tests.fake_binance import FakeBinance, binance_error
from tests.test_migrations import scratch_database  # noqa: F401  (a fixture, for the slow migration test)
from tests.support import (
    asset, assert_error, assert_money, days_ago, exchange_trade, exchange_transfer, post_trade, post_transfer,
    price_point, set_price, utc_now,
)

REFRESH_URL = "/api/trades/historic-prices/refresh"


def today():
    return datetime.now(timezone.utc).date()


def day_of(days_back: int):
    return today() - timedelta(days=days_back)


def close(db, symbol: str, day, price: str) -> None:
    """One stored daily close."""
    db.add(HistoricDailyClose(asset_id=asset(db, symbol).id, day=day, close_usd=Decimal(price), source="test"))
    db.commit()


def closes(db, symbol: str) -> dict:
    db.expire_all()
    rows = db.query(HistoricDailyClose).filter(HistoricDailyClose.asset_id == asset(db, symbol).id).all()
    return {row.day: row.close_usd for row in rows}


def at(day, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour)


def realized_of(db, trade_id):
    db.expire_all()
    return db.query(Trade.realized_pnl_usd).filter(Trade.id == trade_id).scalar()


def trade_based(client, account):
    response = client.get("/api/pnl/comprehensive?days=0", headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()["detailed_pnl"]["trade_based"]


def refresh(client, account):
    response = client.post(REFRESH_URL, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


# ── The rule ────────────────────────────────────────────────────────────────

def test_a_stored_tick_near_the_moment_wins_over_the_daily_close(db):
    day = day_of(400)
    moment = at(day, 15)
    price_point(db, "BNB", "300", moment - timedelta(hours=2))
    close(db, "BNB", day, "999")

    assert HistoricPrices(db).price_at(asset(db, "BNB").id, moment) == (Decimal("300"), False)


def test_a_later_tick_is_used_when_it_is_nearer_than_a_stale_earlier_one(db):
    moment = at(day_of(400), 15)
    bnb = asset(db, "BNB").id
    price_point(db, "BNB", "300", moment - timedelta(hours=5))
    price_point(db, "BNB", "320", moment + timedelta(minutes=30))
    assert HistoricPrices(db).stored_price(bnb, moment) == Decimal("320")  # 30 minutes beats 5 hours

    fresh = at(day_of(300), 15)
    price_point(db, "BNB", "400", fresh - timedelta(minutes=40))
    price_point(db, "BNB", "410", fresh + timedelta(minutes=1))
    assert HistoricPrices(db).stored_price(bnb, fresh) == Decimal("400")  # under an hour old: used as it is


def test_without_a_tick_the_nearest_daily_close_is_used(db):
    # The close of a day is the price at its end, 00:00 of the next day.
    day = day_of(400)
    close(db, "BNB", day - timedelta(days=1), "100")   # closes at `day` 00:00
    close(db, "BNB", day, "200")                       # closes at `day + 1` 00:00
    prices = HistoricPrices(db)
    bnb = asset(db, "BNB").id

    assert prices.stored_price(bnb, at(day, 3)) == Decimal("100")    # 3 h after one close, 21 h before the next
    assert prices.stored_price(bnb, at(day, 15)) == Decimal("200")   # 15 h after, 9 h before
    assert prices.stored_price(bnb, at(day, 12)) == Decimal("100")   # a tie goes to the earlier one


def test_a_close_more_than_two_days_from_the_moment_is_not_used(db):
    day = day_of(400)
    close(db, "BNB", day - timedelta(days=4), "100")   # closed 3 days and 15 hours before the moment
    close(db, "BNB", day + timedelta(days=3), "500")   # closes 3 days and 9 hours after it
    set_price(db, "BNB", "600")

    assert HistoricPrices(db).price_at(asset(db, "BNB").id, at(day, 15)) == (None, False)


def test_the_current_price_stands_in_only_for_a_recent_moment(db):
    set_price(db, "BNB", "250")
    bnb = asset(db, "BNB").id
    prices = HistoricPrices(db)

    assert prices.price_at(bnb, utc_now() - timedelta(hours=1)) == (Decimal("250"), True)
    assert prices.price_at(bnb, utc_now() - timedelta(hours=47)) == (Decimal("250"), True)
    assert prices.price_at(bnb, utc_now() - timedelta(hours=49)) == (None, False)   # two days and an hour: too old
    assert prices.price_at(bnb, at(day_of(400), 15)) == (None, False)               # never today's price


def test_the_recorded_rate_and_the_analytics_rate_are_the_same_rule(db):
    """Whatever one answers for (asset, moment), the other answers too."""
    day = day_of(400)
    close(db, "BNB", day, "200")
    close(db, "BTC", day - timedelta(days=30), "20000")
    price_point(db, "BTC", "21000", at(day, 14))
    set_price(db, "BNB", "600")
    set_price(db, "ETH", "3000")
    asset(db, "ZZZ")
    moments = [at(day, 15), at(day - timedelta(days=30), 20), at(day - timedelta(days=90), 12),
               utc_now() - timedelta(hours=3)]
    recorded = history_usd_rate(db)
    converter = QuoteConverter(db)

    answers = {}
    for symbol in ("BNB", "BTC", "ETH", "ZZZ", "USDT"):
        for moment in moments:
            answers[(symbol, moment)] = recorded(symbol, moment)
            assert converter.asset_usd_price(asset(db, symbol).id, moment) == answers[(symbol, moment)]

    assert answers[("BNB", moments[0])] == Decimal("200")       # that day's close
    assert answers[("BTC", moments[0])] == Decimal("21000")     # a tick an hour before
    assert answers[("BTC", moments[1])] == Decimal("20000")     # 4 h before its day's close
    assert answers[("BNB", moments[2])] is None                 # nothing stored near it
    assert answers[("ETH", moments[2])] is None                 # a current price is not history
    assert answers[("ETH", moments[3])] == Decimal("3000")      # three hours ago: the current price
    assert answers[("ZZZ", moments[3])] is None                 # recent, but no current price either
    assert all(answers[("USDT", moment)] == Decimal("1") for moment in moments)


# ── An old non-dollar round trip ────────────────────────────────────────────

def old_bnb_round_trip(client, account):
    """Buy 10 ETH for 5 BNB, sell them ten days later for 6 BNB, over a year ago."""
    post_trade(client, account, "ETHBNB", "BUY", "10", "0.5", at(day_of(400), 15))
    return post_trade(client, account, "ETHBNB", "SELL", "10", "0.6", at(day_of(390), 15))["trade"]["id"]


def test_an_old_bnb_quoted_round_trip_is_priced_from_daily_closes(client, db, user, candles):
    # BNB closed at 200 on the day of the buy and at 300 on the day of the sale.
    #   buy  10 ETH for 5 BNB   -> cost     5 x 200 = 1000
    #   sell 10 ETH for 6 BNB   -> proceeds 6 x 300 = 1800 -> realized +800
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    set_price(db, "BNB", "600")   # today's price must play no part

    sale = old_bnb_round_trip(client, user)

    assert closes(db, "BNB") == {day_of(400): Decimal("200"), day_of(390): Decimal("300")}
    assert realized_of(db, sale) == Decimal("800")
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "800")       # recorded == replayed
    assert replayed["non_usd_trades_excluded"] == 0
    eth = next(a for a in replayed["assets"] if a["symbol"] == "ETH")
    assert_money(eth["realized_pnl"], "800")
    assert_money(eth["current_position"], "0")


def test_an_old_trade_with_no_price_anywhere_is_unknown_in_both(client, db, user, candles):
    # No candle, no tick. BNB trades at 600 today: valuing the trades at that
    # would report 5 x 600 = 3000 cost, 6 x 600 = 3600 proceeds, +600. It is
    # not known what BNB was worth then, so nothing is reported.
    set_price(db, "BNB", "600")
    set_price(db, "ETH", "3000")

    sale = old_bnb_round_trip(client, user)

    assert realized_of(db, sale) is None
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "0")
    assert replayed["non_usd_trades_excluded"] == 2
    assert closes(db, "BNB") == {}


def test_a_recent_trade_may_use_the_current_price(client, db, user):
    # Entered within the last two days, no tick stored yet: BNB at 300 now.
    #   buy  10 ETH for 5 BNB -> 1500;  sell for 6 BNB -> 1800;  realized +300
    set_price(db, "BNB", "300")
    post_trade(client, user, "ETHBNB", "BUY", "10", "0.5", utc_now() - timedelta(hours=3))
    sale = post_trade(client, user, "ETHBNB", "SELL", "10", "0.6", utc_now() - timedelta(hours=2))["trade"]["id"]

    assert realized_of(db, sale) == Decimal("300")
    assert_money(trade_based(client, user)["realized_pnl"], "300")


def test_an_unpriced_sale_still_leaves_the_position_in_both_replays(client, db, user):
    #   buy 10 ETH for 1000 USDT          position 10, cost 1000 (100 each)
    #   sell 4 ETH for BNB, BNB unpriced  unknown result; 4 ETH and 400 of cost are gone
    #   sell 8 ETH for 1200 USDT          only 6 are left: 1200 x 6/8 = 900 - 600 = +300
    # (Matching the last sale against all 10 would report 8 x 50 = 400.)
    exchange_trade(db, user, "ETHUSDT", "ETH", "USDT", "BUY", "10", "100", at(day_of(400), 12))
    unpriced = exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "SELL", "4", "0.5", at(day_of(395), 12))
    last = exchange_trade(db, user, "ETHUSDT", "ETH", "USDT", "SELL", "8", "150", at(day_of(390), 12))
    recompute_realized_pnl(db, user.id)
    db.commit()

    assert realized_of(db, unpriced.id) is None
    assert realized_of(db, last.id) == Decimal("300")
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "300")
    assert replayed["non_usd_trades_excluded"] == 1


def test_a_dollar_quoted_history_is_untouched_and_asks_binance_nothing(client, db, user, candles):
    #   buy 2 BTC at 100 (fee 1 USDT), sell 1 at 150 (fee 1 USDT): 150 - 100 = +50
    post_trade(client, user, "BTCUSDT", "BUY", "2", "100", at(day_of(400), 12), fee="1", fee_asset="USDT")
    sale = post_trade(client, user, "BTCUSDT", "SELL", "1", "150", at(day_of(390), 12),
                      fee="1", fee_asset="USDT")["trade"]["id"]

    assert candles.calls == []
    assert realized_of(db, sale) == Decimal("50")
    assert_money(trade_based(client, user)["realized_pnl"], "50")
    assert db.query(HistoricDailyClose).count() == 0


# ── The fetcher ─────────────────────────────────────────────────────────────

def test_the_fetcher_stores_what_a_history_needs_and_skips_stored_days(client, db, user, candles):
    # A BNB-quoted trade ten days ago needs BNB from the day before it up to
    # yesterday: eleven days.
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(10))
    candles.add("BNBUSDT", day_of(11), [str(300 + n) for n in range(11)])
    charged = []

    first = daily_closes.ensure_user_closes(user.id, charge=charged.append)

    assert first == {
        "status": "complete", "stored_days": 11, "requests": 1, "assets": ["BNB"],
        "unavailable": [], "unavailable_truncated": False,
    }
    assert charged == [2]  # one candle request, weight 2
    assert closes(db, "BNB") == {day_of(11 - n): Decimal(300 + n) for n in range(11)}
    assert db.query(HistoricDailyClose.source).distinct().all() == [("binance:BNBUSDT",)]

    again = daily_closes.ensure_user_closes(user.id)
    assert again["stored_days"] == 0 and again["requests"] == 0 and len(candles.calls) == 1

    # One day goes missing: only that day is asked for.
    db.query(HistoricDailyClose).filter(HistoricDailyClose.day == day_of(5)).delete()
    db.commit()
    repaired = daily_closes.ensure_user_closes(user.id)
    assert repaired["stored_days"] == 1 and repaired["requests"] == 1
    asked = candles.calls[-1]
    start = datetime.fromtimestamp(asked["startTime"] / 1000, tz=timezone.utc)
    end = datetime.fromtimestamp(asked["endTime"] / 1000, tz=timezone.utc)
    assert start.date() == end.date() == day_of(5) and asked["symbol"] == "BNBUSDT"


def test_fees_and_deposits_without_a_value_are_needs_too(client, db, user, candles):
    # A fee charged in BNB on a dollar pair, and an ETH deposit stored without
    # a USD value: both coins are needed from the day before.
    exchange_trade(db, user, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", days_ago(5),
                   commission=Decimal("0.01"), commission_asset="BNB")
    exchange_transfer(db, user, "ETH", "deposit", "2", days_ago(3))
    exchange_transfer(db, user, "SOL", "deposit", "2", days_ago(3), usd_value=Decimal("40"))  # already valued
    exchange_transfer(db, user, "ADA", "deposit", "2", days_ago(3), status="pending")        # does not count yet

    assert daily_closes.user_needs(db, user.id) == {"BNB": day_of(6), "ETH": day_of(4)}
    # Rows about to be imported count before they are stored.
    extra = daily_closes.trade_row_needs([
        {"quote_symbol": "BTC", "commission": Decimal("0.1"), "commission_asset": "DOT", "executed_at": days_ago(20)},
        {"quote_symbol": "USDT", "commission": Decimal("0"), "commission_asset": "BNB", "executed_at": days_ago(30)},
    ])
    assert daily_closes.user_needs(db, user.id, extra) == {
        "BNB": day_of(6), "ETH": day_of(4), "BTC": day_of(21), "DOT": day_of(21),
    }


def test_days_binance_has_nothing_for_are_reported_and_not_asked_for_again(client, db, user, candles):
    # Needed from eleven days back; the pair only has candles for the last six.
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(10))
    candles.add("BNBUSDT", day_of(6), ["300"] * 6)
    gap = {
        "asset": "BNB", "from": day_of(11).isoformat(), "to": day_of(7).isoformat(), "days": 5,
        "reason": "no_data_on_binance",
    }

    first = daily_closes.ensure_user_closes(user.id)
    assert first["status"] == "partial" and first["stored_days"] == 6 and first["unavailable"] == [gap]

    second = daily_closes.ensure_user_closes(user.id)
    assert second["requests"] == 0 and second["unavailable"] == [gap]   # still missing, not asked again

    forced = daily_closes.ensure_user_closes(user.id, force=True)
    assert forced["requests"] == 1 and forced["stored_days"] == 0


def test_a_coin_binance_never_listed_is_reported(client, db, user, candles):
    exchange_trade(db, user, "ETHZZZ", "ETH", "ZZZ", "BUY", "1", "0.5", days_ago(3))

    report = daily_closes.ensure_user_closes(user.id)

    assert report["status"] == "partial" and report["stored_days"] == 0
    assert report["unavailable"] == [{
        "asset": "ZZZ", "from": day_of(4).isoformat(), "to": day_of(1).isoformat(), "days": 4,
        "reason": "not_listed_on_binance",
    }]
    assert [call["symbol"] for call in candles.calls] == ["ZZZUSDT", "ZZZBUSD", "ZZZUSDC"]


def test_a_long_history_is_read_a_thousand_days_at_a_time(client, db, user, candles):
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(1500))
    candles.add("BNBUSDT", day_of(1501), ["300"] * 1501)

    report = daily_closes.ensure_user_closes(user.id)

    assert report["status"] == "complete" and report["stored_days"] == 1501 and report["requests"] == 2
    assert len(closes(db, "BNB")) == 1501


def test_the_request_cap_leaves_the_rest_for_the_next_run(client, db, user, candles, monkeypatch):
    monkeypatch.setattr(daily_closes, "MAX_CALLS", 1)
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(1500))
    candles.add("BNBUSDT", day_of(1501), ["300"] * 1501)

    first = daily_closes.ensure_user_closes(user.id)
    assert first["status"] == "partial" and first["stored_days"] == 1000
    assert first["unavailable"] == [{
        "asset": "BNB", "from": day_of(501).isoformat(), "to": day_of(1).isoformat(), "days": 501,
        "reason": "call_limit_reached",
    }]

    second = daily_closes.ensure_user_closes(user.id)   # not held back by a cooldown
    assert second["status"] == "complete" and second["stored_days"] == 501


def test_the_scheduler_budget_is_charged_for_candle_requests():
    acquired = []

    class Budget:
        def acquire(self, weight, job):
            acquired.append((weight, job))

    MeteredClient(object(), Budget(), "the-job").charge_weight(2)

    assert acquired == [(2, "the-job")]


# ── Failure never fails the write ───────────────────────────────────────────

def test_binance_failing_does_not_fail_the_write_and_the_retry_prices_it(client, db, user, candles):
    candles.fail(ConnectionError("no route to host"))

    sale = old_bnb_round_trip(client, user)   # both writes answer 201

    assert realized_of(db, sale) is None and closes(db, "BNB") == {}
    requests_made = len(candles.calls)
    assert requests_made == 1   # the second write found the asset on its failure cooldown
    report = daily_closes.ensure_user_closes(user.id)
    assert report["status"] == "partial" and report["requests"] == 0
    assert {(item["asset"], item["reason"]) for item in report["unavailable"]} == {("BNB", "binance_unavailable")}

    # Binance is back. The retry route asks again at once and values the history.
    candles.recover()
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    before = user_version(user.id)

    body = refresh(client, user)

    assert body["recomputed"] is True and body["historic_prices"]["stored_days"] == 2
    assert realized_of(db, sale) == Decimal("800")           # 6 x 300 - 5 x 200
    assert_money(trade_based(client, user)["realized_pnl"], "800")
    assert user_version(user.id) != before                   # cached results were dropped


def test_no_market_data_client_at_all_is_reported_not_raised(client, db, user, monkeypatch):
    def unreachable(testnet):
        raise binance_client.BinanceUnavailableError("Could not reach Binance. Try again shortly.")

    monkeypatch.setattr(binance_client, "_public_client_blocking", unreachable)

    sale = old_bnb_round_trip(client, user)

    assert realized_of(db, sale) is None
    report = daily_closes.ensure_user_closes(user.id)
    assert report["status"] == "partial"
    assert {item["reason"] for item in report["unavailable"]} == {"binance_unavailable"}


def test_a_rate_limit_stops_the_run(client, db, user, candles):
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(3))
    exchange_trade(db, user, "ETHBTC", "ETH", "BTC", "BUY", "1", "0.05", days_ago(3))
    candles.add("BNBUSDT", day_of(4), ["300"] * 4)
    candles.add("BTCUSDT", day_of(4), ["50000"] * 4)
    candles.fail(binance_error(-1003, "Too many requests", status=429))

    report = daily_closes.ensure_user_closes(user.id)

    assert len(candles.calls) == 1   # the first refusal ends it
    assert {(item["asset"], item["reason"]) for item in report["unavailable"]} == {
        ("BNB", "rate_limited"), ("BTC", "rate_limited"),
    }


def test_the_fetch_can_be_switched_off(client, db, user, candles, monkeypatch):
    monkeypatch.setattr(daily_closes, "FETCH_ENABLED", False)
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", days_ago(3))
    candles.add("BNBUSDT", day_of(4), ["300"] * 4)

    report = daily_closes.ensure_user_closes(user.id)

    assert report["status"] == "disabled" and candles.calls == []
    assert {item["reason"] for item in report["unavailable"]} == {"fetch_disabled"}


# ── Deposits ────────────────────────────────────────────────────────────────

def test_a_deposit_without_a_usd_value_is_priced_from_the_close(client, db, user, candles):
    # ETH closed at 1000 on the day 2 ETH arrived: cost 2000, 1000 each.
    #   sell 1 ETH for 1500 USDT ten days later -> 1500 - 1000 = +500
    candles.add("ETHUSDT", day_of(400), ["1000"])

    deposit = post_transfer(client, user, "ETH", "deposit", "2", at(day_of(400), 15))
    sale = post_trade(client, user, "ETHUSDT", "SELL", "1", "1500", at(day_of(390), 15))["trade"]["id"]

    assert deposit["usd_value"] is None   # nothing was known when it was written
    assert realized_of(db, sale) == Decimal("500")
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "500")
    assert replayed["deposits_without_usd_value"] == 0


def test_a_binance_deposit_gets_its_usd_value_from_the_close_at_import(client, db, user, exchange, candles):
    arrived = at(day_of(60), 15)
    wallet = FakeBinance()
    wallet.add_deposit("d1", "ETH", "2", arrived)
    exchange.connect(user, wallet, auto_sync=False)
    candles.add("ETHUSDT", day_of(60), ["1000"])

    response = client.post("/api/transfers/import", params={"days_back": 80}, headers=user.headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["imported"] == 1 and body["historic_prices"]["stored_days"] == 1
    db.expire_all()
    assert db.query(Transfer.usd_value).filter(Transfer.user_id == user.id).scalar() == Decimal("2000")


# ── The Binance trade import ────────────────────────────────────────────────

def test_a_binance_import_fetches_the_closes_before_it_records_the_pnl(client, db, user, exchange, candles):
    # BTC closed at 20000 on the day of the buy and 30000 on the day of the sale.
    #   buy  1 ETH for 0.05 BTC -> cost     0.05 x 20000 = 1000
    #   sell 1 ETH for 0.06 BTC -> proceeds 0.06 x 30000 = 1800 -> realized +800
    account = FakeBinance(balances={"ETH": "0"})
    account.add_trade("ETHBTC", "BUY", "1", "0.05", at(day_of(100), 15))
    account.add_trade("ETHBTC", "SELL", "1", "0.06", at(day_of(90), 15))
    exchange.connect(user, account, auto_sync=False)
    candles.add("BTCUSDT", day_of(100), ["20000"])
    candles.add("BTCUSDT", day_of(90), ["30000"])

    response = client.post("/api/trades/import", params={"symbol": "ETHBTC", "days_back": 120}, headers=user.headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["import_results"]["imported_new"] == 2
    assert body["historic_prices"]["status"] == "partial"          # the other days have no candle
    assert body["historic_prices"]["stored_days"] == 2
    db.expire_all()
    sale = db.query(Trade).filter(Trade.user_id == user.id, Trade.side == "SELL").one()
    assert sale.realized_pnl_usd == Decimal("800")
    assert_money(trade_based(client, user)["realized_pnl"], "800")


def test_an_import_with_nothing_new_still_applies_prices_that_arrived(client, db, user, exchange, candles):
    account = FakeBinance(balances={"ETH": "0"})
    account.add_trade("ETHBTC", "BUY", "1", "0.05", at(day_of(100), 15))
    account.add_trade("ETHBTC", "SELL", "1", "0.06", at(day_of(90), 15))
    exchange.connect(user, account, auto_sync=False)
    params = {"symbol": "ETHBTC", "days_back": 120}

    first = client.post("/api/trades/import", params=params, headers=user.headers)
    assert first.status_code == 200 and first.json()["historic_prices"]["stored_days"] == 0
    db.expire_all()
    sale = db.query(Trade).filter(Trade.user_id == user.id, Trade.side == "SELL").one()
    assert sale.realized_pnl_usd is None   # BTC had no price on those days

    candles.add("BTCUSDT", day_of(100), ["20000"])
    candles.add("BTCUSDT", day_of(90), ["30000"])
    refresh(client, user)   # asks again (the empty days were only just checked)

    assert realized_of(db, sale.id) == Decimal("800")


# ── The retry route, and other accounts ─────────────────────────────────────

def test_the_refresh_route_is_for_signed_in_owners_only(client, db, user):
    assert_error(client.post(REFRESH_URL), 401)
    guest = client.post("/api/auth/guest")
    if guest.status_code == 200:   # only when the demo account exists
        headers = {"Authorization": f"Bearer {guest.json()['access_token']}"}
        assert client.post(REFRESH_URL, headers=headers).status_code == 403

    body = refresh(client, user)   # nothing to price: still fine
    assert body == {
        "success": True, "recomputed": True,
        "historic_prices": {
            "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
            "unavailable": [], "unavailable_truncated": False,
        },
    }


def test_the_refresh_route_is_rate_limited_per_user(client, db, user, other_user):
    for _ in range(4):
        assert client.post(REFRESH_URL, headers=user.headers).status_code == 200

    assert_error(client.post(REFRESH_URL, headers=user.headers), 429, "RATE_LIMITED")
    assert client.post(REFRESH_URL, headers=other_user.headers).status_code == 200


def test_one_accounts_refresh_asks_only_for_its_own_needs_and_reprices_whom_it_priced(
        client, db, user, other_user, make_user, candles):
    # Three accounts. `user` and `other_user` made the same BNB-quoted round
    # trip (5 x 200 = 1000 in, 6 x 300 = 1800 out, +800); `other_user` also
    # has a BTC-quoted trade, and `third` only BTC-quoted ones.
    third = make_user()
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "10", "0.5", at(day_of(400), 15))
    my_sale = exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "SELL", "10", "0.6", at(day_of(390), 15))
    exchange_trade(db, other_user, "SOLBTC", "SOL", "BTC", "BUY", "1", "0.05", at(day_of(400), 15))
    exchange_trade(db, other_user, "ETHBNB", "ETH", "BNB", "BUY", "10", "0.5", at(day_of(400), 15))
    their_sale = exchange_trade(db, other_user, "ETHBNB", "ETH", "BNB", "SELL", "10", "0.6", at(day_of(390), 15))
    exchange_trade(db, third, "ETHBTC", "ETH", "BTC", "BUY", "1", "0.05", at(day_of(400), 15))
    third_sale = exchange_trade(db, third, "ETHBTC", "ETH", "BTC", "SELL", "1", "0.06", at(day_of(390), 15))
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    candles.add("BTCUSDT", day_of(400), ["20000"])
    their_version = user_version(other_user.id)
    third_version = user_version(third.id)

    refresh(client, user)

    assert {call["symbol"] for call in candles.calls} == {"BNBUSDT"}   # BTC is the other accounts' need
    assert realized_of(db, my_sale.id) == Decimal("800")
    # The BNB closes this refresh stored price the other account's BNB trades
    # too: its recorded figure is derived again (after the response) and its
    # cached results are dropped.
    assert realized_of(db, their_sale.id) == Decimal("800")
    assert user_version(other_user.id) != their_version
    # The third account has nothing in BNB: untouched, and BTC was never asked for.
    assert realized_of(db, third_sale.id) is None
    assert user_version(third.id) == third_version
    assert closes(db, "BTC") == {}
    assert pending_reprices() == (0, 0)

    # Nothing new is stored by asking again, so nobody else is replayed again.
    their_version = user_version(other_user.id)
    assert refresh(client, user)["historic_prices"]["stored_days"] == 0
    assert user_version(other_user.id) == their_version

    refresh(client, third)   # its own refresh asks for BTC, which has no candle for the sale
    assert realized_of(db, third_sale.id) is None


# ── Closes fetched for one account reach the others ─────────────────────────

def pending_reprices():
    """(notes of stored days not yet turned into accounts, accounts queued)."""
    return (
        daily_closes._redis(lambda r: r.llen(daily_closes._FANOUT_KEY), 0),
        daily_closes._redis(lambda r: r.scard(daily_closes._PENDING_KEY), 0),
    )


def bnb_round_trip_rows(db, account):
    """The round trip of `old_bnb_round_trip` as imported rows; the sale's id."""
    exchange_trade(db, account, "ETHBNB", "ETH", "BNB", "BUY", "10", "0.5", at(day_of(400), 15))
    return exchange_trade(db, account, "ETHBNB", "ETH", "BNB", "SELL", "10", "0.6", at(day_of(390), 15)).id


def test_a_write_by_one_account_prices_another_accounts_old_trades(client, db, user, other_user, make_user, candles):
    # B holds an old BNB-quoted round trip nobody could price. A then enters a
    # BNB-quoted trade of its own on the day of B's sale; the write's background
    # refresh fetches BNB from the day before A's trade on, which is where
    # B's sale is. B's buy (ten days earlier) is not in A's range.
    #   B: buy 10 ETH for 5 BNB (unpriced), sell 10 ETH for 6 BNB at 300 = 1800
    #      -> still unknown: the cost of the buy is not known.
    their_sale = bnb_round_trip_rows(db, other_user)
    third = make_user()
    exchange_trade(db, third, "ETHUSDT", "ETH", "USDT", "BUY", "1", "100", at(day_of(400), 15))
    third_sale = exchange_trade(db, third, "ETHUSDT", "ETH", "USDT", "SELL", "1", "150", at(day_of(390), 15))
    recompute_realized_pnl(db, third.id)
    db.commit()
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    their_version, third_version = user_version(other_user.id), user_version(third.id)

    post_trade(client, user, "ETHBNB", "BUY", "1", "0.5", at(day_of(390), 15))

    assert closes(db, "BNB") == {day_of(390): Decimal("300")}   # A's need starts the day before its trade
    assert realized_of(db, their_sale) is None                    # B's buy is still unpriced...
    assert user_version(other_user.id) != their_version           # ...but B was replayed: its analytics changed
    assert user_version(third.id) == third_version                # a dollar-only account is left alone
    assert realized_of(db, third_sale.id) == Decimal("50")

    # A enters an older trade: now the day of B's buy is fetched as well.
    #   B: cost 5 x 200 = 1000, proceeds 6 x 300 = 1800 -> +800
    their_version = user_version(other_user.id)
    post_trade(client, user, "ETHBNB", "BUY", "1", "0.5", at(day_of(400), 15))

    assert closes(db, "BNB") == {day_of(400): Decimal("200"), day_of(390): Decimal("300")}
    assert realized_of(db, their_sale) == Decimal("800")
    assert user_version(other_user.id) != their_version
    assert user_version(third.id) == third_version
    assert_money(trade_based(client, other_user)["realized_pnl"], "800")   # recorded == replayed
    assert pending_reprices() == (0, 0)


def test_only_accounts_with_an_amount_near_the_new_days_are_affected(db, user, other_user, make_user):
    # Closes stored for days 400..390 back price moments from 48 h before the
    # first closing time (00:00 of day 399) to 48 h after the last (00:00 of
    # day 389): that is 00:00 of day 401 to 00:00 of day 387.
    bnb = asset(db, "BNB").id
    quoted, fee_payer, depositor, valued, outside, dollars = (make_user() for _ in range(6))
    exchange_trade(db, quoted, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", at(day_of(395), 15))
    exchange_trade(db, fee_payer, "BTCUSDT", "BTC", "USDT", "BUY", "1", "100", at(day_of(401), 1),
                   commission=Decimal("0.01"), commission_asset="BNB")
    exchange_transfer(db, depositor, "BNB", "deposit", "2", at(day_of(388), 23))
    exchange_transfer(db, valued, "BNB", "deposit", "2", at(day_of(395), 15), usd_value=Decimal("40"))
    exchange_trade(db, outside, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", at(day_of(402), 23))   # an hour too early
    exchange_trade(db, outside, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", at(day_of(387), 1))    # an hour too late
    exchange_trade(db, dollars, "BNBUSDT", "BNB", "USDT", "BUY", "1", "300", at(day_of(395), 15)) # BNB is the base
    exchange_trade(db, user, "ETHBNB", "ETH", "BNB", "BUY", "1", "0.5", at(day_of(395), 15))

    found = daily_closes.affected_users(db, bnb, day_of(400), day_of(390), except_user=user.id)

    assert found == sorted([quoted.id, fee_payer.id, depositor.id])


def test_the_reprice_cap_leaves_the_rest_queued_for_the_next_pass(
        client, db, user, other_user, make_user, candles, monkeypatch):
    # A's refresh stores BNB closes that price two other accounts; one run may
    # reprice one. The other stays queued and the next pass (any later
    # background run, or the worker's loop) reprices it.
    monkeypatch.setattr(daily_closes, "REPRICE_USERS_PER_RUN", 1)
    third = make_user()
    mine = bnb_round_trip_rows(db, user)
    sales = {other_user.id: bnb_round_trip_rows(db, other_user), third.id: bnb_round_trip_rows(db, third)}
    versions = {account_id: user_version(account_id) for account_id in sales}
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])

    refresh(client, user)

    assert realized_of(db, mine) == Decimal("800")
    done = [account_id for account_id, sale in sales.items() if realized_of(db, sale) == Decimal("800")]
    waiting = [account_id for account_id, sale in sales.items() if realized_of(db, sale) is None]
    assert len(done) == 1 and len(waiting) == 1
    assert user_version(done[0]) != versions[done[0]]
    assert user_version(waiting[0]) == versions[waiting[0]]
    assert pending_reprices() == (0, 1)

    # The worker's pass: exactly what AutoSyncScheduler.run_forever does between ticks.
    import asyncio
    from services.scheduler.auto_sync import AutoSyncScheduler

    asyncio.run(AutoSyncScheduler()._reprice_pending())

    assert realized_of(db, sales[waiting[0]]) == Decimal("800")   # 6 x 300 - 5 x 200
    assert user_version(waiting[0]) != versions[waiting[0]]
    assert pending_reprices() == (0, 0)
    assert daily_closes.reprice_pending() == {"repriced": 0, "busy": 0, "failed": 0, "remaining": 0}


def test_an_account_in_the_middle_of_a_write_is_put_back_not_waited_for(client, db, user, other_user, candles):
    from sqlalchemy import text
    from services.ledger.holdings import _LEDGER_LOCK_NAMESPACE

    bnb_round_trip_rows(db, user)
    their_sale = bnb_round_trip_rows(db, other_user)
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    # The other account's ledger lock is held, as by a write of its own in progress.
    db.execute(text("SELECT pg_advisory_xact_lock(:n, :u)"), {"n": _LEDGER_LOCK_NAMESPACE, "u": other_user.id})

    assert daily_closes.ensure_user_closes(user.id)["stored_days"] == 2
    assert daily_closes.reprice_pending() == {"repriced": 0, "busy": 1, "failed": 0, "remaining": 1}
    db.rollback()   # the write ends
    assert realized_of(db, their_sale) is None

    assert daily_closes.reprice_pending() == {"repriced": 1, "busy": 0, "failed": 0, "remaining": 0}
    assert realized_of(db, their_sale) == Decimal("800")


def test_a_failing_replay_is_dropped_and_does_not_stop_the_others(client, db, user, other_user, make_user,
                                                                  candles, monkeypatch):
    third = make_user()
    bnb_round_trip_rows(db, user)
    sales = {other_user.id: bnb_round_trip_rows(db, other_user), third.id: bnb_round_trip_rows(db, third)}
    candles.add("BNBUSDT", day_of(400), ["200"])
    candles.add("BNBUSDT", day_of(390), ["300"])
    real = daily_closes.reprice_user

    def flaky(user_id, wait=True):
        if user_id == third.id:
            raise RuntimeError("boom")
        return real(user_id, wait)

    monkeypatch.setattr(daily_closes, "reprice_user", flaky)
    daily_closes.ensure_user_closes(user.id)

    assert daily_closes.reprice_pending() == {"repriced": 1, "busy": 0, "failed": 1, "remaining": 0}
    assert realized_of(db, sales[other_user.id]) == Decimal("800")
    assert realized_of(db, sales[third.id]) is None

    # The dropped account is still priced the way it always was: by its own refresh.
    monkeypatch.setattr(daily_closes, "reprice_user", real)
    refresh(client, third)
    assert realized_of(db, sales[third.id]) == Decimal("800")


def test_an_import_when_the_closes_are_already_stored_is_priced_without_asking_binance(
        client, db, user, other_user, exchange, candles):
    # Another account's refresh already stored BTC for every day from the day
    # before the buy up to yesterday: 20000 on the day of the buy, 30000 on
    # the day of the sale, 25000 on the others.
    #   buy  1 ETH for 0.05 BTC -> cost     0.05 x 20000 = 1000
    #   sell 1 ETH for 0.06 BTC -> proceeds 0.06 x 30000 = 1800 -> realized +800
    btc = asset(db, "BTC").id
    prices = {30: "20000", 20: "30000"}
    db.add_all([
        HistoricDailyClose(asset_id=btc, day=day_of(back), close_usd=Decimal(prices.get(back, "25000")),
                           source="binance:BTCUSDT")
        for back in range(31, 0, -1)
    ])
    db.commit()
    account = FakeBinance(balances={"ETH": "0"})
    account.add_trade("ETHBTC", "BUY", "1", "0.05", at(day_of(30), 15))
    account.add_trade("ETHBTC", "SELL", "1", "0.06", at(day_of(20), 15))
    exchange.connect(user, account, auto_sync=False)

    response = client.post("/api/trades/import", params={"symbol": "ETHBTC", "days_back": 40}, headers=user.headers)

    assert response.status_code == 200, response.text
    assert candles.calls == []
    assert response.json()["historic_prices"] == {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }
    db.expire_all()
    sale = db.query(Trade).filter(Trade.user_id == user.id, Trade.side == "SELL").one()
    assert sale.realized_pnl_usd == Decimal("800")

    # The same for trades entered by hand: priced in the write itself.
    post_trade(client, other_user, "ETHBTC", "BUY", "1", "0.05", at(day_of(30), 15))
    manual = post_trade(client, other_user, "ETHBTC", "SELL", "1", "0.06", at(day_of(20), 15))["trade"]["id"]
    assert realized_of(db, manual) == Decimal("800")
    assert candles.calls == []


# ── Fiat quotes: priced from the inverse market ─────────────────────────────

def sources(db, symbol: str) -> set:
    rows = db.query(HistoricDailyClose.source).filter(HistoricDailyClose.asset_id == asset(db, symbol).id)
    return {source for (source,) in rows.distinct().all()}


def test_a_try_quoted_round_trip_is_priced_from_the_inverse_usdttry_candles(client, db, user, candles):
    # Binance has no TRYUSDT; it quotes the dollar in lira. USDTTRY closed at
    # 25 on the day of the buy and at 32 on the day of the sale, so one lira
    # was worth 1/25 = 0.04 and 1/32 = 0.03125 dollars.
    #   buy  1 BTC for 500,000 TRY -> cost     500000 x 0.04    = 20000
    #   sell 1 BTC for 800,000 TRY -> proceeds 800000 x 0.03125 = 25000 -> realized +5000
    # (In lira the trade made 300,000; in dollars 5,000, because the lira fell.)
    candles.add("USDTTRY", day_of(400), ["25"])
    candles.add("USDTTRY", day_of(390), ["32"])

    post_trade(client, user, "BTCTRY", "BUY", "1", "500000", at(day_of(400), 15))
    sale = post_trade(client, user, "BTCTRY", "SELL", "1", "800000", at(day_of(390), 15))["trade"]["id"]

    assert closes(db, "TRY") == {day_of(400): Decimal("0.04"), day_of(390): Decimal("0.03125")}
    assert sources(db, "TRY") == {"binance:1/USDTTRY"}
    assert realized_of(db, sale) == Decimal("5000")
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "5000")          # recorded == replayed
    assert replayed["non_usd_trades_excluded"] == 0
    # The direct markets are tried first, then the inverse one; once.
    assert [call["symbol"] for call in candles.calls] == ["TRYUSDT", "TRYBUSD", "TRYUSDC", "USDTTRY"]


def test_inverted_closes_are_stored_once_rounded_and_reused(client, db, user, other_user, candles):
    # A TRY-quoted trade four days ago needs TRY for the five days before today.
    # USDTTRY closed at 30, 32, 40, 3 and 7. The inverse is stored to 18 places:
    #   1/30 = 0.0333...   -> 0.033333333333333333     1/32 = 0.03125     1/40 = 0.025
    #   1/3  = 0.3333...   -> 0.333333333333333333
    #   1/7  = 0.142857 142857 142857 142... -> 0.142857142857142857
    exchange_trade(db, user, "BTCTRY", "BTC", "TRY", "BUY", "1", "500000", days_ago(4))
    candles.add("USDTTRY", day_of(5), ["30", "32", "40", "3", "7"])
    charged = []

    first = daily_closes.ensure_user_closes(user.id, charge=charged.append)

    assert first == {
        "status": "complete", "stored_days": 5, "requests": 4, "assets": ["TRY"],
        "unavailable": [], "unavailable_truncated": False,
    }
    assert charged == [2, 2, 2, 2]   # three direct markets that do not exist, then USDTTRY
    assert closes(db, "TRY") == {
        day_of(5): Decimal("0.033333333333333333"), day_of(4): Decimal("0.03125"), day_of(3): Decimal("0.025"),
        day_of(2): Decimal("0.333333333333333333"), day_of(1): Decimal("0.142857142857142857"),
    }
    assert sources(db, "TRY") == {"binance:1/USDTTRY"}

    # Stored: neither this account nor another one with the same need asks again.
    exchange_trade(db, other_user, "ETHTRY", "ETH", "TRY", "BUY", "1", "90000", days_ago(3))
    assert daily_closes.ensure_user_closes(user.id)["requests"] == 0
    assert daily_closes.ensure_user_closes(other_user.id) == {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }
    assert len(candles.calls) == 4

    # A day goes missing: the market that answered before is asked first, so
    # filling it takes one request, and the stored value is the same.
    db.query(HistoricDailyClose).filter(HistoricDailyClose.day == day_of(2)).delete()
    db.commit()
    repaired = daily_closes.ensure_user_closes(user.id)
    assert repaired["stored_days"] == 1 and repaired["requests"] == 1
    assert candles.calls[-1]["symbol"] == "USDTTRY"
    assert closes(db, "TRY")[day_of(2)] == Decimal("0.333333333333333333")

    # 800,000 TRY at 13:00 three days ago is nearest the close of that day (0.025): 20,000 dollars.
    assert history_usd_rate(db)("TRY", at(day_of(3), 13)) * Decimal("800000") == Decimal("20000")


def test_a_fiat_currency_with_a_direct_market_is_read_from_it(client, db, user, candles):
    # EURUSDT exists: the euro is priced like any coin, nothing is inverted.
    #   buy 1 ETH for 2000 EUR at 1.10 -> 2200;  sell for 2500 EUR at 1.20 -> 3000;  realized +800
    candles.add("EURUSDT", day_of(400), ["1.10"])
    candles.add("EURUSDT", day_of(390), ["1.20"])
    candles.add("USDTEUR", day_of(400), ["9"])   # must never be asked for

    post_trade(client, user, "ETHEUR", "BUY", "1", "2000", at(day_of(400), 15))
    sale = post_trade(client, user, "ETHEUR", "SELL", "1", "2500", at(day_of(390), 15))["trade"]["id"]

    assert realized_of(db, sale) == Decimal("800")
    assert sources(db, "EUR") == {"binance:EURUSDT"}
    assert {call["symbol"] for call in candles.calls} == {"EURUSDT"}


def test_a_fiat_currency_with_no_market_at_all_stays_unpriced_and_is_reported(client, db, user, candles):
    # No UAHUSDT and no USDTUAH (nor the BUSD and USDC ones): nothing to price from.
    post_trade(client, user, "ETHUAH", "BUY", "1", "60000", at(day_of(4), 15))
    sale = post_trade(client, user, "ETHUAH", "SELL", "1", "80000", at(day_of(3), 15))["trade"]["id"]
    asked = [call["symbol"] for call in candles.calls]
    assert asked == ["UAHUSDT", "UAHBUSD", "UAHUSDC", "USDTUAH", "BUSDUAH", "USDCUAH"]   # the first write only

    report = refresh(client, user)["historic_prices"]

    assert report["status"] == "partial" and report["stored_days"] == 0 and report["requests"] == 6
    assert report["unavailable"] == [{
        "asset": "UAH", "from": day_of(5).isoformat(), "to": day_of(1).isoformat(), "days": 5,
        "reason": "not_listed_on_binance",
    }]
    assert realized_of(db, sale) is None
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "0")
    assert replayed["non_usd_trades_excluded"] == 2
    assert closes(db, "UAH") == {}


def test_the_inverse_search_respects_the_request_cap(client, db, user, candles, monkeypatch):
    monkeypatch.setattr(daily_closes, "MAX_CALLS", 3)
    exchange_trade(db, user, "BTCTRY", "BTC", "TRY", "BUY", "1", "500000", days_ago(4))
    candles.add("USDTTRY", day_of(5), ["25"] * 5)

    first = daily_closes.ensure_user_closes(user.id)

    # The three direct markets used the whole allowance: reported as the cap,
    # not as "not listed", and not put on a cooldown.
    assert len(candles.calls) == 3 and first["requests"] == 3 and first["stored_days"] == 0
    assert first["unavailable"] == [{
        "asset": "TRY", "from": day_of(5).isoformat(), "to": day_of(1).isoformat(), "days": 5,
        "reason": "call_limit_reached",
    }]

    monkeypatch.setattr(daily_closes, "MAX_CALLS", 4)
    second = daily_closes.ensure_user_closes(user.id)
    assert second["status"] == "complete" and second["stored_days"] == 5


def test_a_stablecoin_bought_and_sold_for_lira_follows_the_same_replay(client, db, user, candles):
    # USDTTRY itself: the base is a dollar stablecoin, the quote is lira. The
    # replay treats it like any pair: the lira leg is valued at the day's
    # close, and that is the cost of, and later the proceeds for, the USDT.
    #   buy  1000 USDT for 25,000 TRY, USDTTRY closed at 25 -> cost     25000 / 25 = 1000
    #   sell 1000 USDT for 32,640 TRY, USDTTRY closed at 32 -> proceeds 32640 / 32 = 1020 -> +20
    # (Sold 2% above that day's close; at the close itself the result is 0.)
    candles.add("USDTTRY", day_of(400), ["25"])
    candles.add("USDTTRY", day_of(390), ["32"])

    post_trade(client, user, "USDTTRY", "BUY", "1000", "25", at(day_of(400), 15))
    sale = post_trade(client, user, "USDTTRY", "SELL", "1000", "32.64", at(day_of(390), 15))["trade"]["id"]

    assert realized_of(db, sale) == Decimal("20")
    assert_money(trade_based(client, user)["realized_pnl"], "20")   # recorded == replayed


# ── Precision of small-value currencies ─────────────────────────────────────
#
# historic_daily_closes.close_usd is NUMERIC(38, 18) (revision d7e8f9a0b1c2).
# At 8 places the inverse of USDTIDRT was four significant digits.

def test_an_idrt_quoted_round_trip_keeps_the_digits_of_the_inverted_close(client, db, user, candles):
    # USDTIDRT closed at 15,000 on the day of the buy and at 16,000 on the day
    # of the sale. One rupiah was worth
    #   1/15000 = 0.0000666666... -> 0.000066666666666667   (18 places, half up: 14 significant digits)
    #   1/16000 = 0.0000625        (exact)
    #   buy  1 BTC for 450,000,000 IDRT -> cost     450000000 x 0.000066666666666667 = 30000.00000000015
    #   sell 1 BTC for 512,000,000 IDRT -> proceeds 512000000 x 0.0000625            = 32000
    #   realized 32000 - 30000.00000000015 = 1999.99999999985 -> 2000.00000000 at the 8 places money is stored in
    # At the old 8 places the first rate was 0.00006667: cost 30001.50, realized 1998.50, a dollar and a half out.
    candles.add("USDTIDRT", day_of(400), ["15000"])
    candles.add("USDTIDRT", day_of(390), ["16000"])

    post_trade(client, user, "BTCIDRT", "BUY", "1", "450000000", at(day_of(400), 15))
    sale = post_trade(client, user, "BTCIDRT", "SELL", "1", "512000000", at(day_of(390), 15))["trade"]["id"]

    assert closes(db, "IDRT") == {
        day_of(400): Decimal("0.000066666666666667"), day_of(390): Decimal("0.0000625"),
    }
    assert sources(db, "IDRT") == {"binance:1/USDTIDRT"}
    # Both readers of the rule hand the close on with every stored digit.
    idrt = asset(db, "IDRT").id
    rate = history_usd_rate(db)("IDRT", at(day_of(400), 15))
    assert rate == Decimal("0.000066666666666667")
    assert rate.as_tuple().exponent == -18
    assert QuoteConverter(db).asset_usd_price(idrt, at(day_of(400), 15)) == rate
    assert rate * Decimal("450000000") == Decimal("30000.00000000015")
    assert realized_of(db, sale) == Decimal("2000")
    replayed = trade_based(client, user)
    assert_money(replayed["realized_pnl"], "2000")           # recorded == replayed
    assert replayed["non_usd_trades_excluded"] == 0


def test_a_close_from_a_direct_market_is_read_back_at_eight_places(db):
    # The wider column pads every value to 18 places; one that is exact at 8
    # is handed out at 8, as it always was, so amounts priced from an ordinary
    # market do not grow ten zeros.  0.5 BNB x 300.12345678 = 150.06172839
    day = day_of(400)
    close(db, "BNB", day, "300.12345678")
    close(db, "TRY", day, "0.033333333333333333")
    prices = HistoricPrices(db)

    bnb = prices.stored_price(asset(db, "BNB").id, at(day, 15))
    lira = prices.stored_price(asset(db, "TRY").id, at(day, 15))

    assert bnb == Decimal("300.12345678") and bnb.as_tuple().exponent == -8
    assert str(Decimal("0.5") * bnb) == "150.061728390"
    assert lira == Decimal("0.033333333333333333") and lira.as_tuple().exponent == -18


def test_the_usd_close_of_an_inverse_market_is_rounded_half_up_at_18_places():
    #   1/15000 = 0.0000666...6|6...  -> ...667 (up)      1/30 = 0.0333...3|3... -> ...333 (down)
    #   1/8     = 0.125 (exact)       a direct close is not touched; zero and negative are not prices
    assert daily_closes._usd_close(Decimal("15000"), True) == Decimal("0.000066666666666667")
    assert daily_closes._usd_close(Decimal("30"), True) == Decimal("0.033333333333333333")
    assert daily_closes._usd_close(Decimal("8"), True) == Decimal("0.125")
    assert daily_closes._usd_close(Decimal("300.12345678"), False) == Decimal("300.12345678")
    assert daily_closes._usd_close(Decimal("0"), True) is None
    assert daily_closes._usd_close(Decimal("-1"), False) is None


def low_precision_close(db, symbol: str, day, price: str, pair: str) -> None:
    """An inverted close as it was stored before the column was widened, and
    as revision d7e8f9a0b1c2 marked it."""
    db.add(HistoricDailyClose(asset_id=asset(db, symbol).id, day=day, close_usd=Decimal(price),
                              source=f"binance:1/{pair}@8dp"))
    db.commit()


def test_a_forced_refresh_replaces_inverted_closes_stored_at_the_old_precision(client, db, user, candles):
    # USDTTRY closed at 30 on each of the five days a TRY-quoted trade four
    # days ago needs. They were stored when the column had 8 places:
    #   1/30 -> 0.03333333 then, 0.033333333333333333 now.
    exchange_trade(db, user, "BTCTRY", "BTC", "TRY", "BUY", "1", "600000", days_ago(4, hour=15))
    for back in range(5, 0, -1):
        low_precision_close(db, "TRY", day_of(back), "0.03333333", "USDTTRY")
    candles.add("USDTTRY", day_of(5), ["30"] * 5)
    complete = {
        "status": "complete", "stored_days": 0, "requests": 0, "assets": [],
        "unavailable": [], "unavailable_truncated": False,
    }

    # They are prices: nothing is missing, an ordinary refresh asks nothing
    # and values the trade with them.  600000 x 0.03333333 = 19999.998
    assert daily_closes.ensure_user_closes(user.id) == complete
    assert candles.calls == []
    assert history_usd_rate(db)("TRY", days_ago(4, hour=15)) * Decimal("600000") == Decimal("19999.998")

    # The refresh route forces: one request (the market is known from the
    # stored source), all five days replaced, the mark gone.
    report = refresh(client, user)["historic_prices"]

    assert report == {**complete, "stored_days": 5, "requests": 1, "assets": ["TRY"]}
    assert [call["symbol"] for call in candles.calls] == ["USDTTRY"]
    assert closes(db, "TRY") == {day_of(back): Decimal("0.033333333333333333") for back in range(1, 6)}
    assert sources(db, "TRY") == {"binance:1/USDTTRY"}
    #   600000 x 0.033333333333333333 = 19999.9999999999998
    assert history_usd_rate(db)("TRY", days_ago(4, hour=15)) * Decimal("600000") == Decimal("19999.9999999999998")

    # Replaced once: forcing again asks nothing.
    assert refresh(client, user)["historic_prices"] == complete
    assert len(candles.calls) == 1


def test_a_low_precision_close_that_cannot_be_fetched_again_stays_and_is_not_reported(client, db, user, candles):
    # Binance has the candle of two days ago but no longer that of three days
    # ago: the first is replaced, the second keeps its rounded value, still
    # prices, and is not listed as unavailable (a price for it IS stored).
    exchange_trade(db, user, "BTCTRY", "BTC", "TRY", "BUY", "1", "600000", days_ago(2, hour=15))
    for back in (3, 2, 1):
        low_precision_close(db, "TRY", day_of(back), "0.03333333", "USDTTRY")
    candles.add("USDTTRY", day_of(2), ["30"])

    report = refresh(client, user)["historic_prices"]

    assert report["status"] == "complete" and report["unavailable"] == []
    assert report["stored_days"] == 1 and report["requests"] == 1
    assert closes(db, "TRY") == {
        day_of(3): Decimal("0.03333333"), day_of(2): Decimal("0.033333333333333333"),
        day_of(1): Decimal("0.03333333"),
    }
    rows = db.query(HistoricDailyClose.day, HistoricDailyClose.source).filter(
        HistoricDailyClose.asset_id == asset(db, "TRY").id).all()
    assert dict(rows) == {
        day_of(3): "binance:1/USDTTRY@8dp", day_of(2): "binance:1/USDTTRY", day_of(1): "binance:1/USDTTRY@8dp",
    }
    # Asked and answered: the days Binance has nothing for are not asked for
    # again for a day, even by a forced refresh.
    assert refresh(client, user)["historic_prices"]["requests"] == 0
    assert len(candles.calls) == 1


@pytest.mark.slow
def test_the_precision_migration_widens_marks_and_reverts(scratch_database):
    """Revision d7e8f9a0b1c2 on a database that already holds closes."""
    from sqlalchemy import text

    from tests.test_migrations import succeeded

    def stored(connection):
        return {
            (symbol, source): close for symbol, source, close in connection.execute(text(
                "SELECT a.symbol, c.source, c.close_usd FROM historic_daily_closes c "
                "JOIN assets a ON a.id = c.asset_id ORDER BY 1, 2"
            ))
        }

    def column_type(connection):
        return tuple(connection.execute(text(
            "SELECT numeric_precision, numeric_scale FROM information_schema.columns "
            "WHERE table_name = 'historic_daily_closes' AND column_name = 'close_usd'"
        )).one())

    succeeded(scratch_database.alembic("upgrade", "c6d7e8f9a0b1"))
    with scratch_database.engine.begin() as connection:
        assert column_type(connection) == (20, 8)
        connection.execute(text("INSERT INTO assets (symbol, name) VALUES ('BNB', 'BNB'), ('TRY', 'TRY'), ('IDRT', 'IDRT')"))
        connection.execute(text(
            "INSERT INTO historic_daily_closes (asset_id, day, close_usd, source) "
            "SELECT id, DATE '2024-03-01', "
            "       CASE symbol WHEN 'BNB' THEN 300.12345678 WHEN 'TRY' THEN 0.03333333 ELSE 0.00006667 END, "
            "       CASE symbol WHEN 'BNB' THEN 'binance:BNBUSDT' ELSE 'binance:1/USDT' || symbol END "
            "FROM assets"
        ))

    succeeded(scratch_database.alembic("upgrade", "d7e8f9a0b1c2"))

    with scratch_database.engine.begin() as connection:
        assert column_type(connection) == (38, 18)
        # No value changed; the inverted closes, and only those, are marked.
        assert stored(connection) == {
            ("BNB", "binance:BNBUSDT"): Decimal("300.12345678"),
            ("TRY", "binance:1/USDTTRY@8dp"): Decimal("0.03333333"),
            ("IDRT", "binance:1/USDTIDRT@8dp"): Decimal("0.00006667"),
        }
        # What the new code stores: 18 places, and one close too small for 8.
        connection.execute(text(
            "INSERT INTO historic_daily_closes (asset_id, day, close_usd, source) "
            "SELECT id, DATE '2024-03-02', "
            "       CASE symbol WHEN 'TRY' THEN 0.033333333333333333 ELSE 0.000000001234567891 END, "
            "       'binance:1/USDT' || symbol FROM assets WHERE symbol <> 'BNB'"
        ))
        assert connection.execute(text(
            "SELECT close_usd FROM historic_daily_closes WHERE day = DATE '2024-03-02' ORDER BY close_usd"
        )).scalars().all() == [Decimal("0.000000001234567891"), Decimal("0.033333333333333333")]
    # `alembic check` only runs at the newest revision, which may be a later one.
    succeeded(scratch_database.alembic("upgrade", "head"))
    succeeded(scratch_database.alembic("check"))

    succeeded(scratch_database.alembic("downgrade", "c6d7e8f9a0b1"))

    with scratch_database.engine.begin() as connection:
        assert column_type(connection) == (20, 8)
        rows = sorted(tuple(row) for row in connection.execute(text(
            "SELECT a.symbol, c.day::text, c.source, c.close_usd FROM historic_daily_closes c "
            "JOIN assets a ON a.id = c.asset_id"
        )))
    # Marks gone, values at 8 places (0.0333...33 -> 0.03333333), and the close
    # that is zero at 8 places (0.0000000012... -> 0.00000000) deleted.
    assert rows == [
        ("BNB", "2024-03-01", "binance:BNBUSDT", Decimal("300.12345678")),
        ("IDRT", "2024-03-01", "binance:1/USDTIDRT", Decimal("0.00006667")),
        ("TRY", "2024-03-01", "binance:1/USDTTRY", Decimal("0.03333333")),
        ("TRY", "2024-03-02", "binance:1/USDTTRY", Decimal("0.03333333")),
    ]

    succeeded(scratch_database.alembic("upgrade", "head"))
    with scratch_database.engine.connect() as connection:
        # Rounded by the downgrade, so every inverted close is marked again.
        assert {source for (_symbol, source) in stored(connection)} == {
            "binance:BNBUSDT", "binance:1/USDTTRY@8dp", "binance:1/USDTIDRT@8dp",
        }
    succeeded(scratch_database.alembic("check"))
