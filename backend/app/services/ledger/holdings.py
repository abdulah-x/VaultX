"""Holdings for accounts whose only record of what they own is their own ledger:
the trades and transfers they entered.

THE RULE (one place, so every ledger write applies the same one)

Holdings have two possible sources, and an account uses exactly one of them:

- **exchange**: a balance sync or a live order fill wrote them
  (`api/portfolio_sync.py`, `api/orders.py`). Balances include deposits,
  withdrawals, rewards and everything else the trade list does not show, so
  they are the truth and nothing here may overwrite them. For such an account a
  manual or CSV trade, or a transfer, changes the history and realized P&L only.
- **ledger**: the account has never been connected to an exchange, so the trade
  list and the manual transfers are all there is. After every write to them
  (manual trade, CSV import, manual transfer, edit, delete) the holdings are
  rebuilt from the whole ledger.

An account is in ledger mode only when ALL of these hold (`holdings_mode`):

1. it has no stored Binance credentials (and the server is not in
   BINANCE_SINGLE_USER_MODE, where every user acts on the env account);
2. it has never completed a balance sync (`users.last_sync_at` is NULL);
3. every trade it has was entered by hand or by CSV (`import_source` is
   'manual' or 'csv'): no Binance-imported, order-endpoint or seeded trades;
   and every transfer it has was entered by hand (`source` is 'manual');
4. the holdings it has right now are exactly what its trades and completed
   transfers produce (or it has none). Holdings that came from anywhere else
   (a seed script, an old sync) therefore are never overwritten.

Rebuilt holdings are the end positions of the SAME chronological
moving-average replay that sets `Trade.realized_pnl_usd`
(`api.trade_import.replay_realized_pnl`), so cost basis, realized P&L and the
trade list cannot disagree:

- a BUY adds `quantity - fee paid in the base asset` at the trade's USD cost;
- a SELL removes `quantity + fee paid in the base asset`; what is left keeps
  its average cost;
- on a non-USD pair the quote asset moves too (selling ETH for BTC acquires
  BTC at its USD value; buying ETH with BTC disposes of BTC);
- USD stablecoins are cash, tracked in quantity at a fixed cost of 1 USD a
  unit: a BUY on a dollar pair takes the quote amount out, a SELL puts it in,
  a fee charged in a stablecoin takes it out. The balance never goes below
  zero (a trades-only ledger rarely shows where the first dollars came from;
  cash spent before it was seen is simply not there to take), and a positive
  balance is a holding like any other, valued by the usual price precedence
  (live price, else 1 USD);
- a fee paid in the quote coin of a pair not quoted in dollars leaves that many
  fewer of them: a BUY takes `quote amount + fee` out of the quote coin, a
  SELL adds `quote amount - fee`;
- a fee paid in a third asset (BNB on BTCUSDT) comes out of that asset's
  position at its average cost, as far as the ledger holds it, with no P&L
  booked (like a withdrawal's fee). No fee changes the realized P&L of its own
  trade;
- quantity bought on a pair whose quote had no USD price at the time is held
  at the average cost of the rest of the position (zero when there is none),
  the same fallback `orders._record_fill` and the balance sync use;
- a SELL of more than the ledger holds leaves the position at zero;
- a completed deposit adds its amount at its USD value at the time (quantity
  without a known value is held like the unpriced BUY above); a completed
  withdrawal removes its amount plus its fee and what is left keeps its
  average cost. A stablecoin deposit adds that much cash at 1 USD a unit and a
  stablecoin withdrawal takes `amount + fee` out. At the same instant deposits
  come before trades and withdrawals after them
  (`services/analytics/valuation.py`).

EXCHANGE MODE: quantity from the exchange, cost basis from the history

In exchange mode the QUANTITY of a holding is whatever the balance sync or a
live fill wrote, and nothing here changes it. Its COST BASIS comes from the
same replay (`apply_history_cost_basis`), applied after every balance sync,
trade import, transfer import and ledger write:

- an asset the replay ends with costed quantity for is held at the replay's
  average cost: `cost = held quantity x (replay cost / replay costed quantity)`;
- a USD stablecoin is held at 1 USD a unit;
- an asset the replay has no costed quantity for keeps the basis the balance
  sync gave it (`portfolio_sync.apply_balance_to_holding`: an increase is
  priced at the market price of the moment the sync saw it).

When the replay explains less than the held quantity (beyond a 1% slack for
fee dust, `history_covers`), the part it does not explain is carried at the
same average as the part it does, or at the sync's basis when it explains
none of it; either way that holding's cost basis is an estimate, and every
totals object names it in `cost_basis_estimated_assets`
(`valuation.estimated_basis_symbols`). The holdings table has no column for
this, so the flag is derived from the history when holdings are read (cached
per data version), not stored.
"""
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from core.errors import ValidationError
from database.models import Asset, CurrentPrice, Holding, Trade, Transfer, User
from services.analytics.symbols import USD_QUOTE_ASSETS

