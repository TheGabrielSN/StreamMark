"""Pure capture request and result types."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID

from streammark.domain.entities import GameSource


class SubmissionStatus(StrEnum):
    """Immediate result produced by the global-hotkey callback."""

    QUEUED = "queued"
    DEBOUNCED = "debounced"
    QUEUE_FULL = "queue_full"
    STOPPED = "stopped"


class CaptureStatus(StrEnum):
    """Final capture outcome produced by the worker."""

    SAVED = "saved"
    OBS_UNAVAILABLE = "obs_unavailable"
    NOT_STREAMING = "not_streaming"
    OBS_RECONNECTING = "obs_reconnecting"
    PERSISTENCE_FAILED = "persistence_failed"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True, slots=True)
class CaptureRequest:
    """Timing captured immediately when the user activates the hotkey."""

    created_at: datetime
    monotonic_ns: int

    def __post_init__(self) -> None:
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        if self.monotonic_ns < 0:
            raise ValueError("monotonic_ns must not be negative")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class CaptureSubmission:
    """Non-blocking queue submission result."""

    status: SubmissionStatus
    request: CaptureRequest


@dataclass(frozen=True, slots=True)
class GameContext:
    """Cached or manual game selection available at capture time."""

    game_id: UUID | None
    source: GameSource

    def __post_init__(self) -> None:
        if self.game_id is None and self.source is not GameSource.UNKNOWN:
            raise ValueError("a missing game must use the unknown source")
        if self.game_id is not None and self.source is GameSource.UNKNOWN:
            raise ValueError("a known game must identify its source")


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """Final result emitted after capture processing completes."""

    status: CaptureStatus
    request: CaptureRequest
    marker_id: UUID | None = None
    stream_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.status is CaptureStatus.SAVED:
            if self.marker_id is None or self.stream_id is None:
                raise ValueError("a saved capture requires marker and stream identifiers")
        elif self.marker_id is not None or self.stream_id is not None:
            raise ValueError("a failed capture must not expose persisted identifiers")
