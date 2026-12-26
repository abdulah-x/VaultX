"""
Background scheduling that runs outside the API process.

`auto_sync` is the per-user Binance auto-sync service (in the worker container,
with the price pipeline) and `throttle` its request-weight budget. `config`,
`locks`, `state` and `rules` are also imported by the API (`api/auto_sync.py`,
`api/binance_connect.py`), so they stay free of anything that only makes sense
inside the scheduler process.
"""
