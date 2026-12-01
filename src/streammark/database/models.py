"""SQLAlchemy mappings for the StreamMark database schema."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from streammark.database.types import UTCDateTime


class Base(DeclarativeBase):
    """Declarative base shared by migration metadata and ORM models."""


class GameModel(Base):
    """Persistence model for a game."""

    __tablename__ = "games"
    __table_args__ = (CheckConstraint("length(trim(name)) > 0", name="ck_games_name_not_empty"),)

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True, native_uuid=False), primary_key=True)
    twitch_game_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    cover_url: Mapped[str | None] = mapped_column(String(2048))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())


class StreamModel(Base):
    """Persistence model for a local streaming session."""

    __tablename__ = "streams"
    __table_args__ = (
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_streams_end_not_before_start",
        ),
        CheckConstraint(
            "status IN ('active', 'ended')",
            name="ck_streams_status_known",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True, native_uuid=False), primary_key=True)
    twitch_stream_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    vod_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))


class MarkerModel(Base):
    """Persistence model for a captured moment."""

    __tablename__ = "markers"
    __table_args__ = (
        CheckConstraint("obs_duration_ms >= 0", name="ck_markers_duration_not_negative"),
        CheckConstraint(
            "twitch_position_seconds IS NULL OR twitch_position_seconds >= 0",
            name="ck_markers_twitch_position_not_negative",
        ),
        CheckConstraint(
            "game_source IN ('twitch_cache', 'manual', 'unknown')",
            name="ck_markers_game_source_known",
        ),
        Index("ix_markers_game_created_at", "game_id", "created_at"),
        Index("ix_markers_stream_duration", "stream_id", "obs_duration_ms"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True, native_uuid=False), primary_key=True)
    stream_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True, native_uuid=False),
        ForeignKey("streams.id", ondelete="RESTRICT"),
    )
    game_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True, native_uuid=False),
        ForeignKey("games.id", ondelete="RESTRICT"),
    )
    obs_duration_ms: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    obs_sampled_at: Mapped[datetime] = mapped_column(UTCDateTime())
    twitch_position_seconds: Mapped[int | None] = mapped_column()
    game_source: Mapped[str] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text())
    origin: Mapped[str] = mapped_column(String(32), server_default="manual")


class SteamGameMapping(Base):
    """A confirmed mapping from a StreamMark game to a Steam app."""

    __tablename__ = "steam_game_mappings"
    game_id: Mapped[UUID] = mapped_column(ForeignKey("games.id"), primary_key=True)
    app_id: Mapped[int] = mapped_column()


class SteamSyncState(Base):
    """Last complete snapshot for an account and application."""

    __tablename__ = "steam_sync_state"
    steam_id: Mapped[str] = mapped_column(String(17), primary_key=True)
    app_id: Mapped[int] = mapped_column(primary_key=True)
    snapshot: Mapped[str] = mapped_column(Text())
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())


class TimelineSample(Base):
    """Correlatable OBS sample with explicit discontinuity boundaries."""

    __tablename__ = "stream_timeline_samples"
    __table_args__ = (
        Index("ix_timeline_segment_sample", "segment", "sampled_at"),
        Index("ix_timeline_game_sample", "game_id", "sampled_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    stream_id: Mapped[UUID] = mapped_column(ForeignKey("streams.id", ondelete="CASCADE"))
    game_id: Mapped[UUID] = mapped_column(ForeignKey("games.id"))
    segment: Mapped[UUID] = mapped_column(Uuid(native_uuid=False))
    sampled_at: Mapped[datetime] = mapped_column(UTCDateTime())
    duration_ms: Mapped[int] = mapped_column()
    monotonic_ms: Mapped[int] = mapped_column()
    steam_id: Mapped[str | None] = mapped_column(String(17))
    steam_app_id: Mapped[int | None] = mapped_column()


class SteamAchievementEvent(Base):
    """One unlock per account/app/API name, retained if its marker is deleted."""

    __tablename__ = "steam_achievement_events"
    steam_id: Mapped[str] = mapped_column(String(17), primary_key=True)
    app_id: Mapped[int] = mapped_column(primary_key=True)
    api_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(255))
    unlocked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    detected_at: Mapped[datetime] = mapped_column(UTCDateTime())
    stream_id: Mapped[UUID | None] = mapped_column(ForeignKey("streams.id", ondelete="SET NULL"))
    game_id: Mapped[UUID] = mapped_column(ForeignKey("games.id"))
    marker_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("markers.id", ondelete="SET NULL"), index=True
    )
    before_id: Mapped[int | None] = mapped_column(
        ForeignKey("stream_timeline_samples.id", ondelete="SET NULL")
    )
    after_id: Mapped[int | None] = mapped_column(
        ForeignKey("stream_timeline_samples.id", ondelete="SET NULL")
    )
    estimated_ms: Mapped[int | None] = mapped_column()
    status: Mapped[str] = mapped_column(String(32))
