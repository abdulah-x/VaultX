"""vacuum settings for current_prices, planner statistics for assets and transfers

Revision ID: e8f9a0b1c2d3
Revises: d7e8f9a0b1c2
Create Date: 2026-12-28 15:00:00.000000

Storage settings and statistics only: no column, index or row changes, and
nothing here blocks a reader or a writer (SHARE UPDATE EXCLUSIVE locks).

current_prices
--------------
One row per priced asset (19 today), each updated up to once a second by the
price writer: nine updates a second altogether, measured over ten hours. At the
default thresholds (50 rows + 20 %) that is due for a vacuum and an analyze
every few seconds, so autovacuum did both on every pass, one every 10 s: 3,400
times in those ten hours, for a table of a few pages.

Those vacuums had next to nothing to do. No index column changes, so the
updates are heap-only (HOT), and the next statement that visits a page removes
the dead versions on it by itself. Measured on a server of its own with
autovacuum OFF: 57,000 updates of 19 rows left a heap of one or two pages and
indexes of the size they started with. What defeats that pruning is a transaction
that stays open meanwhile (a backup, a long import): the old versions must be
kept, the pages fill up, and updates move to new pages and add index entries.
That is when the table needs a vacuum, and what the settings wait for.

* fillfactor = 50. The writer updates every row in one statement, and what one
  statement leaves behind is only pruned by the next. With half of each page
  free there is room for a new version of every row on it, so an update stays
  on its page. Measured with 100 rows and 600 rounds of updates: at the
  default of 100, 1,046 updates moved to another page (which adds index
  entries that only a vacuum removes); at 50, two did. It applies to pages as
  they are written; the table is not rewritten.
* autovacuum_vacuum_threshold = 1000, scale factor 0. Pruned versions are taken
  off the dead-row count, so in normal running the count stays below a few
  hundred and never gets there; when pruning is held up, 1000 dead rows are
  about 90 kB, reached within two minutes, and the vacuum runs then. A fixed
  number, because 20 % of a table this small means nothing. The vacuum against
  transaction id wraparound does not depend on these settings.
* autovacuum_analyze_threshold = 20000, scale factor 0: about every half
  hour. All the planner needs to know is that the table is tiny; the prices
  themselves are never searched for.

assets, transfers
-----------------
Never analyzed: `assets` is loaded once with some 20 rows and then hardly
changes, so the default threshold of 50 changes is never reached, and until a
table is analyzed the planner works with a guess (it took `assets` for 210
rows). A threshold of 10 lets autoanalyze reach small tables, also in a fresh
install and in a restored backup. It only counts changes from now on that the
server still remembers, hence also one ANALYZE here for the rows already
there. ANALYZE, unlike VACUUM, may run inside a transaction; on tables of this
size it takes milliseconds, and on an empty one it does nothing harmful.

Downgrade: the settings go back to the server's defaults. Statistics stay;
they describe the data, not the schema.
"""
from alembic import op

# revision identifiers, used by Alembic.
revision = 'e8f9a0b1c2d3'
down_revision = 'd7e8f9a0b1c2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE current_prices SET ("
        "fillfactor = 50, "
        "autovacuum_vacuum_threshold = 1000, autovacuum_vacuum_scale_factor = 0, "
        "autovacuum_analyze_threshold = 20000, autovacuum_analyze_scale_factor = 0)"
    )
    for table in ("assets", "transfers"):
        op.execute(f"ALTER TABLE {table} SET (autovacuum_analyze_threshold = 10)")
        op.execute(f"ANALYZE {table}")


def downgrade() -> None:
    for table in ("transfers", "assets"):
        op.execute(f"ALTER TABLE {table} RESET (autovacuum_analyze_threshold)")
    op.execute(
        "ALTER TABLE current_prices RESET ("
        "fillfactor, "
        "autovacuum_vacuum_threshold, autovacuum_vacuum_scale_factor, "
        "autovacuum_analyze_threshold, autovacuum_analyze_scale_factor)"
    )
