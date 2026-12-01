"""Managed adapter for OBS WebSocket 5.x through obsws-python."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from json import JSONDecodeError
from threading import RLock
from time import monotonic
from typing import Protocol, cast

import obsws_python as obs
from loguru import logger
from obsws_python.error import OBSSDKError
from websocket import WebSocketException

from streammark.core.config import ObsSettings
from streammark.domain import (
    ObsBackoffError,
    ObsConnectionState,
    ObsProtocolError,
    ObsStreamSnapshot,
    ObsStreamStateEvent,
    ObsUnavailableError,
)


class _StreamStatusResponse(Protocol):
    output_active: bool
    output_duration: int | float
    output_timecode: str
    output_reconnecting: bool


class _StreamStateChangedResponse(Protocol):
    output_active: bool
    output_state: str


class _RequestClient(Protocol):
    def get_stream_status(self) -> _StreamStatusResponse: ...

    def disconnect(self) -> None: ...


class _EventCallbackRegistry(Protocol):
    def register(self, callback: Callable[[object], None]) -> None: ...


class _EventClient(Protocol):
    callback: _EventCallbackRegistry

    def disconnect(self) -> None: ...


ClientFactory = Callable[[str, int, str, float], _RequestClient]
EventClientFactory = Callable[[str, int, str, float], _EventClient]


def _default_client_factory(
    host: str,
    port: int,
    password: str,
    timeout_seconds: float,
) -> _RequestClient:
    return cast(
        _RequestClient,
        obs.ReqClient(
            host=host,
            port=port,
            password=password,
            timeout=timeout_seconds,
        ),
    )


def _default_event_client_factory(
    host: str,
    port: int,
    password: str,
    timeout_seconds: float,
) -> _EventClient:
    return cast(
        _EventClient,
        obs.EventClient(
            host=host,
            port=port,
            password=password,
            timeout=timeout_seconds,
            subs=obs.Subs.OUTPUTS,
        ),
    )


def _secure_sdk_logging() -> None:
    # obsws-python 1.8.1 logs its connection repr, including the password, at INFO.
    logging.getLogger("obsws_python").setLevel(logging.WARNING)


class ObsConnectionManager:
    """Reuse an OBS request client and reconnect with bounded exponential backoff."""

    _CONNECTION_ERRORS = (
        OBSSDKError,
        OSError,
        JSONDecodeError,
        WebSocketException,
    )

    def __init__(
        self,
        settings: ObsSettings,
        password: str,
        *,
        client_factory: ClientFactory = _default_client_factory,
        monotonic_clock: Callable[[], float] = monotonic,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        _secure_sdk_logging()
        self._settings = settings
        self._password = password
        self._client_factory = client_factory
        self._monotonic_clock = monotonic_clock
        self._utc_clock = utc_clock
        self._client: _RequestClient | None = None
        self._state = ObsConnectionState.DISCONNECTED
        self._failure_count = 0
        self._retry_at = 0.0
        self._lock = RLock()

    @property
    def state(self) -> ObsConnectionState:
        """Return the current connection state without exposing credentials."""
        with self._lock:
            return self._state

    @property
    def retry_after_seconds(self) -> float:
        """Return the remaining backoff delay, or zero when retry is allowed."""
        with self._lock:
            return max(0.0, self._retry_at - self._monotonic_clock())

    def get_stream_status(self) -> ObsStreamSnapshot:
        """Read and validate ``GetStreamStatus`` using the managed connection."""
        with self._lock:
            self._raise_during_backoff()
            client = self._connect_if_needed()
            try:
                response = client.get_stream_status()
                snapshot = self._to_snapshot(response)
            except self._CONNECTION_ERRORS as error:
                self._register_failure(error)
                raise ObsUnavailableError("OBS stream status is unavailable") from error
            except (AttributeError, TypeError, ValueError) as error:
                self._disconnect_client()
                self._state = ObsConnectionState.DISCONNECTED
                raise ObsProtocolError("Invalid GetStreamStatus response") from error

            self._failure_count = 0
            self._retry_at = 0.0
            self._state = ObsConnectionState.CONNECTED
            return snapshot

    def close(self) -> None:
        """Disconnect safely and clear retry state."""
        with self._lock:
            self._disconnect_client()
            self._failure_count = 0
            self._retry_at = 0.0
            self._state = ObsConnectionState.DISCONNECTED

    def _raise_during_backoff(self) -> None:
        retry_after = self._retry_at - self._monotonic_clock()
        if self._state is ObsConnectionState.BACKOFF and retry_after > 0:
            raise ObsBackoffError(retry_after)

    def _connect_if_needed(self) -> _RequestClient:
        if self._client is not None:
            return self._client

        self._state = ObsConnectionState.CONNECTING
        try:
            self._client = self._client_factory(
                self._settings.host,
                self._settings.port,
                self._password,
                self._settings.timeout_seconds,
            )
        except self._CONNECTION_ERRORS as error:
            self._register_failure(error)
            raise ObsUnavailableError("Unable to connect to OBS") from error

        self._state = ObsConnectionState.CONNECTED
        logger.info(
            "Connected to OBS WebSocket at {host}:{port}",
            host=self._settings.host,
            port=self._settings.port,
        )
        return self._client

    def _register_failure(self, error: BaseException) -> None:
        self._disconnect_client()
        self._failure_count += 1
        delay = min(
            self._settings.initial_backoff_seconds * (2 ** (self._failure_count - 1)),
            self._settings.max_backoff_seconds,
        )
        self._retry_at = self._monotonic_clock() + delay
        self._state = ObsConnectionState.BACKOFF
        logger.warning(
            "OBS connection failed at {host}:{port}; retry in {delay:.1f}s ({error_type})",
            host=self._settings.host,
            port=self._settings.port,
            delay=delay,
            error_type=type(error).__name__,
        )

    def _disconnect_client(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            client.disconnect()
        except (OSError, WebSocketException):
            logger.debug("OBS socket was already disconnected")

    def _to_snapshot(self, response: _StreamStatusResponse) -> ObsStreamSnapshot:
        if type(response.output_active) is not bool:
            raise TypeError("output_active must be bool")
        if type(response.output_reconnecting) is not bool:
            raise TypeError("output_reconnecting must be bool")
        if not isinstance(response.output_timecode, str):
            raise TypeError("output_timecode must be str")
        duration = response.output_duration
        if isinstance(duration, bool) or not isinstance(duration, int | float):
            raise TypeError("output_duration must be numeric")
        if duration < 0 or not float(duration).is_integer():
            raise ValueError("output_duration must be a non-negative integer")
        return ObsStreamSnapshot(
            output_active=response.output_active,
            output_duration_ms=int(duration),
            output_timecode=response.output_timecode,
            output_reconnecting=response.output_reconnecting,
            sampled_at=self._utc_clock(),
        )


class ObsStreamEventListener:
    """Own the OBS event socket and emit lightweight stream-state changes.

    obsws-python runs callbacks on its internal event thread. Consumers must
    enqueue the event and return immediately; duration is sampled separately by
    ``ObsConnectionManager`` on a worker.
    """

    _CONNECTION_ERRORS = ObsConnectionManager._CONNECTION_ERRORS

    def __init__(
        self,
        settings: ObsSettings,
        password: str,
        *,
        client_factory: EventClientFactory = _default_event_client_factory,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        _secure_sdk_logging()
        self._settings = settings
        self._password = password
        self._client_factory = client_factory
        self._utc_clock = utc_clock
        self._client: _EventClient | None = None
        self._on_change: Callable[[ObsStreamStateEvent], None] | None = None
        self._lock = RLock()

    @property
    def running(self) -> bool:
        """Return whether an event client is currently owned by the listener."""
        with self._lock:
            return self._client is not None

    def start(self, on_change: Callable[[ObsStreamStateEvent], None]) -> None:
        """Connect and subscribe to ``StreamStateChanged`` events."""
        with self._lock:
            if self._client is not None:
                return
            try:
                client = self._client_factory(
                    self._settings.host,
                    self._settings.port,
                    self._password,
                    self._settings.timeout_seconds,
                )
            except self._CONNECTION_ERRORS as error:
                raise ObsUnavailableError("Unable to subscribe to OBS events") from error

            self._on_change = on_change
            client.callback.register(self.on_stream_state_changed)
            self._client = client

    def close(self) -> None:
        """Stop the SDK event thread and close its socket."""
        with self._lock:
            client, self._client = self._client, None
            self._on_change = None
        if client is None:
            return
        try:
            client.disconnect()
        except (OSError, WebSocketException):
            logger.debug("OBS event socket was already disconnected")

    def on_stream_state_changed(self, response: object) -> None:
        """Receive the SDK callback whose name is part of its dispatch contract."""
        try:
            typed_response = cast(_StreamStateChangedResponse, response)
            output_active = typed_response.output_active
            output_state = typed_response.output_state
            if type(output_active) is not bool or not isinstance(output_state, str):
                raise TypeError("invalid StreamStateChanged fields")
            event = ObsStreamStateEvent(
                output_active=output_active,
                output_state=output_state,
                received_at=self._utc_clock(),
            )
        except (AttributeError, TypeError, ValueError) as error:
            logger.warning(
                "Ignoring invalid OBS StreamStateChanged event ({error_type})",
                error_type=type(error).__name__,
            )
            return

        with self._lock:
            on_change = self._on_change
        if on_change is None:
            return
        try:
            on_change(event)
        except Exception:
            logger.exception("OBS stream-state callback failed")
