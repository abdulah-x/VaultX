"""
Money in and money out: what "invested" means (owner's decision, 2026-12-29).

INVESTED IS THE MONEY THE USER PUT INTO THE ACCOUNT, not what trades moved
around inside it. 100 USDT bought from a person, turned into BTC, sold at a
gain and bought back is 100 invested, however many trades there were.

The boundary (one rule, whether the holdings are synced or rebuilt from the
ledger)
    Inside the account is everything the shared replay tracks: coins,
    stablecoins and a fiat balance on the exchange. Outside are other wallets,
    people (P2P) and the bank. A trade swaps one thing inside for another, so
    a trade is never money in or out by itself: not a stablecoin swap
    (USDCUSDT), not a sale for lira. What crosses the boundary is

    * a completed deposit or withdrawal (P2P orders and opening balances are
      stored as such);
    * whatever a trade spent, sold or paid as a fee, or a withdrawal took,
      BEYOND the balance the history shows. It must have come in, although no
      record says so.

    Fiat follows the same rule and needs no other: buying BTC or USDT with
    lira that no record shows arriving is that much money in; lira received
    from a sale stays inside, in the portfolio value like any balance, so it
    is not money out; spent again, it is not money in a second time. If it is
    no longer held (it went to the bank) it is money out, see below.

USD figures
    A unit of a USD stablecoin is 1 USD, always. So a P2P purchase of 100 USDT
    is 100 USD whatever was paid for it (the fiat is reported next to it, as
    paid, never converted), and lira spent on 100 USDT is 100 USD even when
    the lira has no known rate. Anything else is worth its USD value at the
    time (`QuoteConverter.transfer_usd`, `rate`). A value that is unknown is
    left out, named in the reasons, and makes the profit unknown; it is never
    replaced by a guess.

Money in (`invested`)
    p2p               bought from a person for fiat
    other wallets     deposits (from a wallet, or fiat from a bank)
    opening balances  what the account held before the recorded history
    exchange fiat     fiat that trades used beyond the fiat balance the history
                      shows: a recorded purchase, so not an estimate
    estimated         money no record shows arriving:
      * stablecoins that left beyond the recorded balance;
      * coins sold, spent, paid as a fee or sent away beyond the recorded
        balance, at their value at that moment (what the sale brought);
      * held quantity beyond what the history ends with: a stablecoin at
        1 USD, anything else at that part's share of the holding's cost basis.

Money out (`taken_out`), shown separately: it never makes `invested` smaller
    p2p               sold to a person for fiat
    other wallets     withdrawals. The amount that was sent; the network fee is
                      a cost, like every fee, and shows as less profit
    estimated         quantity the history ends with that is no longer held, at
                      its average cost (when it left is not known, so neither
                      is a gain or loss made up)

    An unrecorded swap. When some of one asset is gone and money came in unseen
    as well, the likely cause is one exchange inside the account that VaultX
    does not record (Binance Convert, dust): 100 USDT gone and 100 USD of BTC
    unexplained is not 100 out and another 100 in. So the two estimates are set
    off against each other and only the difference is counted, in or out. The
    profit is the same either way.

    Held and recorded quantities are compared with the slack a cost basis has
    (`services/ledger/holdings.history_covers`): within it nothing is
    estimated. In a ledger-mode account the two are equal by construction, so
    the last line of either list is an exchange-mode matter.

Profit
    portfolio value (cash included) + taken out - invested. Null when nothing
    was invested or a value it needs is unknown, with a note.

    It equals realized + unrealized P&L when everything has a known value,
    except for what those two do not book:
      * a coin that was withdrawn or sold on P2P for more or less than its
        average cost (a withdrawal realizes nothing);
      * fees taken from cash or from another coin, and withdrawal fees;
      * the gain on a coin or fiat used to PAY for something (BTC on ETHBTC):
        the replay moves it out at cost;
      * a stablecoin bought with another one off its peg.
    In each the profit here is the complete figure.

`missing_cash`
    Per stablecoin, the smallest opening balance that explains the history:
    what was spent beyond the balance plus what is held beyond it. Recorded as
    an opening balance before the first event it leaves nothing to estimate
    for that stablecoin and does not change `invested`, unless part of it was
    taken for an unrecorded swap (above).

The recorded side (`MoneyFlow`) comes from one pass over the rows the other
totals read, and is cached with them. Holdings are compared on every read.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from operator import attrgetter
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from core.decimal_utils import ZERO, format_decimal, percent
from services.analytics.fiat_prices import fiat_assets
from services.analytics.symbols import USD_QUOTE_ASSETS
from services.analytics.valuation import TRANSFER_DEPOSIT, merged_events, transfer_quantity
from services.ledger.holdings import history_covers

KIND_P2P, KIND_OPENING = "p2p", "opening"


@dataclass
class MoneyFlow:
    """What the recorded trades and transfers say (no holding, no current price)."""
    p2p_in: Decimal = ZERO
    wallets_in: Decimal = ZERO
    opening_in: Decimal = ZERO
    fiat_in: Decimal = ZERO
    coins_in: Decimal = ZERO    # estimated: coins that left beyond the recorded balance
    p2p_out: Decimal = ZERO
    wallets_out: Decimal = ZERO
    missing_cash: Dict[str, Decimal] = field(default_factory=dict)   # {stablecoin: spent beyond the balance}
    missing_coins: Dict[str, Decimal] = field(default_factory=dict)  # {asset: quantity behind `coins_in`}
    balances: Dict[str, Decimal] = field(default_factory=dict)       # what the history ends with (positive only)
    transfers_without_usd_value: int = 0
    unvalued_transfers: Set[str] = field(default_factory=set)        # their assets
    unvalued_missing: Set[str] = field(default_factory=set)          # assets that came in unseen, value unknown
    # {(fiat currency, asset): [bought, paid, sold, received]}, exactly as recorded
    p2p: Dict[Tuple[str, str], List[Decimal]] = field(default_factory=dict)
    p2p_without_fiat: int = 0

    _AMOUNTS = ("p2p_in", "wallets_in", "opening_in", "fiat_in", "coins_in", "p2p_out", "wallets_out")
    _QUANTITIES = ("missing_cash", "missing_coins", "balances")
    _COUNTS = ("transfers_without_usd_value", "p2p_without_fiat")
    _SYMBOLS = ("unvalued_transfers", "unvalued_missing")

    def dump(self) -> Dict[str, Any]:
        """Plain JSON values, Decimals as their exact strings (see `valuation`)."""
        return {
            **{name: str(getattr(self, name)) for name in self._AMOUNTS},
            **{name: [[k, str(v)] for k, v in getattr(self, name).items()] for name in self._QUANTITIES},
            **{name: getattr(self, name) for name in self._COUNTS},
            **{name: sorted(getattr(self, name)) for name in self._SYMBOLS},
            "p2p": [[fiat, asset, *map(str, row)] for (fiat, asset), row in self.p2p.items()],
        }

    @classmethod
    def restore(cls, payload: Dict[str, Any]) -> "MoneyFlow":
        """Raises KeyError, TypeError, ValueError or ArithmeticError on a malformed payload."""
        return cls(
            **{name: Decimal(payload[name]) for name in cls._AMOUNTS},
            **{name: {str(k): Decimal(v) for k, v in payload[name]} for name in cls._QUANTITIES},
            **{name: int(payload[name]) for name in cls._COUNTS},
            **{name: {str(symbol) for symbol in payload[name]} for name in cls._SYMBOLS},
            p2p={(str(fiat), str(asset)): [Decimal(v) for v in row] for fiat, asset, *row in payload["p2p"]},
        )


def money_flow(trades: Iterable[Any], transfers: Iterable[Any], converter: Any) -> MoneyFlow:
    """The recorded side of the rule in the module docstring.

    `trades` and `transfers` are the account's whole history (`load_trades`,
    `load_transfer_events`), `converter` the `QuoteConverter` preloaded for them."""
    flow = MoneyFlow()
    for transfer in transfers:
        _count_transfer(flow, transfer, converter)
    unseen = _walk_balances(flow, trades, transfers, converter)
    _count_unseen(flow, unseen, converter)
    return flow


def _count_transfer(flow: MoneyFlow, transfer: Any, converter: Any) -> None:
    symbol = converter.symbol(transfer.asset_id)
    amount = transfer.amount or ZERO
    if amount <= 0:
        return
    deposit = transfer.direction == TRANSFER_DEPOSIT
    if transfer.kind == KIND_P2P:
        if transfer.fiat_currency is None or transfer.fiat_amount is None:
            flow.p2p_without_fiat += 1
        else:
            row = flow.p2p.setdefault((transfer.fiat_currency, symbol), [ZERO, ZERO, ZERO, ZERO])
            first = 0 if deposit else 2
            row[first] += amount
            row[first + 1] += transfer.fiat_amount

    usd = amount if symbol in USD_QUOTE_ASSETS else converter.transfer_usd(transfer)
    if usd is None:
        flow.transfers_without_usd_value += 1
        flow.unvalued_transfers.add(symbol)
    elif not deposit:
        if transfer.kind == KIND_P2P:
            flow.p2p_out += usd
        else:
            flow.wallets_out += usd
    elif transfer.kind == KIND_P2P:
        flow.p2p_in += usd
    elif transfer.kind == KIND_OPENING:
        flow.opening_in += usd
    else:
        flow.wallets_in += usd


def _walk_balances(flow: MoneyFlow, trades: Iterable[Any], transfers: Iterable[Any], converter: Any) -> list:
    """Follow every balance through the history, never below zero.

    The quantity rules are those of `trade_import.replay_realized_pnl`, whose
    end positions `flow.balances` equals (tests/test_money_invested.py holds
    the two together). It is a pass of its own because that replay also needs
    every rate and runs on other occasions than this one; without costs a pass
    is a fraction of it.

    Stablecoins that left beyond the balance are summed into
    `flow.missing_cash`; for anything else the event is returned as
    (symbol, quantity beyond the balance, is it a transfer, row), to be valued."""
    balances: Dict[str, Decimal] = {}
    held = balances.get
    symbol_of = converter.symbol
    trade_fields = attrgetter(
        "side", "base_asset_id", "quote_asset_id", "quantity", "quote_quantity", "commission", "commission_asset"
    )
    unseen = []

    def take(symbol: str, quantity: Decimal, is_transfer: bool, row: Any) -> None:
        if quantity <= 0 or not symbol:
            return
        left = held(symbol, ZERO) - quantity
        if left < 0:
            if symbol in USD_QUOTE_ASSETS:
                flow.missing_cash[symbol] = flow.missing_cash.get(symbol, ZERO) - left
            else:
                unseen.append((symbol, -left, is_transfer, row))
            left = ZERO
        balances[symbol] = left

    for is_transfer, row in merged_events(trades, transfers):
        if is_transfer:
            symbol = symbol_of(row.asset_id)
            quantity = transfer_quantity(row.direction, row.amount, row.fee)
            if row.direction != TRANSFER_DEPOSIT:
                take(symbol, quantity, True, row)
            elif quantity > 0:
                balances[symbol] = held(symbol, ZERO) + quantity
            continue
        # Unpacked in one step: this runs once per trade of the whole history.
        side, base_id, quote_id, quantity, quote_quantity, fee, fee_asset = trade_fields(row)
        if side == "BUY":
            received, amount, spent, cost = symbol_of(base_id), quantity, symbol_of(quote_id), quote_quantity
        else:
            received, amount, spent, cost = symbol_of(quote_id), quote_quantity, symbol_of(base_id), quantity
        amount, cost = amount or ZERO, cost or ZERO
        if not fee or fee < 0 or not fee_asset:
            fee = None
        elif fee_asset == spent:
            cost += fee
            fee = None
        elif fee_asset == received and fee <= amount:
            amount -= fee
            fee = None
        if amount > 0:
            balances[received] = held(received, ZERO) + amount
        take(spent, cost, False, row)
        if fee is not None:
            take(fee_asset, fee, False, row)
    flow.balances = {symbol: quantity for symbol, quantity in balances.items() if symbol and quantity > 0}
    return unseen


def _count_unseen(flow: MoneyFlow, unseen: list, converter: Any) -> None:
    """Value what left beyond the recorded balance: money that came in unseen."""
    def third_coin(symbol, row):
        return symbol not in (converter.symbol(row.base_asset_id), converter.symbol(row.quote_asset_id))

    # The converter was preloaded for quotes and transfers; the price of a fee
    # coin at the time of the trade is asked for here only.
    converter.preload_prices(
        (converter.asset_id(symbol), row.executed_at)
        for symbol, _quantity, is_transfer, row in unseen
        if not is_transfer and third_coin(symbol, row)
    )
    fiat = fiat_assets()
    for symbol, quantity, is_transfer, row in unseen:
        # USD value of `units` of the asset in this event.
        if is_transfer:
            usd, units = converter.transfer_usd(row), row.amount
        elif symbol == converter.symbol(row.quote_asset_id):
            units = row.quote_quantity
            if converter.symbol(row.base_asset_id) in USD_QUOTE_ASSETS:
                usd = row.quantity  # what bought 100 USDT is 100 USD
            else:
                usd = converter.quote_usd(row)
        elif symbol == converter.symbol(row.base_asset_id):
            usd, units = converter.quote_usd(row), row.quantity
        else:
            asset_id = converter.asset_id(symbol)
            known = asset_id is not None and row.executed_at is not None
            usd, units = converter.asset_usd_price(asset_id, row.executed_at) if known else None, 1
        if usd is None or not units:
            flow.unvalued_missing.add(symbol)
            continue
        value = usd * quantity / units
        if symbol in fiat and not is_transfer:
            flow.fiat_in += value
        else:
            flow.coins_in += value
            flow.missing_coins[symbol] = flow.missing_coins.get(symbol, ZERO) + quantity


# ── Against what is held now ────────────────────────────────────────────────

@dataclass
class MoneySummary:
    """Money in, money out and the profit between them, for one account."""
    flow: MoneyFlow
    portfolio_value: Decimal
    unpriced_assets: List[str]
    missing_cash: Dict[str, Decimal]                      # spent beyond the balance + held beyond it
    held_beyond: Dict[str, Decimal] = field(default_factory=dict)    # {asset: quantity}
    no_longer_held: Dict[str, Decimal] = field(default_factory=dict)
    unvalued_holdings: Set[str] = field(default_factory=set)
    estimated_in: Decimal = ZERO
    estimated_out: Decimal = ZERO
    swapped: Decimal = ZERO   # set off between the two estimates: an unrecorded swap

    @property
    def invested(self) -> Decimal:
        flow = self.flow
        return flow.p2p_in + flow.wallets_in + flow.opening_in + flow.fiat_in + self.estimated_in

    @property
    def taken_out(self) -> Decimal:
        return self.flow.p2p_out + self.flow.wallets_out + self.estimated_out

    @property
    def unknown_assets(self) -> List[str]:
        """Assets some value of which is needed for the profit and not known."""
        flow = self.flow
        return sorted(
            flow.unvalued_transfers | flow.unvalued_missing | self.unvalued_holdings | set(self.unpriced_assets)
        )

    @property
    def profit(self) -> Optional[Decimal]:
        if self.invested <= 0 or self.unknown_assets:
            return None
        return self.portfolio_value + self.taken_out - self.invested

    @property
    def note(self) -> Optional[str]:
        if self.unknown_assets:
            return (
                f"A value of {', '.join(self.unknown_assets)} is not known, so the profit is not known either."
            )
        if self.invested <= 0:
            return "No money put in is recorded, so there is no profit to measure against it."
        return None

    def reasons(self) -> List[str]:
        """Why the history is incomplete, one plain sentence per cause; empty when it is not."""
        flow = self.flow
        texts = [
            f"{_quantity(quantity, symbol)} more was spent, sold or sent than the history shows arriving."
            for symbol, quantity in sorted({**flow.missing_cash, **flow.missing_coins}.items())
        ]
        texts += [
            f"The account holds {_quantity(quantity, symbol)} more than the history explains."
            for symbol, quantity in sorted(self.held_beyond.items())
        ]
        texts += [
            f"The account holds {_quantity(quantity, symbol)} less than the history explains."
            for symbol, quantity in sorted(self.no_longer_held.items())
        ]
        if self.swapped > 0:
            texts.append(
                "What is missing of one asset and unexplained of another was taken as an exchange between them "
                f"(about {self.swapped.quantize(Decimal('0.01'))} USD), such as Binance Convert, "
                "and not as money taken out and put in again."
            )
        if flow.unvalued_transfers:
            texts.append(
                f"{flow.transfers_without_usd_value} deposit(s) or withdrawal(s) of "
                f"{', '.join(sorted(flow.unvalued_transfers))} have no known USD value and are not counted."
            )
        if flow.unvalued_missing:
            texts.append(
                f"{', '.join(sorted(flow.unvalued_missing))} was used without a record of it arriving, and its "
                "USD value at that time is not known, so it is not counted."
            )
        if self.unvalued_holdings:
            texts.append(
                f"What the unexplained part of {', '.join(sorted(self.unvalued_holdings))} cost is not known, "
                "so it is not counted."
            )
        return texts

    def payload(self) -> Dict[str, Any]:
        """The `money` block of `GET /portfolio/kpis` and `GET /portfolio/money` (Decimals intact)."""
        flow, profit, reasons = self.flow, self.profit, self.reasons()
        return {
            "invested_usd": self.invested,
            "invested_parts": {
                "p2p_usd": flow.p2p_in,
                "other_wallets_usd": flow.wallets_in,
                "opening_balances_usd": flow.opening_in,
                "exchange_fiat_usd": flow.fiat_in,
                "estimated_usd": self.estimated_in,
            },
            "taken_out_usd": self.taken_out,
            "taken_out_parts": {
                "p2p_usd": flow.p2p_out,
                "other_wallets_usd": flow.wallets_out,
                "estimated_usd": self.estimated_out,
            },
            "portfolio_value_usd": self.portfolio_value,
            "profit_usd": profit,
            "profit_percent": percent(profit, self.invested) if profit is not None else None,
            "note": self.note,
            "p2p": _p2p_by_currency(flow.p2p),
            "p2p_orders_without_fiat_amount": flow.p2p_without_fiat,
            "transfers_without_usd_value": flow.transfers_without_usd_value,
            "history_incomplete": bool(reasons),
            "reasons": reasons,
            "missing_cash": [
                {"asset": symbol, "amount": amount} for symbol, amount in sorted(self.missing_cash.items())
            ],
        }


def _quantity(quantity: Decimal, symbol: str) -> str:
    text = format_decimal(quantity)
    return f"{text.rstrip('0').rstrip('.') if '.' in text else text} {symbol}"


def _p2p_by_currency(rows: Mapping) -> List[Dict[str, Any]]:
    """P2P orders per fiat currency and asset, in the fiat that changed hands."""
    currencies: Dict[str, Dict[str, Any]] = {}
    for (fiat, asset), (bought, paid, sold, received) in sorted(rows.items()):
        currency = currencies.setdefault(
            fiat, {"fiat_currency": fiat, "paid": ZERO, "received": ZERO, "assets": []}
        )
        currency["paid"] += paid
        currency["received"] += received
        currency["assets"].append({
            "asset": asset,
            "bought": bought,
            "paid": paid,
            "average_buy_rate": paid / bought if bought > 0 else None,
            "sold": sold,
            "received": received,
            "average_sell_rate": received / sold if sold > 0 else None,
        })
    return list(currencies.values())


def summarize_money(
    flow: MoneyFlow, positions: Iterable[Any], totals: Any,
    costed: Callable[[], Dict[str, Tuple[Decimal, Decimal]]],
) -> MoneySummary:
    """`flow` against the account's holdings (`valuation.Position`, `PortfolioTotals`).

    `costed` gives {symbol: (quantity, USD cost)} the replay ends with
    (`valuation.replayed_costed`); asked only when something is no longer held."""
    money = MoneySummary(
        flow=flow, portfolio_value=totals.total_value, unpriced_assets=list(totals.unpriced_assets),
        missing_cash=dict(flow.missing_cash),
        estimated_in=flow.coins_in + sum(flow.missing_cash.values(), ZERO),
    )
    open_positions = {p.symbol: p for p in positions if p.is_open}
    for symbol in sorted(open_positions.keys() | flow.balances.keys()):
        position = open_positions.get(symbol)
        held = position.quantity if position is not None else ZERO
        recorded = flow.balances.get(symbol, ZERO)
        is_cash = symbol in USD_QUOTE_ASSETS
        if not history_covers(held, recorded):
            beyond = money.held_beyond[symbol] = held - recorded
            if is_cash:
                money.missing_cash[symbol] = money.missing_cash.get(symbol, ZERO) + beyond
                money.estimated_in += beyond
            elif position.cost_basis > 0:
                money.estimated_in += position.cost_basis * beyond / held
            else:
                money.unvalued_holdings.add(symbol)
        elif not history_covers(recorded, held):
            gone = money.no_longer_held[symbol] = recorded - held
            if is_cash:
                money.estimated_out += gone
                continue
            quantity, cost = costed().get(symbol, (ZERO, ZERO))
            known = min(gone, quantity)
            if known > 0:
                money.estimated_out += cost * known / quantity
            if known < gone:
                money.unvalued_holdings.add(symbol)
    money.swapped = min(money.estimated_in, money.estimated_out)
    money.estimated_in -= money.swapped
    money.estimated_out -= money.swapped
    return money
