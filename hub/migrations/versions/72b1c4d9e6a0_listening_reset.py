"""Remember when each user cleared their listening history."""

import sqlalchemy as sa
from alembic import op

revision = "72b1c4d9e6a0"
down_revision = "3f7b1a8e2c60"
branch_labels = depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("listening_reset_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "listening_reset_at")
