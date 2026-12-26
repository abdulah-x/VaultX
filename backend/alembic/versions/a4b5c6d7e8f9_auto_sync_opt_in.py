"""automatic sync is opt-in

Revision ID: a4b5c6d7e8f9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-26 00:00:00.000000

`users.auto_sync_enabled` has defaulted to true since the baseline, from a time
when nothing acted on it. Now that a scheduler does, the column means "this
user asked for background syncing", so it starts false and a user turns it on
with PUT /api/sync/auto.

Every existing row is set to false: no release before this revision had a
scheduler or a way to choose the setting, so a true found here is the old
default, never a choice. The column also gets a server default, so a row
inserted outside the ORM is off as well.

The downgrade only removes the server default. It does not switch anyone back
on: by then a false may be a user's own choice.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'a4b5c6d7e8f9'
down_revision = 'f3a4b5c6d7e8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE users SET auto_sync_enabled = false WHERE auto_sync_enabled IS DISTINCT FROM false")
    op.alter_column(
        'users', 'auto_sync_enabled',
        existing_type=sa.Boolean(), existing_nullable=True, server_default=sa.false(),
    )


def downgrade() -> None:
    op.alter_column(
        'users', 'auto_sync_enabled',
        existing_type=sa.Boolean(), existing_nullable=True, server_default=None,
    )