logger = logging.getLogger(__name__)

MANUAL_SOURCES = ("manual", "csv")

ZERO = Decimal("0")
# DECIMAL(20, 8) holds 12 integer digits.
_COLUMN_LIMIT = Decimal("1000000000000")
_PERCENT_LIMIT = Decimal("1000000")

# pg_advisory_xact_lock(key1, key2): key1 names this lock family, key2 is the user id.
_LEDGER_LOCK_NAMESPACE = 0x564C5458


def take_ledger_lock(db: Session, user_id: int) -> None:
    """Serialize ledger writes for one user until the transaction ends.

    Every ledger write reads the whole trade list, changes it and rewrites what
    is derived from it; two of them interleaving would each derive from a list
    that lacks the other's change.
    """
    db.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, :user_id)"),
        {"namespace": _LEDGER_LOCK_NAMESPACE, "user_id": int(user_id)},
    )


@dataclass(frozen=True)
class HoldingsMode:
    ledger: bool
    reason: str

    def describe(self, updated: bool) -> Dict[str, Any]:
        return {
            "mode": "ledger" if self.ledger else "exchange",
            "updated": bool(updated and self.ledger),
            "reason": self.reason,
        }


_REASONS = {
    "ledger": "Holdings are derived from this account's manual and CSV trades and its manual transfers.",
    "binance_connected": (
        "A Binance account is connected: holdings follow its balances, and this "
        "trade only affects trade history and realized P&L."
    ),
    "synced_from_exchange": (
        "Holdings were synced from an exchange: they are left as synced, and this "
        "trade only affects trade history and realized P&L."
    ),
    "exchange_trades": (
        "This account has trades that were not entered by hand, so holdings are "
        "not derived from the trade list; this trade only affects trade history "
        "and realized P&L."
    ),
    "exchange_transfers": (
        "This account has deposits or withdrawals imported from an exchange, so "
        "holdings are not derived from the ledger; this trade only affects trade "
        "history and realized P&L."
    ),
    "holdings_not_from_trades": (
        "This account's holdings do not come from its trade list, so they are "
        "left as they are; this trade only affects trade history and realized P&L."
    ),
}


def _mode(ledger: bool, key: str) -> HoldingsMode:
    return HoldingsMode(ledger, _REASONS[key])


def _replayed_quantities(rows: List[Dict[str, Any]], fees_in_other_coins: bool = True,
                         stablecoin_cash: bool = True) -> Dict[str, Decimal]:
    """{asset symbol: quantity} the replay rows produce (non-zero only).

    Quantities do not depend on any USD rate (a rate only decides whether
    quantity is tracked with a cost or without one), so none is looked up.
    """
    from api.trade_import import POSITION_QTY, POSITION_UNCOSTED_QTY, replay_realized_pnl

    positions: Dict[str, List[Any]] = {}
    replay_realized_pnl(
        rows, lambda _symbol, _when: None, positions,
        fees_in_other_coins=fees_in_other_coins, stablecoin_cash=stablecoin_cash,
    )
    quantities = {
        symbol: pos[POSITION_QTY] + pos[POSITION_UNCOSTED_QTY] for symbol, pos in positions.items()
    }
    return {symbol: qty for symbol, qty in quantities.items() if qty > 0}


