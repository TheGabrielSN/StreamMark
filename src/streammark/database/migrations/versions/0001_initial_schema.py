"""Create the initial games, streams, and markers schema."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the initial persistence schema."""
    op.create_table(
        "games",
        sa.Column("id", sa.Uuid(native_uuid=False), nullable=False),
        sa.Column("twitch_game_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("cover_url", sa.String(length=2048), nullable=True),
        sa.Column("created_at", sa.String(length=27), nullable=False),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_games_name_not_empty"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("twitch_game_id", name="uq_games_twitch_game_id"),
    )
    op.create_table(
        "streams",
        sa.Column("id", sa.Uuid(native_uuid=False), nullable=False),
        sa.Column("twitch_stream_id", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.String(length=27), nullable=False),
        sa.Column("ended_at", sa.String(length=27), nullable=True),
        sa.Column("vod_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_streams_end_not_before_start",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'ended')",
            name="ck_streams_status_known",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("twitch_stream_id", name="uq_streams_twitch_stream_id"),
    )
    op.create_table(
        "markers",
        sa.Column("id", sa.Uuid(native_uuid=False), nullable=False),
        sa.Column("stream_id", sa.Uuid(native_uuid=False), nullable=False),
        sa.Column("game_id", sa.Uuid(native_uuid=False), nullable=True),
        sa.Column("obs_duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(length=27), nullable=False),
        sa.Column("obs_sampled_at", sa.String(length=27), nullable=False),
        sa.Column("twitch_position_seconds", sa.Integer(), nullable=True),
        sa.Column("game_source", sa.String(length=32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "game_source IN ('twitch_cache', 'manual', 'unknown')",
            name="ck_markers_game_source_known",
        ),
        sa.CheckConstraint(
            "obs_duration_ms >= 0",
            name="ck_markers_duration_not_negative",
        ),
        sa.CheckConstraint(
            "twitch_position_seconds IS NULL OR twitch_position_seconds >= 0",
            name="ck_markers_twitch_position_not_negative",
        ),
        sa.ForeignKeyConstraint(["game_id"], ["games.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["stream_id"], ["streams.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_markers_game_created_at",
        "markers",
        ["game_id", "created_at"],
    )
    op.create_index(
        "ix_markers_stream_duration",
        "markers",
        ["stream_id", "obs_duration_ms"],
    )


def downgrade() -> None:
    """Remove the initial persistence schema."""
    op.drop_index("ix_markers_stream_duration", table_name="markers")
    op.drop_index("ix_markers_game_created_at", table_name="markers")
    op.drop_table("markers")
    op.drop_table("streams")
    op.drop_table("games")
