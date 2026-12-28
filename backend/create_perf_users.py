#!/usr/bin/env python3
"""
Seed the synthetic accounts used for performance checks and for looking at
analytics with a large history: `perf_user` and `perf_bnb`.

    docker compose exec backend python create_perf_users.py --confirm-database crypto_portfolio
    docker compose exec backend python create_perf_users.py --check      # report only, change nothing

Each run REPLACES the whole history of the accounts it owns (trades, transfers,
holdings, import runs) with a freshly generated one, so it is idempotent: two
runs for the same day leave the same rows. The history is a function of
`--seed` and `--as-of` only (the day it ends; default today, UTC).

What makes the accounts realistic is that their histories are internally
consistent, which the accounts made by hand before this script were not
(`perf_bnb` sold more BNB than it had ever acquired, so its growth rate was
correctly empty):

* the generator keeps a running balance of every asset, dollar stablecoins
  included, by the same rules the ledger replay applies, and never writes a
  trade or withdrawal the balance does not cover: every sale is covered by
  earlier buys or deposits, every buy by cash that was deposited or earned;
* a fee in BNB is only charged while BNB bought earlier covers it (the account
  tops BNB up first when it runs low); otherwise the fee is in the coin
  received, as on Binance;
* there are dollar pairs on USDT and USDC, BNB-quoted pairs for `perf_bnb`,
  deposits and withdrawals of coins and of cash;
* nothing is written to the tables directly. Transfers go through
  `services.ledger.transfers.create_manual_transfer` and trades through
  `services.ledger.trades.import_trades` (what the manual and CSV routes call),
  so realized P&L and holdings are whatever the application derives, and then
  `services.binance.daily_closes.refresh_after_write` runs as it does after
  those routes. The accounts are ledger-mode accounts: never connected to an
  exchange.

BNB-quoted trades are valued in USD by the application from BNB's daily
closes, which that last step fetches from Binance's public candles (no key).
Without network access they stay unvalued until the next run or
`POST /api/trades/historic-prices/refresh`, and `perf_bnb` has no growth rate
until then; the script says so at the end.

Safety:

* it only ever reads or writes users named in `SPECS` below, all `perf_*`
  (`--prune` also deletes other users whose name starts with `perf_`, which
  earlier ad hoc seeding left behind);
* it refuses a `perf_*` account that has exchange credentials or has synced:
  that is somebody's real account, not one of these;
* it refuses to run unless the database name says it is a test or development
  database (contains "test" or "dev"), or `--confirm-database <name>` repeats
  the exact name of the database it is connected to.

New accounts get the password in PERF_USER_PASSWORD, or a random one printed
once; an existing account keeps its password unless that variable is set.
"""
import argparse
import math
import os
import random
import secrets
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Dict, List, Optional, Tuple

# Add app directory to path (same bootstrap as the other top-level scripts).
sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app"))

USERNAME_PREFIX = "perf_"
EMAIL_DOMAIN = "perf.vaultx.local"
SAFE_DATABASE_WORDS = ("test", "dev")
DEFAULT_SEED = 20261228

ZERO = Decimal("0")
QUANTUM = Decimal("0.00000001")
STABLECOINS = ("USDT", "USDC")

# symbol -> (reference USD price, decimals of a price, decimals of a quantity)
ASSETS: Dict[str, Tuple[str, int, int]] = {
    "BTC": ("64000", 2, 5),
    "ETH": ("3100", 2, 4),
    "BNB": ("580", 2, 3),
    "SOL": ("145", 2, 2),
    "LTC": ("80", 2, 3),
    "AVAX": ("28", 2, 2),
    "LINK": ("14", 3, 2),
    "DOT": ("6.5", 3, 1),
    "XRP": ("0.55", 4, 0),
    "ADA": ("0.45", 4, 0),
    "DOGE": ("0.12", 5, 0),
}
# A price in BNB (SOLBNB, ADABNB) is a small number: more decimals.
BNB_QUOTE_PRICE_DECIMALS = 7

