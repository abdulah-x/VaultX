#!/usr/bin/env python3
"""
One-off historical price backfill for the MPT optimizer (Phase 7).

The live pipeline (Phase 6) only started collecting ticks recently, and the
optimizer needs several months of daily closes to compute a meaningful
covariance matrix. Binance *testnet* only retains ~43 days of kline history —
not enough — so this script sources ~90 days of real daily closes from Binance
*mainnet's public, unauthenticated* market-data endpoint (no API key needed for
public klines) and writes them into the same `price_history` hypertable the
live pipeline feeds.

Idempotent: for each asset it skips calendar days that already have a
price_history row, so re-running never duplicates and never clobbers live ticks.
Afterwards it refreshes the `price_history_daily_close` continuous aggregate
over the days it wrote, so the analytics see the new history straight away.

Run it once (inside the backend container):
    docker compose exec backend python backfill_price_history.py
"""
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

# Add app directory to path (same pattern as seed_portfolio_data.py).
sys.path.append(os.path.join(os.path.dirname(__file__), 'app'))

from binance.client import Client
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from database.connection import SessionLocal, engine
from database.models import Asset, Holding, PriceHistory

# Symbols to backfill: every base currency held by any user, plus a default
# watchlist so a fresh DB still has something to optimize against.
DEFAULT_WATCHLIST = ["BTC", "ETH", "SOL", "BNB"]
LOOKBACK = "90 days ago UTC"


def _get_backfill_symbols(db) -> list[str]:
    """Distinct held base symbols (excluding USDT) plus the default watchlist."""
    held = (
        db.query(Asset.symbol)
        .join(Holding, Holding.asset_id == Asset.id)
        .filter(Holding.total_quantity > 0)
        .distinct()
        .all()
    )
    held_symbols = {symbol.upper() for (symbol,) in held if symbol.upper() != "USDT"}
    return sorted(held_symbols | set(DEFAULT_WATCHLIST))


# One index probe per day of the window. Loading every timestamp of the asset
# instead would pull the whole tick history (about a row per second per symbol
# once the live feed runs) just to learn which days are covered.
_EXISTING_DAYS_SQL = text(
    """
    SELECT d.day
    FROM generate_series(
        CAST(:first_day AS timestamptz), CAST(:last_day AS timestamptz), interval '1 day'
    ) AS d(day)
    WHERE EXISTS (
        SELECT 1
        FROM price_history ph
        WHERE ph.asset_id = :asset_id
          AND ph.timestamp >= d.day
          AND ph.timestamp < d.day + interval '1 day'
    )
    """
)


def _utc_day(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _existing_dates(db, asset_id: int, first: datetime, last: datetime) -> set:
    """UTC calendar dates from `first` to `last` that already have a price_history row for this asset."""
    rows = db.execute(
        _EXISTING_DAYS_SQL,
        {"asset_id": asset_id, "first_day": _utc_day(first), "last_day": _utc_day(last)},
    ).all()
    return {day.astimezone(timezone.utc).date() for (day,) in rows}


def _refresh_daily_closes(first: datetime) -> None:
    """Re-aggregate the daily closes from `first`'s day up to the start of today (UTC).

    The aggregate's own policy would pick the new rows up within minutes; this
    just makes them visible immediately. It stops at the start of today on
    purpose: materializing the current, partial day would freeze its close until
    the next policy run. A refresh cannot run inside a transaction, hence the
    autocommit connection.
    """
    start = _utc_day(first)
    end = _utc_day(datetime.now(timezone.utc))
    if start >= end:
        return
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(
                text("CALL refresh_continuous_aggregate('price_history_daily_close', :start, :end)"),
                {"start": start, "end": end},
            )
        print(f"🔄 Refreshed daily closes from {start.date()} to {end.date()}.")
    except Exception as e:
        print(f"  ⚠️  Daily-close refresh failed ({e}); the refresh policy will catch up on its own.")


def main() -> None:
    # Public mainnet client — no keys needed for historical klines. Deliberately
    # NOT the testnet BinanceClientManager (testnet only keeps ~43 days).
    client = Client()

    db = SessionLocal()
    total_inserted = 0
    earliest_inserted = None
    try:
        symbols = _get_backfill_symbols(db)
        print(f"📊 Backfilling {len(symbols)} symbols: {', '.join(symbols)}")

        # Map base symbol -> asset_id (create nothing; skip symbols with no asset row).
        asset_map = {symbol: asset_id for asset_id, symbol in db.query(Asset.id, Asset.symbol).all()}

        for base in symbols:
            asset_id = asset_map.get(base)
            if asset_id is None:
                print(f"  ⚠️  {base}: no matching asset row, skipping")
                continue

            pair = f"{base}USDT"
            try:
                klines = client.get_historical_klines(pair, Client.KLINE_INTERVAL_1DAY, LOOKBACK)
            except Exception as e:
                print(f"  ⚠️  {pair}: kline fetch failed ({e}), skipping")
                continue

            if not klines:
                print(f"  ✅ {pair}: 0 new daily closes (0 fetched)")
                continue

            # kline: [open_time, open, high, low, close, volume, close_time, ...]
            close_times = [datetime.fromtimestamp(k[6] / 1000, tz=timezone.utc) for k in klines]
            already = _existing_dates(db, asset_id, min(close_times), max(close_times))
            now = datetime.now(timezone.utc)
            new_rows = []
            for k, close_time in zip(klines, close_times):
                # The last kline is today's still-open candle: its close_time
                # is in the future and its "close" is just the latest trade.
                if close_time > now:
                    continue
                if close_time.date() in already:
                    continue
                new_rows.append(
                    {"asset_id": asset_id, "price_usd": Decimal(str(k[4])), "timestamp": close_time}
                )

            if new_rows:
                # ON CONFLICT DO NOTHING against uq_price_history_asset_timestamp, so
                # a concurrent run (or the live writer) can never make this fail.
                db.execute(pg_insert(PriceHistory).on_conflict_do_nothing(), new_rows)
                db.commit()
                total_inserted += len(new_rows)
                first_new = min(row["timestamp"] for row in new_rows)
                if earliest_inserted is None or first_new < earliest_inserted:
                    earliest_inserted = first_new
            print(f"  ✅ {pair}: {len(new_rows)} new daily closes ({len(klines)} fetched)")

        print(f"\n🎉 Done — inserted {total_inserted} price_history rows.")
        if earliest_inserted is not None:
            db.close()
            _refresh_daily_closes(earliest_inserted)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
