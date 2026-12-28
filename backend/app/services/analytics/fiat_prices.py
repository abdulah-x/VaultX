"""
The current USD price of a fiat holding.

A balance in lira, real or rupiah (the assets of
`services/binance/daily_closes.py::INVERSE_ASSETS`) has no XXXUSDT market for
the price stream to subscribe to, so `current_prices` never gets a row for it
and the holding used to be unpriced: no value, left out of every total.

Such a holding is now priced from the newest stored DAILY CLOSE of the
currency, the same `historic_daily_closes` rows that value its old trades,
under the same window as every other stored price (`PRICE_MAX_GAP`, 48 hours):

* it is the LAST step of the price precedence in `valuation.py` (live tick,
  then the snapshot stored on the holding, then $1 for a USD stablecoin, then
  this), and only for a fiat asset. A currency that does have a live price
  (EUR, through EURUSDT) keeps it; no other asset is touched;
* the close must have been the price at most 48 hours ago (its closing time,
  00:00 UTC at the end of its day). Yesterday's close is under a day old and
  the one before under two, so a currency whose closes are kept up to date is
  always priced; once the newest close is older than the window the holding is
  unpriced again. An unknown price is never replaced by a stale one;
* the position says so: `price_source` is "daily_close" (the responses carry
  it next to `price_available`), where a streamed price says "live";
* nothing is fetched here. The closes are kept up to date outside requests:
  by the worker (`daily_closes.refresh_held_fiat_closes`, once per pass of the
  auto-sync loop, one candle request per currency per day), and by the
  holder's own writes, imports and `POST /api/trades/historic-prices/refresh`
  (`daily_closes.user_needs` counts a held fiat balance as a need).

Precision: the close is read as stored, NUMERIC(38, 18), which for a currency
quoted inversely (USDTIDRT) is 1/close to 18 places. `current_prices` is
DECIMAL(20, 8) and is not involved, so the value of an IDRT balance is
`quantity x 0.0000625...` with 14 significant digits, not 4.
"""
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy.orm import Session

from services.analytics.historic_prices import latest_closes

# `Position.price_source` of a price read from a stored daily close.
DAILY_CLOSE_SOURCE = "daily_close"


def fiat_assets() -> frozenset:
    """The asset symbols priced this way (HISTORIC_PRICE_INVERSE_ASSETS)."""
    # Imported here: the fetcher pulls in the Binance client, which this
    # module's importers (the valuation rules) must not depend on.
    from services.binance.daily_closes import INVERSE_ASSETS

    return INVERSE_ASSETS


def fill_fiat_prices(db: Session, positions: Iterable[Any], now: Optional[datetime] = None) -> None:
    """Give every still unpriced fiat position its newest daily close within
    the window, in one statement (none when there is no such position).

    `positions` are `valuation.Position`s; `price` and `price_source` are set
    on the ones that get a price, the rest are left exactly as they were."""
    fiat = fiat_assets()
    unpriced = [p for p in positions if p.price is None and p.symbol in fiat]
    if not unpriced:
        return
    closes = latest_closes(db, (p.asset_id for p in unpriced), now)
    for position in unpriced:
        found = closes.get(position.asset_id)
        if found is not None:
            position.price = found[0]
            position.price_source = DAILY_CLOSE_SOURCE
