"""what a transfer was, and the money paid for it

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-12-29 18:00:00.000000

`transfers` gets three columns:

* kind: 'transfer' (sent to or from another wallet: every row so far), 'p2p'
  (bought from or sold to a person on Binance P2P) or 'opening' (a balance the
  user already had when their recorded history starts);
* fiat_currency, fiat_amount: what was paid or received for a p2p row, such as
  28150 PKR. Both or neither.

The default is a constant, so adding the columns does not rewrite the table.
The checks read it once, which is short at the size of this table. The kind is
checked with OR, not IN: PostgreSQL spells an IN list differently after a dump
and restore, and a restored backup is only accepted when its constraints read
the same (services/backup_service.py).

Downgrade: the columns go, and with them the fiat amounts. The rows stay, as
ordinary deposits and withdrawals.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "f9a0b1c2d3e4"
down_revision = "e8f9a0b1c2d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transfers", sa.Column("kind", sa.String(20), nullable=False, server_default="transfer"))
    op.add_column("transfers", sa.Column("fiat_currency", sa.String(10), nullable=True))
    op.add_column("transfers", sa.Column("fiat_amount", sa.DECIMAL(24, 8), nullable=True))
    op.create_check_constraint(
        "ck_transfers_kind", "transfers", "kind = 'transfer' OR kind = 'p2p' OR kind = 'opening'"
    )
    op.create_check_constraint(
        "ck_transfers_fiat_pair", "transfers", "(fiat_currency IS NULL) = (fiat_amount IS NULL)"
    )


def downgrade() -> None:
    op.drop_constraint("ck_transfers_fiat_pair", "transfers", type_="check")
    op.drop_constraint("ck_transfers_kind", "transfers", type_="check")
    op.drop_column("transfers", "fiat_amount")
    op.drop_column("transfers", "fiat_currency")
    op.drop_column("transfers", "kind")
