"""Domain entities and invariants independent of persistence and UI libraries."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID


class StreamStatus(StrEnum):
    """Lifecycle state known for a local streaming session."""

    ACTIVE = "active"
    ENDED = "ended"


class GameSource(StrEnum):
    """Origin of the game associated with a marker."""

    TWITCH_CACHE = "twitch_cache"
    MANUAL = "manual"
    UNKNOWN = "unknown"


def _as_utc(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Game:
    """A game known locally, optionally reconciled with Twitch."""

    id: UUID
    name: str
    created_at: datetime
    twitch_game_id: str | None = None
    cover_url: str | None = None

    def __post_init__(self) -> None:
        name = self.name.strip()
        if not name:
            raise ValueError("name must not be empty")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "created_at", _as_utc(self.created_at, "created_at"))


@dataclass(frozen=True, slots=True)
class Stream:
    """A distinct local streaming session."""

    id: UUID
    started_at: datetime
    status: StreamStatus
    twitch_stream_id: str | None = None
    ended_at: datetime | None = None
    vod_id: str | None = None

    def __post_init__(self) -> None:
        started_at = _as_utc(self.started_at, "started_at")
        object.__setattr__(self, "started_at", started_at)
        if self.ended_at is not None:
            ended_at = _as_utc(self.ended_at, "ended_at")
            if ended_at < started_at:
                raise ValueError("ended_at must not be earlier than started_at")
            object.__setattr__(self, "ended_at", ended_at)


@dataclass(frozen=True, slots=True)
class Marker:
    """A moment sampled from an active OBS stream."""

    id: UUID
    stream_id: UUID
    obs_duration_ms: int
    created_at: datetime
    obs_sampled_at: datetime
    game_source: GameSource
    game_id: UUID | None = None
    twitch_position_seconds: int | None = None
    note: str | None = None
    origin: str = "manual"

    def __post_init__(self) -> None:
        if self.obs_duration_ms < 0:
            raise ValueError("obs_duration_ms must not be negative")
        if self.twitch_position_seconds is not None and self.twitch_position_seconds < 0:
            raise ValueError("twitch_position_seconds must not be negative")
        object.__setattr__(self, "created_at", _as_utc(self.created_at, "created_at"))
        object.__setattr__(
            self,
            "obs_sampled_at",
            _as_utc(self.obs_sampled_at, "obs_sampled_at"),
        )


@dataclass(frozen=True, slots=True)
class GameSummary:
    """Library statistics calculated from persisted markers."""

    game_id: UUID
    name: str
    cover_url: str | None
    marker_count: int
    last_marker_at: datetime | None
