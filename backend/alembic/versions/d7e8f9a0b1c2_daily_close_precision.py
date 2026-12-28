"""daily close precision

Revision ID: d7e8f9a0b1c2
Revises: c6d7e8f9a0b1
Create Date: 2026-12-28 12:00:00.000000

One column of one table changes type; no other table is touched.

`historic_daily_closes.close_usd` goes from DECIMAL(20, 8) to NUMERIC(38, 18).

Why. A fiat currency Binance only quotes the dollar IN (USDTTRY, USDTIDRT) is
stored as 1 / close (services/binance/daily_closes.py). At 8 decimal places
the inverse of USDTIDRT at 16,000 is 0.00006250: four significant digits, so
a trade of 100,000,000 IDRT could be off by a dollar in 6,250 from rounding
alone, and a currency worth less than 0.000000005 USD had no close at all.

Why 38, 18. Eighteen places keep 14 significant digits of a currency worth
0.00006 USD and still 12 of one worth 0.000001 USD, which is the target (12).
Twenty integer digits are what the column had before (20, 8 has 12; no close
comes near either). 38 digits is also what a Decimal128 holds, should the
rows ever be exported. An unconstrained NUMERIC would work as well, but a
declared scale keeps `alembic check` able to compare the model with the
schema, and keeps what is stored independent of who wrote it. Every close
read from a direct market (BNBUSDT) has at most 8 places and is unchanged in
value; the readers hand those out at 8 places as before
(services/analytics/historic_prices.py::trim_close).

Existing rows. Widening changes no value: a row holds exactly what it held.
The inverted closes already stored were rounded to 8 places when they were
fetched, and the digits that were dropped cannot be recomputed here (the raw
candle is not stored). They are therefore MARKED, by appending "@8dp" to
their `source` ("binance:1/USDTTRY@8dp"): they go on pricing exactly as
before, and the next forced refresh of an account that needs those days
(POST /api/trades/historic-prices/refresh) fetches the candles again and
replaces them, which removes the mark. Closes read from a direct market are
not marked: they were never rounded.

The ALTER rewrites the table under an ACCESS EXCLUSIVE lock; the table holds
one row per asset per day, so that is milliseconds.

Downgrade: the marks are removed and the column goes back to DECIMAL(20, 8).
PostgreSQL rounds the stored values to 8 places (half away from zero, which
for these positive numbers is the half-up rounding the fetcher used), so an
inverted close ends as the value the old code would have stored. A close
that rounds to zero at 8 places (a currency worth under 0.000000005 USD)
could not have been stored by the old code and would be read by it as "no
price"; such rows are deleted first.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'd7e8f9a0b1c2'
down_revision = 'c6d7e8f9a0b1'
branch_labels = None
depends_on = None

# Must stay equal to services/binance/daily_closes.py::LOW_PRECISION_MARK.
MARK = '@8dp'


def upgrade() -> None:
    op.alter_column(
        'historic_daily_closes', 'close_usd',
        existing_type=sa.DECIMAL(20, 8), type_=sa.DECIMAL(38, 18), existing_nullable=False,
    )
    # Idempotent: a source that already carries the mark is left alone.
    op.execute(sa.text(
        "UPDATE historic_daily_closes SET source = source || :mark "
        "WHERE source LIKE 'binance:1/%' AND source NOT LIKE :marked"
    ).bindparams(mark=MARK, marked=f'%{MARK}'))


def downgrade() -> None:
    op.execute(sa.text(
        "UPDATE historic_daily_closes SET source = left(source, length(source) - :length) "
        "WHERE source LIKE :marked"
    ).bindparams(length=len(MARK), marked=f'%{MARK}'))
    op.execute("DELETE FROM historic_daily_closes WHERE round(close_usd, 8) <= 0")
    op.alter_column(
        'historic_daily_closes', 'close_usd',
        existing_type=sa.DECIMAL(38, 18), type_=sa.DECIMAL(20, 8), existing_nullable=False,
    )
