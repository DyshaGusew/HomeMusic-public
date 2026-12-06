"""Keep the reason behind a probable import match."""

import sqlalchemy as sa
from alembic import op

revision = "8e3c2b61a9d4"
down_revision = "72b1c4d9e6a0"
branch_labels = depends_on = None


def upgrade() -> None:
    op.add_column("source_map", sa.Column("match_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("source_map", "match_reason")
