"""
The one way ticks are written into the `price_history` hypertable.

Every writer (the stream writer, backfill_price_history.py) goes through
`insert_ticks`, which checks that a batch stored as many rows as it carried.
On the schema as it is, that check never finds anything. It is here because
of what was measured when dropping `price_history.id` was tried (revision
b5c6d7e8f9a0 keeps the column for this reason):

With a single unique index on the table that the compression settings cover
(segmentby asset_id, orderby timestamp), TimescaleDB 2.17.2 ends a multi-row
`INSERT ... ON CONFLICT DO NOTHING` at the first row that is already stored in
a COMPRESSED chunk. The rows after it in the same statement are not stored and
nothing is raised; the statement just reports fewer rows. Reproduced with
VALUES and with INSERT ... SELECT. A statement that carries a single row is
correct, and so is a conflict with a row that is not compressed (the usual
redelivery of a recent tick).

`price_history` has two unique indexes, the primary key (id, timestamp) and
uq_price_history_asset_timestamp, and with two TimescaleDB takes a slower path
that does not have the fault: the same statement stores every row. Should the
indexes ever change (the id dropped after all, the primary key moved to
(asset_id, timestamp)), the writers would otherwise start losing ticks without
any error.

So a batch goes in as one statement, and when that stored fewer rows than were
sent, every row is sent again on its own. Normally every row is new and the
second pass never runs; it costs something only for a redelivered batch, and
then nothing but time.
"""
from typing import Dict, List

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from database.models import PriceHistory


def insert_ticks(db: Session, rows: List[Dict]) -> int:
    """Store ticks; one that is already stored is left untouched.

    `rows` are dicts with `asset_id`, `price_usd` and `timestamp` (all with
    the same keys). Returns the number of rows that were new. Runs in the
    caller's transaction and does not commit.
    """
    # Twice the same (asset, timestamp) in one batch: the first one wins, as
    # it would inside a single INSERT. Done here so that a batch of new ticks
    # always stores exactly as many rows as it sends.
    unique: Dict[tuple, Dict] = {}
    for row in rows:
        unique.setdefault((row["asset_id"], row["timestamp"]), row)
    if not unique:
        return 0
    batch = list(unique.values())

    # ON CONFLICT DO NOTHING against uq_price_history_asset_timestamp.
    insert = pg_insert(PriceHistory).on_conflict_do_nothing(index_elements=["asset_id", "timestamp"])
    stored = db.execute(insert.values(batch)).rowcount
    if stored == len(batch):
        return stored

    # Some rows were already there, or the statement stopped early (see the
    # module docstring). One statement per row is correct in both cases, and
    # repeating a row that did get stored is a no-op.
    for row in batch:
        stored += db.execute(insert.values(row)).rowcount
    return stored