def holdings_match_ledger(db: Session, user_id: int, stored: Dict[str, Decimal]) -> bool:
    """Whether `stored` ({symbol: quantity}, non-zero only) is what the ledger
    produces.

    `stored` is compared with what the user's trades and completed transfers
    replay into. Holdings rebuilt under an older rule did come from the trade
    list too, so they count as a match, and the next rebuild brings them to
    the current rule: those rebuilt before stablecoin cash was tracked (no
    stablecoin balance), and before that, those rebuilt before fees paid in a
    quote coin or in a third coin were taken out of the ledger.
    """
    from api.trade_import import load_replay_rows

    _trades, rows = load_replay_rows(db, user_id)
    if stored == _replayed_quantities(rows):
        return True
    if stored == _replayed_quantities(rows, stablecoin_cash=False):
        return True
    return stored == _replayed_quantities(rows, fees_in_other_coins=False, stablecoin_cash=False)


def holdings_mode(db: Session, user_id: int) -> HoldingsMode:
    """Where this account's holdings come from (see the module docstring).

    Call it BEFORE changing the trade list: condition 4 compares the stored
    holdings with what the list produces as it stands.
    """
    from services.binance.client import single_user_mode

    user = (
        db.query(User.encrypted_api_key, User.encrypted_api_secret, User.last_sync_at)
        .filter(User.id == user_id)
        .first()
    )
    if user is None or user.encrypted_api_key or user.encrypted_api_secret or single_user_mode():
        return _mode(False, "binance_connected")
    if user.last_sync_at is not None:
        return _mode(False, "synced_from_exchange")

    exchange_trade = (
        db.query(Trade.id)
        .filter(
            Trade.user_id == user_id,
            or_(Trade.import_source.is_(None), Trade.import_source.notin_(MANUAL_SOURCES)),
        )
        .first()
    )
    if exchange_trade is not None:
        return _mode(False, "exchange_trades")
    exchange_transfer = (
        db.query(Transfer.id)
        .filter(Transfer.user_id == user_id, Transfer.source != "manual")
        .first()
    )
    if exchange_transfer is not None:
        return _mode(False, "exchange_transfers")

    stored = {
        symbol: quantity
        for symbol, quantity in (
            db.query(Asset.symbol, Holding.total_quantity)
            .join(Holding, Holding.asset_id == Asset.id)
            .filter(Holding.user_id == user_id, Holding.total_quantity != 0)
            .all()
        )
    }
    if stored and not holdings_match_ledger(db, user_id, stored):
        return _mode(False, "holdings_not_from_trades")
    return _mode(True, "ledger")


def _fits(value: Decimal, symbol: str) -> Decimal:
    if abs(value) >= _COLUMN_LIMIT:
        raise ValidationError(
            f"This change would make the {symbol} position too large to store.",
            {"asset": symbol},
        )
    return value