TAKER_FEE = Decimal("0.001")       # charged in the coin received
BNB_FEE = Decimal("0.00075")       # the discounted rate when paying in BNB
BNB_LOW_WATER_USD = Decimal("25")  # top BNB up below this
BNB_TOP_UP_USD = (300, 600)


@dataclass(frozen=True)
class Spec:
    username: str
    trades: int
    days: int                       # length of the history
    pairs: Tuple[Tuple[str, str, int], ...]   # (base, quote, weight)
    pays_fees_in_bnb: bool
    opening_cash: Tuple[Tuple[str, str], ...]  # (stablecoin, amount) deposited first
    opening_coins: Tuple[Tuple[str, str], ...] = ()  # (asset, amount) deposited first
    first_name: str = "Perf"
    last_name: str = "User"


SPECS: Tuple[Spec, ...] = (
    Spec(
        username="perf_user", trades=5000, days=720, pays_fees_in_bnb=False,
        pairs=(
            ("BTC", "USDT", 18), ("ETH", "USDT", 16), ("SOL", "USDT", 12), ("BNB", "USDT", 8),
            ("XRP", "USDT", 7), ("ADA", "USDT", 7), ("DOGE", "USDT", 6), ("LINK", "USDT", 6),
            ("AVAX", "USDT", 5), ("DOT", "USDT", 5), ("LTC", "USDT", 4),
            ("BTC", "USDC", 3), ("ETH", "USDC", 3),
        ),
        opening_cash=(("USDT", "60000"), ("USDC", "15000")),
        opening_coins=(("BTC", "0.25"), ("ETH", "2")),
    ),
    Spec(
        username="perf_bnb", trades=3000, days=450, pays_fees_in_bnb=True,
        pairs=(
            ("BNB", "USDT", 20), ("BTC", "USDT", 20), ("ETH", "USDT", 18), ("SOL", "USDT", 12),
            ("ADA", "USDT", 6), ("SOL", "BNB", 14), ("ADA", "BNB", 10),
        ),
        # No BNB to start with: the first trade buys it, so every BNB fee and
        # every BNB-quoted buy is covered by BNB bought earlier.
        opening_cash=(("USDT", "40000"),),
        last_name="Bnb",
    ),
)


# ── The synthetic market ────────────────────────────────────────────────────

def _phase(symbol: str, salt: int) -> float:
    """A fixed number in [0, 2pi) per symbol (not hash(): that differs per process)."""
    return (sum((index + 1) * ord(char) for index, char in enumerate(symbol)) * (salt + 7) % 628) / 100.0


def reference_price(symbol: str, moment: datetime) -> Decimal:
    """The USD price of `symbol` at `moment` in the synthetic market: a smooth,
    repeatable curve around the asset's reference price (two slow waves, at
    most about 35% either way). A pure function of its arguments, so a run and
    a test agree on every price. Stablecoins are 1."""
    if symbol in STABLECOINS:
        return Decimal("1")
    base, decimals, _lot = ASSETS[symbol]
    day = (moment - datetime(2024, 1, 1)).total_seconds() / 86400.0
    swing = (
        0.22 * math.sin(2 * math.pi * day / 173.0 + _phase(symbol, 1))
        + 0.08 * math.sin(2 * math.pi * day / 29.0 + _phase(symbol, 2))
    )
    return (Decimal(base) * Decimal(repr(round(math.exp(swing), 6)))).quantize(Decimal(1).scaleb(-decimals))


# ── The generated history ───────────────────────────────────────────────────

@dataclass
class History:
    spec: Spec
    transfers: List[Dict[str, str]] = field(default_factory=list)   # bodies for normalize_transfer
    trades: List[Dict[str, str]] = field(default_factory=list)      # bodies for normalize_trade
    balances: Dict[str, Decimal] = field(default_factory=dict)      # what the ledger must end with
    last_prices: Dict[str, Decimal] = field(default_factory=dict)   # the last synthetic USD price per asset


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _plain(value: Decimal) -> str:
    return format(value, "f")


