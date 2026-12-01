"""OBS contracts represented without depending on an OBS client library."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class ObsConnectionState(StrEnum):
    """Observable lifecycle of the managed OBS request connection."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    BACKOFF = "backoff"


class ObsUnavailableError(RuntimeError):
    """OBS could not be reached or the authenticated connection failed."""


class ObsBackoffError(ObsUnavailableError):
    """A request was rejected until the current retry delay expires."""

    def __init__(self, retry_after_seconds: float) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"OBS reconnect backoff active for {retry_after_seconds:.3f} seconds")


class ObsProtocolError(RuntimeError):
    """OBS returned fields with types or values outside the protocol contract."""


@dataclass(frozen=True, slots=True)
class ObsStreamSnapshot:
    """A validated sample returned by ``GetStreamStatus``."""

    output_active: bool
    output_duration_ms: int
    output_timecode: str
    output_reconnecting: bool
    sampled_at: datetime

    def __post_init__(self) -> None:
        if self.output_duration_ms < 0:
            raise ValueError("output_duration_ms must not be negative")
        if self.sampled_at.tzinfo is None or self.sampled_at.utcoffset() is None:
            raise ValueError("sampled_at must be timezone-aware")
        object.__setattr__(self, "sampled_at", self.sampled_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class ObsStreamStateEvent:
    """A lightweight ``StreamStateChanged`` event emitted by OBS."""

    output_active: bool
    output_state: str
    received_at: datetime

    def __post_init__(self) -> None:
        if self.received_at.tzinfo is None or self.received_at.utcoffset() is None:
            raise ValueError("received_at must be timezone-aware")
        object.__setattr__(self, "received_at", self.received_at.astimezone(UTC))