def rebuild_holdings(db: Session, user_id: int, positions: Dict[str, List[Any]]) -> Dict[str, Any]:
    """Set the user's holdings to the replay's end `positions`.

    `positions` is what `recompute_realized_pnl(..., positions=...)` filled in.
    Runs inside the caller's transaction and does not commit. Only for an
    account in ledger mode.
    """
    from api.trade_import import (
        POSITION_COST, POSITION_FIRST_AT, POSITION_LAST_AT, POSITION_QTY, POSITION_UNCOSTED_QTY,
    )

    targets: Dict[str, Dict[str, Any]] = {}
    for symbol, pos in positions.items():
        costed_qty, cost, uncosted_qty = pos[POSITION_QTY], pos[POSITION_COST], pos[POSITION_UNCOSTED_QTY]
        quantity = costed_qty + uncosted_qty
        if quantity <= 0:
            continue
        # Quantity without a known cost is carried at the average of the rest.
        average = (cost / costed_qty) if costed_qty > 0 else ZERO
        total_cost = cost + uncosted_qty * average
        targets[symbol] = {
            "quantity": _fits(quantity, symbol),
            "cost": _fits(total_cost, symbol),
            "first_at": pos[POSITION_FIRST_AT],
            "last_at": pos[POSITION_LAST_AT],
        }

    assets = (
        db.query(Asset.id, Asset.symbol).filter(Asset.symbol.in_(list(targets))).all() if targets else []
    )
    asset_id_by_symbol = {symbol: asset_id for asset_id, symbol in assets}
    target_by_asset_id = {asset_id_by_symbol[symbol]: target for symbol, target in targets.items()}

    # The same row lock the balance sync and the order path take.
    existing = db.query(Holding).filter(Holding.user_id == user_id).with_for_update().all()
    holding_by_asset_id = {h.asset_id: h for h in existing}

    asset_ids = set(target_by_asset_id) | set(holding_by_asset_id)
    live_prices = {
        asset_id: price
        for asset_id, price in (
            db.query(CurrentPrice.asset_id, CurrentPrice.price_usd)
            .filter(CurrentPrice.asset_id.in_(asset_ids))
            .all() if asset_ids else []
        )
        if price is not None and price > 0
    }
    realized_by_asset = dict(
        db.query(Trade.base_asset_id, func.sum(Trade.realized_pnl_usd))
        .filter(Trade.user_id == user_id, Trade.realized_pnl_usd.isnot(None))
        .group_by(Trade.base_asset_id)
        .all()
    )

    created = updated = zeroed = 0
    for asset_id, target in target_by_asset_id.items():
        holding = holding_by_asset_id.get(asset_id)
        if holding is None:
            holding = Holding(user_id=user_id, asset_id=asset_id)
            db.add(holding)
            created += 1
        else:
            updated += 1
        quantity, cost = target["quantity"], target["cost"]
        price = live_prices.get(asset_id)
        holding.total_quantity = quantity
        holding.available_quantity = quantity
        holding.locked_quantity = ZERO
        holding.total_cost_usd = cost
        holding.average_cost_usd = cost / quantity
        holding.current_price_usd = price
        if price is None:
            holding.current_value_usd = None
            holding.unrealized_pnl_usd = None
            holding.unrealized_pnl_percentage = None
        else:
            # A snapshot only (readers revalue at the live price): a figure the
            # column cannot hold is stored as unknown, not refused.
            value = quantity * price
            unrealized = value - cost
            percentage = (unrealized / cost * 100) if cost > 0 else None
            if percentage is not None and abs(percentage) >= _PERCENT_LIMIT:
                percentage = None
            storable = value < _COLUMN_LIMIT
            holding.current_value_usd = value if storable else None
            holding.unrealized_pnl_usd = unrealized if storable else None
            holding.unrealized_pnl_percentage = percentage if storable else None
        holding.realized_pnl_usd = realized_by_asset.get(asset_id) or ZERO
        holding.first_acquired_at = target["first_at"]
        holding.last_transaction_at = target["last_at"]

    for asset_id, holding in holding_by_asset_id.items():
        if asset_id in target_by_asset_id:
            continue
        realized = realized_by_asset.get(asset_id) or ZERO
        if (holding.total_quantity or ZERO) != 0 or (holding.total_cost_usd or ZERO) != 0:
            zeroed += 1
        holding.total_quantity = ZERO
        holding.available_quantity = ZERO
        holding.locked_quantity = ZERO
        holding.total_cost_usd = ZERO
        holding.average_cost_usd = ZERO
        holding.current_value_usd = ZERO
        holding.unrealized_pnl_usd = ZERO
        holding.unrealized_pnl_percentage = None
        holding.realized_pnl_usd = realized

    db.flush()
    return {"open_positions": len(target_by_asset_id), "created": created, "updated": updated, "zeroed": zeroed}


# How far the held quantity may exceed what the history explains before the
# holding's cost basis counts as an estimate: fee dust and rounding, not real
# transfers (the same slack `irr.py` allows between its ledger and a holding).
BASIS_TOLERANCE = Decimal("0.01")
BASIS_DUST = Decimal("0.00000001")


def history_covers(held: Decimal, costed: Decimal) -> bool:
    """Whether `costed` (quantity the replay ends with at a known cost)
    explains a holding of `held`."""
    return held <= costed + BASIS_DUST + held * BASIS_TOLERANCE