def generate(spec: Spec, as_of: date, seed: int = DEFAULT_SEED) -> History:
    """The whole history of one account, ending just before `as_of` (UTC).

    Deterministic in (spec, as_of, seed). Balances follow the ledger's rules
    exactly (services/ledger/holdings.py): nothing is emitted that would take
    one below zero.
    """
    rng = random.Random(f"{seed}:{spec.username}")
    history = History(spec=spec)
    balance = history.balances
    end = datetime(as_of.year, as_of.month, as_of.day) - timedelta(hours=1)
    start = end - timedelta(days=spec.days)

    def held(symbol: str) -> Decimal:
        return balance.get(symbol, ZERO)

    def move(symbol: str, change: Decimal) -> None:
        after = held(symbol) + change
        assert after >= 0, f"{spec.username}: {symbol} would go to {after}"
        balance[symbol] = after

    def lot(symbol: str, quantity: Decimal) -> Decimal:
        decimals = 2 if symbol in STABLECOINS else ASSETS[symbol][2]
        return quantity.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)

    def transfer(moment: datetime, symbol: str, direction: str, amount: Decimal, fee: Decimal = ZERO) -> None:
        price = reference_price(symbol, moment)
        history.last_prices[symbol] = price
        move(symbol, amount if direction == "deposit" else -(amount + fee))
        body = {
            "asset": symbol, "direction": direction, "amount": _plain(amount), "occurred_at": _iso(moment),
            "usd_value": _plain((amount * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "notes": "perf seed",
        }
        if fee:
            body["fee"] = _plain(fee)
        history.transfers.append(body)

    def trade(moment: datetime, base: str, quote: str, side: str, quantity: Decimal, price: Decimal) -> None:
        quote_quantity = (quantity * price).quantize(QUANTUM, rounding=ROUND_HALF_UP)
        usd = quote_quantity * reference_price(quote, moment)
        received = base if side == "BUY" else quote
        received_amount = quantity if side == "BUY" else quote_quantity
        fee_asset, fee = received, (received_amount * TAKER_FEE).quantize(QUANTUM, rounding=ROUND_DOWN)
        if spec.pays_fees_in_bnb:
            bnb_fee = (usd * BNB_FEE / reference_price("BNB", moment)).quantize(QUANTUM, rounding=ROUND_HALF_UP)
            # What BNB is left for the fee once the trade itself has moved it.
            spendable = held("BNB")
            if base == "BNB":
                spendable += quantity if side == "BUY" else -quantity
            if quote == "BNB":
                spendable += quote_quantity if side == "SELL" else -quote_quantity
            if ZERO < bnb_fee <= spendable:
                fee_asset, fee = "BNB", bnb_fee
        if side == "BUY":
            move(quote, -quote_quantity)
            move(base, quantity)
        else:
            move(base, -quantity)
            move(quote, quote_quantity)
        if fee:
            move(fee_asset, -fee)
        body = {
            "base_asset": base, "quote_asset": quote, "side": side, "quantity": _plain(quantity),
            "price": _plain(price), "quote_quantity": _plain(quote_quantity), "executed_at": _iso(moment),
            "order_type": "MARKET" if rng.random() < 0.7 else "LIMIT",
            "external_id": f"perfseed-{len(history.trades) + 1}",
        }
        if fee:
            body["fee"], body["fee_asset"] = _plain(fee), fee_asset
        history.trades.append(body)
        history.last_prices[base] = reference_price(base, moment)
        if quote not in STABLECOINS:
            history.last_prices[quote] = reference_price(quote, moment)

    # The opening deposits, a minute apart, before anything is traded.
    opening = list(spec.opening_cash) + list(spec.opening_coins)
    for index, (symbol, amount) in enumerate(opening):
        transfer(start + timedelta(minutes=index), symbol, "deposit", Decimal(amount))
    first_trade = start + timedelta(hours=1)
    step = (end - first_trade).total_seconds() / spec.trades
    pairs = [(base, quote) for base, quote, _weight in spec.pairs]
    weights = [weight for _base, _quote, weight in spec.pairs]

    for index in range(spec.trades):
        # One slot per trade; everything that happens in a slot is in order
        # and at least a second apart, and stays inside the slot.
        slot = first_trade + timedelta(seconds=int(index * step))
        clock = [slot + timedelta(seconds=rng.randrange(0, max(1, int(step * 0.5))))]

        def tick() -> datetime:
            clock[0] += timedelta(seconds=rng.randrange(2, max(3, int(step * 0.08))))
            return clock[0]

        base, quote = rng.choices(pairs, weights)[0]

        # A fee-paying account keeps some BNB: buy more before it runs out.
        if spec.pays_fees_in_bnb and held("BNB") * reference_price("BNB", slot) < BNB_LOW_WATER_USD:
            base, quote = "BNB", "USDT"

        # Roughly every 400th slot something moves in or out of the account.
        if index and index % 397 == 0:
            coins = sorted(symbol for symbol, amount in balance.items()
                           if symbol not in STABLECOINS and amount * reference_price(symbol, slot) > 200)
            if coins and rng.random() < 0.6:
                symbol = rng.choice(coins)
                amount = lot(symbol, held(symbol) * Decimal(repr(round(rng.uniform(0.05, 0.2), 4))))
                network_fee = lot(symbol, amount * Decimal("0.002")) or Decimal(1).scaleb(-ASSETS[symbol][2])
                if amount > 0 and amount + network_fee <= held(symbol):
                    transfer(tick(), symbol, "withdrawal", amount, network_fee)
            else:
                symbol = rng.choice(["BTC", "ETH", "SOL"])
                amount = lot(symbol, Decimal(rng.randrange(300, 1500)) / reference_price(symbol, slot))
                if amount > 0:
                    transfer(tick(), symbol, "deposit", amount)

        moment = tick()
        usd_price = reference_price(base, moment) / reference_price(quote, moment)
        noise = Decimal(repr(round(rng.uniform(0.997, 1.003), 5)))
        decimals = BNB_QUOTE_PRICE_DECIMALS if quote == "BNB" else ASSETS[base][1]
        price = (usd_price * noise).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
        notional_usd = Decimal(rng.randrange(40, 1800))
        wanted = lot(base, notional_usd / reference_price(base, moment))
        smallest = Decimal(1).scaleb(-ASSETS[base][2])

        cash = held(quote)
        cash_usd = cash * reference_price(quote, moment)
        sell = rng.random() < (0.75 if cash_usd < 2000 else 0.25 if cash_usd > 80000 else 0.47)
        if base == "BNB" and quote == "USDT" and spec.pays_fees_in_bnb and \
                held("BNB") * reference_price("BNB", moment) < BNB_LOW_WATER_USD:
            sell = False
            wanted = lot(base, Decimal(rng.randrange(*BNB_TOP_UP_USD)) / reference_price(base, moment))

        if sell:
            # Never the whole position, and for BNB never the fee reserve.
            available = held(base) * Decimal(repr(round(rng.uniform(0.15, 0.6), 4)))
            quantity = lot(base, min(wanted, available))
            if quantity >= smallest and quantity * price >= QUANTUM * 100:
                trade(moment, base, quote, "SELL", quantity, price)
                continue
            # Nothing (worth selling) is held: buy instead.

        cost = wanted * price
        if cost > cash * Decimal("0.5"):
            if quote in STABLECOINS:
                # Cash is short: the owner pays more in, as a real one would.
                top_up = Decimal(rng.randrange(5, 20)) * 1000
                transfer(moment, quote, "deposit", top_up)
                moment = tick()
            else:
                wanted = lot(base, cash * Decimal("0.4") / price)
        if wanted >= smallest and wanted * price <= held(quote):
            trade(moment, base, quote, "BUY", wanted, price)
            continue
        # Too little of the quote coin for the smallest lot (a BNB-quoted pair
        # while BNB is low): trade the day's most liquid dollar pair instead.
        fallback = lot("BTC", Decimal(rng.randrange(100, 600)) / reference_price("BTC", moment))
        fallback_price = (reference_price("BTC", moment) * noise).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if fallback * fallback_price > held("USDT"):
            transfer(moment, "USDT", "deposit", Decimal(rng.randrange(5, 20)) * 1000)
            moment = tick()
        trade(moment, "BTC", "USDT", "BUY", fallback, fallback_price)

    # Cash that piled up is taken out again, like profits being banked: after
    # the last trade, so no later buy counts on it.
    closing = end - timedelta(minutes=10)
    assert all(body["executed_at"] < _iso(closing) for body in history.trades[-3:])
    for offset, symbol in enumerate(STABLECOINS):
        if held(symbol) > 50000:
            transfer(closing + timedelta(minutes=offset), symbol, "withdrawal",
                     lot(symbol, held(symbol) * Decimal("0.4")), Decimal("1"))

    assert len(history.trades) == spec.trades
    assert all(amount >= 0 for amount in balance.values())
    history.transfers.sort(key=lambda body: body["occurred_at"])
    return history


# ── Writing it through the application ──────────────────────────────────────

class Refused(Exception):
    """The run was stopped before anything was changed."""


def database_name() -> str:
    from sqlalchemy import text

    from database.connection import engine

    with engine.connect() as connection:
        return connection.execute(text("SELECT current_database()")).scalar()


def check_database(confirmed: Optional[str]) -> str:
    """The connected database's name, or Refused when it may be a real one."""
    name = database_name()
    if any(word in name.lower() for word in SAFE_DATABASE_WORDS) or confirmed == name:
        return name
    raise Refused(
        f"Refusing to run: the database is named '{name}', which does not say it is a test or "
        f"development database. This script replaces the history of the perf_* accounts. If that is "
        f"what you want here, run it again with: --confirm-database {name}"
    )


def _owned(username: str) -> bool:
    return username.startswith(USERNAME_PREFIX) and any(spec.username == username for spec in SPECS)


def _get_or_create_user(db, spec: Spec, log):
    from sqlalchemy import func

    from core.auth import auth_manager
    from core.validators import validate_password_strength
    from database.models import User

    assert _owned(spec.username)
    password = os.getenv("PERF_USER_PASSWORD") or None
    if password:
        validate_password_strength(password)
    user = db.query(User).filter(func.lower(User.username) == spec.username).first()
    if user is not None:
        if user.encrypted_api_key or user.encrypted_api_secret or user.last_sync_at is not None:
            raise Refused(
                f"Refusing to touch '{spec.username}' (id={user.id}): it has exchange credentials or "
                "has synced with an exchange, so it is not one of this script's accounts."
            )
        if password:
            user.hashed_password = auth_manager.get_password_hash(password)
        user.is_active, user.is_verified = True, True
        db.commit()
        log(f"{spec.username}: existing account (id={user.id}), history will be replaced")
        return user
    generated = None if password else secrets.token_urlsafe(18)
    user = User(
        username=spec.username, email=f"{spec.username}@{EMAIL_DOMAIN}",
        hashed_password=auth_manager.get_password_hash(password or generated),
        first_name=spec.first_name, last_name=spec.last_name,
        is_active=True, is_verified=True, timezone="UTC", preferred_currency="USD",
    )
    db.add(user)
    db.commit()
    log(f"{spec.username}: created (id={user.id}, {user.email})")
    if generated:
        log(f"{spec.username}: password (shown only now): {generated}")
    return user


def _clear_history(db, user_id: int) -> None:
    """Remove what an earlier run (or earlier ad hoc seeding) left for this
    account, under the account's ledger lock."""
    from core.cache import bump_user_version
    from database.models import Holding, ImportRun, Trade, Transfer
    from services.ledger.holdings import take_ledger_lock

    try:
        take_ledger_lock(db, user_id)
        for model in (Trade, Transfer, Holding, ImportRun):
            db.query(model).filter(model.user_id == user_id).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        raise
    bump_user_version(user_id)


def _fill_missing_prices(db, history: History, log) -> None:
    """A current price for every asset the account ends up holding, where none
    is stored. Never replaces one: the live feed's real prices win."""
    from database.models import Asset, CurrentPrice

    filled = []
    for symbol, amount in sorted(history.balances.items()):
        if amount <= 0:
            continue
        asset = db.query(Asset).filter(Asset.symbol == symbol).first()
        if asset is None or db.query(CurrentPrice).filter(CurrentPrice.asset_id == asset.id).first() is not None:
            continue
        price = Decimal("1") if symbol in STABLECOINS else history.last_prices[symbol]
        db.add(CurrentPrice(asset_id=asset.id, price_usd=price, data_source="perf_seed"))
        filled.append(symbol)
    db.commit()
    if filled:
        log(f"{history.spec.username}: no current price was stored for {', '.join(filled)}; "
            "filled with the synthetic one until the live feed writes a real one")


def verify(db, user_id: int, history: History) -> List[str]:
    """What the application derived, checked against the generator's own
    books. Returns the problems found (empty: consistent)."""
    from database.models import Asset, Holding, Trade

    problems = []
    stored = {
        symbol: quantity for symbol, quantity in (
            db.query(Asset.symbol, Holding.total_quantity)
            .join(Holding, Holding.asset_id == Asset.id)
            .filter(Holding.user_id == user_id, Holding.total_quantity > 0)
        )
    }
    expected = {symbol: amount for symbol, amount in history.balances.items() if amount > 0}
    for symbol in sorted(set(stored) | set(expected)):
        if stored.get(symbol, ZERO) != expected.get(symbol, ZERO):
            problems.append(
                f"{symbol}: the holdings say {stored.get(symbol, ZERO)}, the generated history ends "
                f"with {expected.get(symbol, ZERO)}"
            )
    count = db.query(Trade).filter(Trade.user_id == user_id).count()
    if count != len(history.trades):
        problems.append(f"{count} trades are stored, {len(history.trades)} were generated")
    return problems


def unvalued_sells(db, user_id: int) -> int:
    """SELL trades the application could not give a realized P&L (a quote coin
    with no USD price at the time; never an uncovered sale, see `generate`)."""
    from database.models import Trade

    return (
        db.query(Trade)
        .filter(Trade.user_id == user_id, Trade.side == "SELL", Trade.realized_pnl_usd.is_(None))
        .count()
    )


def seed_account(db, spec: Spec, as_of: date, seed: int = DEFAULT_SEED, log=print) -> Dict[str, object]:
    """Create or replace one account. Returns a summary."""
    from core.errors import ValidationError
    from services.binance.daily_closes import refresh_after_write
    from services.ledger import transfers as transfer_ledger
    from services.ledger import trades as trade_ledger

    if not _owned(spec.username):
        raise Refused(f"'{spec.username}' is not an account this script owns")
    history = generate(spec, as_of, seed)

    trades = []
    for row, body in enumerate(history.trades, start=1):
        parsed, errors = trade_ledger.normalize_trade(body, row)
        if errors:
            raise ValidationError(f"generated trade {row} is not valid", {"errors": errors, "trade": body})
        trades.append(parsed)
    transfers = [transfer_ledger.normalize_transfer(body) for body in history.transfers]

    user = _get_or_create_user(db, spec, log)
    user_id = user.id
    _clear_history(db, user_id)
    # Transfers first: each one replays the ledger, which is still short.
    for data in transfers:
        transfer_ledger.create_manual_transfer(db, user_id, data)
    result = trade_ledger.import_trades(db, user_id, trades, trade_ledger.CSV_SOURCE)
    if result["new_trades"] != len(trades):
        raise RuntimeError(f"{spec.username}: {result['new_trades']} of {len(trades)} trades were stored")
    if not result["holdings"]["updated"]:
        raise RuntimeError(f"{spec.username}: holdings were not rebuilt ({result['holdings']['reason']})")
    # As after the manual and CSV routes: fetch the daily closes the history
    # needs (BNB for BNB-quoted trades) and derive everything again with them.
    refresh_after_write(user_id)
    db.expire_all()
    _fill_missing_prices(db, history, log)

    problems = verify(db, user_id, history)
    unvalued = unvalued_sells(db, user_id)
    summary = {
        "username": spec.username, "user_id": user_id, "trades": len(trades), "transfers": len(transfers),
        "holdings": sum(1 for amount in history.balances.values() if amount > 0),
        "problems": problems, "unvalued_sells": unvalued,
    }
    log(f"{spec.username}: {len(trades)} trades, {len(transfers)} transfers, {summary['holdings']} holdings")
    for problem in problems:
        log(f"{spec.username}: INCONSISTENT: {problem}")
    if unvalued:
        log(
            f"{spec.username}: {unvalued} sale(s) have no realized P&L yet: the USD price of their quote "
            "coin on those days is not stored (no network for Binance's public candles?). Run this "
            "again, or POST /api/trades/historic-prices/refresh as that user."
        )
    return summary


def prune(db, log=print) -> List[str]:
    """Delete users named perf_* that this script does not define."""
    from database.models import User

    removed = []
    known = {spec.username for spec in SPECS}
    for user in db.query(User).filter(User.username.like("perf\\_%", escape="\\")).order_by(User.id).all():
        if user.username in known or not user.username.startswith(USERNAME_PREFIX):
            continue
        if user.encrypted_api_key or user.last_sync_at is not None:
            log(f"{user.username}: left alone (it has exchange credentials or has synced)")
            continue
        removed.append(user.username)
        db.delete(user)
        log(f"{user.username}: deleted (not one of this script's accounts)")
    db.commit()
    return removed


def check(db, log=print) -> int:
    """Report the state of the accounts. Changes nothing."""
    from database.models import Holding, Trade, Transfer, User

    missing = 0
    for spec in SPECS:
        user = db.query(User).filter(User.username == spec.username).first()
        if user is None:
            log(f"{spec.username}: not present")
            missing += 1
            continue
        trades = db.query(Trade).filter(Trade.user_id == user.id).count()
        sources = sorted({source or "?" for (source,) in db.query(Trade.import_source)
                          .filter(Trade.user_id == user.id).distinct()})
        transfers = db.query(Transfer).filter(Transfer.user_id == user.id).count()
        holdings = db.query(Holding).filter(Holding.user_id == user.id, Holding.total_quantity > 0).count()
        log(f"{spec.username} (id={user.id}): {trades} trades (sources: {', '.join(sources) or 'none'}), "
            f"{transfers} transfers, {holdings} holdings, {unvalued_sells(db, user.id)} sale(s) without realized P&L")
        if trades != spec.trades or sources != ["csv"]:
            log(f"{spec.username}: not what this script writes ({spec.trades} trades, source csv): run it to replace")
            missing += 1
    return 1 if missing else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Create or replace the synthetic perf_* accounts.")
    parser.add_argument("--check", action="store_true", help="report the accounts' state and change nothing")
    parser.add_argument("--confirm-database", metavar="NAME",
                        help="the exact name of the connected database, needed unless it contains 'test' or 'dev'")
    parser.add_argument("--as-of", metavar="YYYY-MM-DD", help="the day the history ends (default: today, UTC)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"random seed (default {DEFAULT_SEED})")
    parser.add_argument("--only", metavar="USERNAME", action="append", choices=[spec.username for spec in SPECS],
                        help="seed only this account (may be repeated)")
    parser.add_argument("--prune", action="store_true",
                        help="also delete other users named perf_* (left by earlier ad hoc seeding)")
    args = parser.parse_args(argv)

    from database.connection import SessionLocal

    try:
        as_of = date.fromisoformat(args.as_of) if args.as_of else datetime.now(timezone.utc).date()
    except ValueError:
        parser.error("--as-of must be a date, YYYY-MM-DD")
    if as_of > datetime.now(timezone.utc).date():
        parser.error("--as-of may not be in the future")

    db = SessionLocal()
    try:
        if args.check:
            return check(db)
        name = check_database(args.confirm_database)
        print(f"Seeding perf accounts in database '{name}' (history ends {as_of}, seed {args.seed})")
        failed = False
        for spec in SPECS:
            if args.only and spec.username not in args.only:
                continue
            summary = seed_account(db, spec, as_of, args.seed)
            failed = failed or bool(summary["problems"])
        if args.prune:
            prune(db)
        return 1 if failed else 0
    except Refused as refusal:
        print(str(refusal))
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
