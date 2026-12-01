"""Add automatic Steam achievement persistence."""

import sqlalchemy as sa
from alembic import op

from streammark.database.types import UTCDateTime

revision = "0002_steam_achievements"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    uuid = sa.Uuid(native_uuid=False)
    op.add_column(
        "markers", sa.Column("origin", sa.String(32), server_default="manual", nullable=False)
    )
    op.create_table(
        "steam_game_mappings",
        sa.Column("game_id", uuid, sa.ForeignKey("games.id"), primary_key=True),
        sa.Column("app_id", sa.Integer, nullable=False),
    )
    op.create_table(
        "steam_sync_state",
        sa.Column("steam_id", sa.String(17), primary_key=True),
        sa.Column("app_id", sa.Integer, primary_key=True),
        sa.Column("snapshot", sa.Text, nullable=False),
        sa.Column("checked_at", UTCDateTime(), nullable=False),
    )
    op.create_table(
        "stream_timeline_samples",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "stream_id", uuid, sa.ForeignKey("streams.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("game_id", uuid, sa.ForeignKey("games.id"), nullable=False),
        sa.Column("segment", uuid, nullable=False),
        sa.Column("sampled_at", UTCDateTime(), nullable=False),
        sa.Column("duration_ms", sa.Integer, nullable=False),
        sa.Column("monotonic_ms", sa.Integer, nullable=False),
    )
    op.create_index(
        "ix_timeline_segment_sample", "stream_timeline_samples", ["segment", "sampled_at"]
    )
    op.create_table(
        "steam_achievement_events",
        sa.Column("steam_id", sa.String(17), primary_key=True),
        sa.Column("app_id", sa.Integer, primary_key=True),
        sa.Column("api_name", sa.String(255), primary_key=True),
        sa.Column("unlocked_at", UTCDateTime()),
        sa.Column("detected_at", UTCDateTime(), nullable=False),
        sa.Column("stream_id", uuid, sa.ForeignKey("streams.id", ondelete="SET NULL")),
        sa.Column("game_id", uuid, sa.ForeignKey("games.id"), nullable=False),
        sa.Column("marker_id", uuid, sa.ForeignKey("markers.id", ondelete="SET NULL")),
        sa.Column(
            "before_id",
            sa.Integer,
            sa.ForeignKey("stream_timeline_samples.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "after_id", sa.Integer, sa.ForeignKey("stream_timeline_samples.id", ondelete="SET NULL")
        ),
        sa.Column("estimated_ms", sa.Integer),
        sa.Column("status", sa.String(32), nullable=False),
    )
    op.create_index(
        "ix_steam_achievement_events_marker_id", "steam_achievement_events", ["marker_id"]
    )


def downgrade() -> None:
    op.drop_table("steam_achievement_events")
    op.drop_table("stream_timeline_samples")
    op.drop_table("steam_sync_state")
    op.drop_table("steam_game_mappings")
    op.drop_column("markers", "origin")