def apply_history_cost_basis(db: Session, user_id: int, positions: Dict[str, List[Any]]) -> Dict[str, Any]:
    """Give an exchange-mode account's holdings the cost basis its history
    shows (the rule is in the module docstring). Quantities are not touched.

    `positions` is the replay's end state (`recompute_realized_pnl(...,
    positions=...)` or `replay_positions`). Runs inside the caller's
    transaction and does not commit. Returns the symbols by where their basis
    comes from: {"from_history": [...], "estimated": [...]}; `estimated` are
    the open holdings whose quantity the history does not fully explain.
    """
    from api.trade_import import POSITION_COST, POSITION_QTY

    rows = (
        db.query(Holding, Asset.symbol)
        .join(Asset, Holding.asset_id == Asset.id)
        .filter(Holding.user_id == user_id, Holding.total_quantity > 0)
        .with_for_update(of=Holding)
        .all()
    )
    from_history: List[str] = []
    estimated: List[str] = []
    for holding, symbol in rows:
        quantity = holding.total_quantity
        if symbol in USD_QUOTE_ASSETS:
            average = Decimal("1")
        else:
            position = positions.get(symbol)
            costed = position[POSITION_QTY] if position else ZERO
            if not history_covers(quantity, costed):
                estimated.append(symbol)
            if costed <= 0:
                continue  # nothing known about its cost: the sync's basis stays
            average = position[POSITION_COST] / costed
        cost = quantity * average
        if abs(cost) >= _COLUMN_LIMIT:
            continue
        from_history.append(symbol)
        if cost == (holding.total_cost_usd or ZERO):
            continue
        holding.total_cost_usd = cost
        holding.average_cost_usd = average
        # The stored snapshot follows the stored cost (readers revalue live).
        price = holding.current_price_usd
        if price is not None and holding.current_value_usd is not None:
            unrealized = quantity * price - cost
            percentage = (unrealized / cost * 100) if cost > 0 else None
            if percentage is not None and abs(percentage) >= _PERCENT_LIMIT:
                percentage = None
            if abs(unrealized) < _COLUMN_LIMIT:
                holding.unrealized_pnl_usd = unrealized
                holding.unrealized_pnl_percentage = percentage
    db.flush()
    return {"from_history": sorted(from_history), "estimated": sorted(estimated)}


def replay_positions(db: Session, user_id: int) -> Dict[str, List[Any]]:
    """End positions of the shared replay for this user, without writing the
    trades' realized P&L (for a caller that changed holdings, not history)."""
    from api.trade_import import (
        SIDE_DEPOSIT, TRANSFER_SIDES, history_usd_rate, load_replay_rows, replay_realized_pnl,
    )

    positions: Dict[str, List[Any]] = {}
    _trades, rows = load_replay_rows(db, user_id)
    if not rows:
        return positions
    usd_rate = history_usd_rate(db)
    usd_rate.preload(
        (row['asset'], row['executed_at']) if row['side'] in TRANSFER_SIDES else (row['quote'], row['executed_at'])
        for row in rows
        if row['side'] not in TRANSFER_SIDES or (row['side'] == SIDE_DEPOSIT and row['usd_value'] is None)
    )
    replay_realized_pnl(rows, usd_rate, positions)
    return positions


def apply_trade_list_change(db: Session, user_id: int, mode: HoldingsMode) -> Dict[str, Any]:
    """Bring everything derived from the ledger up to date after a change to
    the trade list or to the transfers.

    Replays the whole ledger once: realized P&L is rewritten on the trades, and
    the holdings follow the same replay: rebuilt from it for a ledger-mode
    account, and given its cost basis (quantities untouched) for an
    exchange-mode one. Runs inside the caller's transaction (which must already
    hold the ledger lock) and does not commit. `mode` is `holdings_mode()`
    taken before the change.
    """
    from api.trade_import import recompute_realized_pnl

    positions: Dict[str, List[Any]] = {}
    recompute_realized_pnl(db, user_id, positions=positions)
    if not mode.ledger:
        apply_history_cost_basis(db, user_id, positions)
        return mode.describe(False)
    rebuild_holdings(db, user_id, positions)
    return mode.describe(True)
