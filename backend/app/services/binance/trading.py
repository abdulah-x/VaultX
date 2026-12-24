"""Trade-history reads on a caller-supplied client.

Blocking: call via run_sync.
"""
from decimal import Decimal
from typing import Any, Dict, List

from .client import utc_from_ms

MY_TRADES_PAGE_LIMIT = 1000


def fetch_my_trades(client, symbol: str, start_ms: int, end_ms: int,
                    page_limit: int = MY_TRADES_PAGE_LIMIT) -> List[Dict[str, Any]]:
    """Every account trade on `symbol` with start_ms <= time <= end_ms.

    myTrades rejects a startTime+endTime span over 24 hours and returns at most
    1000 rows per call, so a date range cannot be requested directly. The first
    page is anchored with startTime alone; the rest are paged by trade id
    (fromId cannot be combined with time filters), and rows are filtered by
    time here. Trade ids ascend with time within a symbol.
    """
    page = client.get_my_trades(symbol=symbol, startTime=start_ms, limit=page_limit)
    if not page:
        # Either nothing traded since start_ms, or the venue only looked at a
        # bounded window after startTime. The latest trade tells which.
        latest = client.get_my_trades(symbol=symbol, limit=1)
        if not latest or int(latest[-1]['time']) < start_ms:
            return []
        page = client.get_my_trades(symbol=symbol, fromId=0, limit=page_limit)

    trades: List[Dict[str, Any]] = []
    seen = set()
    while page:
        last_id = None
        past_end = False
        for trade in page:
            trade_id = int(trade['id'])
            last_id = trade_id if last_id is None else max(last_id, trade_id)
            trade_time = int(trade['time'])
            if trade_time > end_ms:
                past_end = True
                continue
            if trade_time < start_ms or trade_id in seen:
                continue
            seen.add(trade_id)
            trades.append(trade)
        if past_end or len(page) < page_limit:
            break
        page = client.get_my_trades(symbol=symbol, fromId=last_id + 1, limit=page_limit)

    trades.sort(key=lambda t: (int(t['time']), int(t['id'])))
    return trades


def format_trade(trade: Dict[str, Any], symbol: str) -> Dict[str, Any]:
    """One raw myTrades row in the shape of the Trade model's columns."""
    return {
        'binance_order_id': str(trade.get('orderId', '')),
        'binance_trade_id': str(trade['id']),
        'symbol': symbol,
        'side': 'BUY' if trade.get('isBuyer') else 'SELL',
        'quantity': Decimal(str(trade['qty'])),
        'price': Decimal(str(trade['price'])),
        'quote_quantity': Decimal(str(trade['quoteQty'])),
        'commission': Decimal(str(trade.get('commission') or '0')),
        'commission_asset': trade.get('commissionAsset') or None,
        'executed_at': utc_from_ms(trade['time']),
        'is_maker': trade.get('isMaker'),
    }
