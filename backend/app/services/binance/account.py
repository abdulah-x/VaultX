"""Account reads on a caller-supplied client.

These take the client per call (the calling user's own connection) and let
Binance errors propagate: an empty account and a failed request are different
outcomes and callers must be able to tell them apart.

Blocking: call via run_sync.
"""
from decimal import Decimal
from typing import Any, Dict, List, Tuple

from binance.exceptions import BinanceAPIException

# "Invalid API-key, IP, or permissions for action" and "not authorized".
_NOT_PERMITTED_CODES = (-2015, -1002)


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
    """Non-zero balances of the Spot wallet. An empty list means it really is empty."""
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


def get_wallet_balances(client, testnet: bool = False) -> Tuple[List[Dict[str, Any]], List[str]]:
    """(non-zero balances of the Spot and Funding wallets together, wallets that
    could not be read).

    Crypto bought on Binance P2P arrives in the Funding wallet, and moving it to
    Spot is neither a deposit nor a trade: a user's balance is both. Reading it
    is a POST on Binance's side, but changes nothing.

    Binance does not document whether a key with only "Enable Reading" may read
    the Funding wallet. When it says the key may not, the Spot balances are
    returned and "funding" is named as missing. Any other error is raised, as
    for Spot: leaving the wallet out for one run would look like a withdrawal.
    The testnet has no Funding wallet.
    """
    balances = {b['asset']: b for b in get_balances(client)}
    if testnet:
        return list(balances.values()), []
    try:
        funding = client.funding_wallet() or []
    except BinanceAPIException as e:
        if e.code in _NOT_PERMITTED_CODES:
            return list(balances.values()), ["funding"]
        raise
    for row in funding:
        free = Decimal(row['free'])
        # In a P2P sale that is under way, frozen, or on its way out: still the user's.
        locked = sum((Decimal(row.get(part) or 0) for part in ('locked', 'freeze', 'withdrawing')), Decimal(0))
        if free + locked <= 0:
            continue
        held = balances.setdefault(
            row['asset'], {'asset': row['asset'], 'free': Decimal(0), 'locked': Decimal(0), 'total': Decimal(0)}
        )
        held['free'] += free
        held['locked'] += locked
        held['total'] += free + locked
    return list(balances.values()), []
