"""Account reads on a caller-supplied client.

These take the client per call (the calling user's own connection) and let
Binance errors propagate: an empty account and a failed request are different
outcomes and callers must be able to tell them apart.

Blocking: call via run_sync.
"""
from decimal import Decimal
from typing import Any, Dict, List


def get_account_info(client) -> Dict[str, Any]:
    """Account summary. Raises on any Binance/network error."""
    account = client.get_account()
    return {
        'account_type': account.get('accountType'),
        'can_trade': account.get('canTrade'),
        'can_deposit': account.get('canDeposit'),
        'update_time': account.get('updateTime'),
        'balances': account.get('balances', [])
    }


def get_balances(client) -> List[Dict[str, Any]]:
    """Non-zero balances. An empty list means the account really is empty."""
    balances = []
    for balance in get_account_info(client)['balances']:
        free = Decimal(balance['free'])
        locked = Decimal(balance['locked'])
        total = free + locked

        if total > 0:
            balances.append({
                'asset': balance['asset'],
                'free': free,
                'locked': locked,
                'total': total
            })

    return balances
