"""price_history.id never runs out: its sequence cycles

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-12-26 00:00:00.000000

`price_history.id` is a 32-bit serial left over from the baseline's
daily-snapshot table. Nothing reads it, but every tick takes a value from
`price_history_id_seq` (also a tick that ON CONFLICT then discards), and at
2^31 the sequence was exhausted: every insert failed and the price feed
stopped. At one tick per second per symbol that is 68 years for one symbol and
under three and a half for twenty.

Upgrade: the sequence gets CYCLE (and MAXVALUE 2147483647, which it already
has unless it pre-dates PostgreSQL 10), so after 2147483647 the next id is 1
again. A catalog change; no row or chunk is touched.

Why wrapping is safe: the primary key is (id, timestamp), so a reused id only
collides with a row that has the same id AND the same timestamp. The row that
last had the id was written 2^31 inserts earlier, and the retention policy
drops rows after 365 days. Should the two ever meet, the insert fails with a
unique violation on price_history_pkey; the stream writer does not acknowledge
that batch, and the retry draws new ids. Nothing is lost and nothing is stored
twice: duplicates are prevented by uq_price_history_asset_timestamp, not by
the id.

Why the column is kept instead of dropped. Dropping it was written and
measured first (it works, compressed chunks included, as a catalog change).
But `id` is what gives the table a second unique index, and without it
TimescaleDB 2.17.2 takes a different path for `INSERT ... ON CONFLICT DO
NOTHING` into compressed chunks, one that loses rows: a multi-row statement
ends at the first row that already exists in a compressed chunk and the rows
after it are dropped without an error. Five rows of which the second exists
in a compressed chunk, so four should be stored:

    this schema: PK (id, timestamp) + UNIQUE (asset_id, timestamp)   4
    id dropped, UNIQUE (asset_id, timestamp) only, VALUES            1
    the same with INSERT ... SELECT                                  1
    the same, one statement per row                                  4
    PRIMARY KEY (asset_id, timestamp) instead of the unique          1
    PRIMARY KEY (asset_id, timestamp) and the unique, both           4

A real primary key on (asset_id, timestamp) can also not be added while
compression is enabled ("operation not supported on hypertables that have
compression enabled"). Keeping the shape that is known to work and removing
only the limit is the smaller risk. The writers go through
data_pipeline/tick_store.py::insert_ticks all the same, which notices a batch
that stored fewer rows than it carried, in case the indexes ever change.

Downgrade: NO CYCLE, i.e. the sequence stops at its maximum again. Nothing
else in the chain is affected: c9d0e1f2a3b4 ... f3a4b5c6d7e8 and the downgrade
of a1c2b3d4e5f6 find `id`, its sequence and the primary key as before. The one
path that creates a new sequence is the downgrade of a1c2b3d4e5f6 (it drops
the hypertable and recreates the baseline table); upgrading again passes
through this revision after f3a4b5c6d7e8 has put the archived ticks back, so a
database at this revision or later always has CYCLE set.

Does nothing where `price_history` has no `id` column or the column has no
sequence of its own.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'b5c6d7e8f9a0'
down_revision = 'a4b5c6d7e8f9'
branch_labels = None
depends_on = None

# The column is INTEGER, whatever the sequence's own type is.
MAX_ID = 2147483647


def _id_sequence():
    """Schema-qualified name of the sequence that feeds price_history.id, or None."""
    bind = op.get_bind()
    has_column = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'price_history' AND column_name = 'id'"
        )
    ).first()
    if has_column is None:
        return None
    # Already quoted where it needs to be.
    return bind.execute(sa.text("SELECT pg_get_serial_sequence('price_history', 'id')")).scalar()


def upgrade() -> None:
    sequence = _id_sequence()
    if sequence is not None:
        op.execute(f"ALTER SEQUENCE {sequence} MAXVALUE {MAX_ID} CYCLE")


def downgrade() -> None:
    sequence = _id_sequence()
    if sequence is not None:
        op.execute(f"ALTER SEQUENCE {sequence} NO CYCLE")
