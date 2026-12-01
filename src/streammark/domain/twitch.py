"""Pure Twitch authentication and Helix data types."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


class TwitchError(RuntimeError):
    """Base error for Twitch integration failures."""


class TwitchUnavailableError(TwitchError):
    """Twitch could not be reached or returned an unexpected response."""


class TwitchUnauthorizedError(TwitchError):
    """The access or refresh token is invalid."""


class TwitchAuthenticationRequiredError(TwitchError):
    """The user must authorize StreamMark again."""


class TwitchRateLimitedError(TwitchError):
    """Twitch rejected a request because its rate-limit bucket is empty."""

    def __init__(self, reset_at: datetime | None) -> None:
        self.reset_at = reset_at
        super().__init__("Twitch API rate limit exceeded")


class SecureStorageUnavailableError(TwitchError):
    """No secure operating-system credential backend is available."""


@dataclass(frozen=True, slots=True)
class TwitchToken:
    """Rotating OAuth token pair stored only in the system credential store."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    scopes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.access_token or not self.refresh_token:
            raise ValueError("access and refresh tokens must not be empty")


@dataclass(frozen=True, slots=True)
class DeviceAuthorization:
    """Device Code Grant information displayed to the user."""

    device_code: str = field(repr=False)
    user_code: str = field(repr=False)
    verification_uri: str
    expires_at: datetime
    interval_seconds: int

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        if self.interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        object.__setattr__(self, "expires_at", self.expires_at.astimezone(UTC))


class DeviceTokenStatus(StrEnum):
    """Result of one non-blocking Device Code token poll."""

    PENDING = "pending"
    SLOW_DOWN = "slow_down"
    GRANTED = "granted"
    DENIED = "denied"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class DeviceTokenResult:
    status: DeviceTokenStatus
    token: TwitchToken | None = None

    def __post_init__(self) -> None:
        if (self.status is DeviceTokenStatus.GRANTED) is (self.token is None):
            raise ValueError("only a granted result must contain a token")


@dataclass(frozen=True, slots=True)
class TokenValidation:
    client_id: str
    login: str | None
    user_id: str | None
    scopes: tuple[str, ...]
    expires_in: int


@dataclass(frozen=True, slots=True)
class TwitchStream:
    id: str
    user_id: str
    user_login: str
    game_id: str
    title: str
    started_at: datetime

    def __post_init__(self) -> None:
        if self.started_at.tzinfo is None or self.started_at.utcoffset() is None:
            raise ValueError("started_at must be timezone-aware")
        object.__setattr__(self, "started_at", self.started_at.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class TwitchGame:
    id: str
    name: str
    box_art_url: str
