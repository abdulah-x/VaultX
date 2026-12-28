"""
The one way ticks are written into the `price_history` hypertable.

Every writer (the stream writer, backfill_price_history.py) goes through
`insert_ticks`, which checks that a batch stored as many rows as it carried.
On the schema as it is, a short count only ever means that some ticks were
stored before (a redelivered batch). The check is here because of what was
measured when dropping `price_history.id` was tried (revision b5c6d7e8f9a0
keeps the column for this reason):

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
sent, the table is asked which of them it does not have. Normally that is none
and the batch is done, two statements in all. Rows the statement dropped are
sent again as one statement, which cannot run into the fault: none of them is
stored, so there is no row for it to stop at. Only if rows are still missing
after a few rounds (another writer storing the same ticks at the same moment)
is each sent on its own, which is correct whatever the cause.

Not by halving the batch: a short count does not say which rows were stored,
and with the first statement's rows in the table every half comes back short
as well, all the way down to single rows.
"""
from typing import Dict, List

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from database.models import PriceHistory

# Whole-batch attempts before the remaining rows are sent one by one.
_BATCH_ROUNDS = 3

# The positions (from 1) of the given ticks that are not stored: one index probe
# per tick, so the cost follows the size of the batch and not the span of time it
# covers. LIMIT 1 keeps it a probe; without it the planner may read every row
# between the oldest and the newest tick, up to the whole open chunk.
_NOT_STORED_SQL = text(
    """
    SELECT tick.position
    FROM unnest(CAST(:asset_ids AS integer[]), CAST(:timestamps AS timestamptz[]))
         WITH ORDINALITY AS tick(asset_id, at, position)
    LEFT JOIN LATERAL (
        SELECT true AS found FROM price_history p
        WHERE p.asset_id = tick.asset_id AND p."timestamp" = tick.at
        LIMIT 1
    ) AS stored ON true
    WHERE stored.found IS NULL
    ORDER BY tick.position
    """
)


def _not_stored(db: Session, rows: List[Dict]) -> List[Dict]:
    positions = db.execute(_NOT_STORED_SQL, {
        "asset_ids": [row["asset_id"] for row in rows],
        "timestamps": [row["timestamp"] for row in rows],
    }).scalars()
    return [rows[position - 1] for position in positions]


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
    remaining = list(unique.values())

    # ON CONFLICT DO NOTHING against uq_price_history_asset_timestamp.
    insert = pg_insert(PriceHistory).on_conflict_do_nothing(index_elements=["asset_id", "timestamp"])
    stored = 0
    for _ in range(_BATCH_ROUNDS):
        new = db.execute(insert.values(remaining)).rowcount
        stored += new
        if new == len(remaining):
            return stored
        # Some rows were already there, or the statement stopped early (see
        # the module docstring).
        remaining = _not_stored(db, remaining)
        if not remaining:
            return stored

    for row in remaining:
        stored += db.execute(insert.values(row)).rowcount
    return stored
