"""Protocols used by application services."""

from collections.abc import Callable
from typing import Protocol

from streammark.domain.capture import GameContext
from streammark.domain.obs import ObsConnectionState, ObsStreamSnapshot, ObsStreamStateEvent


class ObsGateway(Protocol):
    """Synchronous OBS access intended to be called from a worker thread."""

    @property
    def state(self) -> ObsConnectionState:
        """Return the current managed connection state."""
        ...

    def get_stream_status(self) -> ObsStreamSnapshot:
        """Return one validated stream status sample."""
        ...

    def close(self) -> None:
        """Release the underlying connection."""
        ...


class ObsEventSource(Protocol):
    """Lifecycle for lightweight OBS stream-state events."""

    def start(self, on_change: Callable[[ObsStreamStateEvent], None]) -> None:
        """Start listening without performing work inside the callback."""
        ...

    def close(self) -> None:
        """Stop the OBS event thread and release its socket."""
        ...


class CurrentGameProvider(Protocol):
    """Return cached/manual game metadata without network access."""

    def current_game(self) -> GameContext:
        """Return the game context immediately available to capture."""
        ...
