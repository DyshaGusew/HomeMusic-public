"""Remove the derived full-text index for lyrics search."""

from alembic import op

revision = "509a4d175ecb"
down_revision = "2ab05e7c91d4"
branch_labels = depends_on = None


def upgrade():
    op.execute("DROP TRIGGER lyric_search_delete_track")
    op.execute("DROP TABLE lyric_search")


def downgrade():
    op.execute(
        "CREATE VIRTUAL TABLE lyric_search USING fts5("
        "body, source UNINDEXED, catalog UNINDEXED, tokenize='unicode61 remove_diacritics 2')"
    )
    op.execute(
        "CREATE TRIGGER lyric_search_delete_track AFTER DELETE ON tracks "
        "BEGIN DELETE FROM lyric_search WHERE rowid = OLD.id; END"
    )
