"""Record which Steam account and app were selected at each OBS sample."""

import sqlalchemy as sa
from alembic import op

revision = "0003_steam_timeline_identity"
down_revision = "0002_steam_achievements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stream_timeline_samples", sa.Column("steam_id", sa.String(17)))
    op.add_column("stream_timeline_samples", sa.Column("steam_app_id", sa.Integer))
    op.create_index("ix_timeline_game_sample", "stream_timeline_samples", ["game_id", "sampled_at"])


def downgrade() -> None:
    op.drop_index("ix_timeline_game_sample", table_name="stream_timeline_samples")
    op.drop_column("stream_timeline_samples", "steam_app_id")
    op.drop_column("stream_timeline_samples", "steam_id")
