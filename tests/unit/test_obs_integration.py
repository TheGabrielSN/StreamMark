"""Tests for the managed OBS WebSocket adapter."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

import pytest

from streammark.core.config import ObsSettings
from streammark.domain import (
    ObsBackoffError,
    ObsConnectionState,
    ObsProtocolError,
    ObsStreamStateEvent,
    ObsUnavailableError,
)
from streammark.integrations.obs import (
    ObsConnectionManager,
    ObsStreamEventListener,
    _EventClient,
    _RequestClient,
)


@dataclass
class FakeResponse:
    output_active: bool = True
    output_duration: int | float = 1_395_000
    output_timecode: str = "00:23:15.000"
    output_reconnecting: bool = False


class FakeClient:
    def __init__(self, *results: FakeResponse | BaseException) -> None:
        self.results = list(results)
        self.disconnect_calls = 0

    def get_stream_status(self) -> FakeResponse:
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def disconnect(self) -> None:
        self.disconnect_calls += 1


class FakeMonotonicClock:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def assert_state(manager: ObsConnectionManager, expected: ObsConnectionState) -> None:
    assert manager.state is expected


def assert_running(listener: ObsStreamEventListener, expected: bool) -> None:
    assert listener.running is expected


@dataclass
class FakeStateEvent:
    output_active: bool = True
    output_state: str = "OBS_WEBSOCKET_OUTPUT_STARTED"


class FakeCallbackRegistry:
    def __init__(self) -> None:
        self.callback: Callable[[object], None] | None = None

    def register(self, callback: Callable[[object], None]) -> None:
        self.callback = callback


class FakeEventClient:
    def __init__(self) -> None:
        self.callback = FakeCallbackRegistry()
        self.disconnect_calls = 0

    def disconnect(self) -> None:
        self.disconnect_calls += 1


def test_adapter_maps_snake_case_fields_and_reuses_connection() -> None:
    client = FakeClient(FakeResponse(), FakeResponse(output_duration=1_396_000.0))
    factory_calls: list[tuple[str, int, str, float]] = []

    def factory(host: str, port: int, password: str, timeout: float) -> _RequestClient:
        factory_calls.append((host, port, password, timeout))
        return cast(_RequestClient, client)

    sampled_at = datetime(2026, 7, 29, 22, 23, 15, tzinfo=UTC)
    manager = ObsConnectionManager(
        ObsSettings(),
        "secret",
        client_factory=factory,
        utc_clock=lambda: sampled_at,
    )

    first = manager.get_stream_status()
    second = manager.get_stream_status()

    assert first.output_active is True
    assert first.output_duration_ms == 1_395_000
    assert first.output_timecode == "00:23:15.000"
    assert first.sampled_at == sampled_at
    assert second.output_duration_ms == 1_396_000
    assert factory_calls == [("127.0.0.1", 4455, "secret", 3.0)]
    assert_state(manager, ObsConnectionState.CONNECTED)

    manager.close()
    manager.close()
    assert client.disconnect_calls == 1
    assert_state(manager, ObsConnectionState.DISCONNECTED)


def test_request_failure_disconnects_and_obeys_backoff_before_reconnecting() -> None:
    failing_client = FakeClient(OSError("connection lost"))
    recovered_client = FakeClient(FakeResponse(output_duration=10))
    clients = iter([failing_client, recovered_client])
    clock = FakeMonotonicClock()

    def factory(host: str, port: int, password: str, timeout: float) -> _RequestClient:
        del host, port, password, timeout
        return cast(_RequestClient, next(clients))

    manager = ObsConnectionManager(
        ObsSettings(initial_backoff_seconds=2, max_backoff_seconds=8),
        "secret",
        client_factory=factory,
        monotonic_clock=clock,
    )

    with pytest.raises(ObsUnavailableError, match="unavailable"):
        manager.get_stream_status()

    assert_state(manager, ObsConnectionState.BACKOFF)
    assert manager.retry_after_seconds == 2
    assert failing_client.disconnect_calls == 1
    with pytest.raises(ObsBackoffError) as backoff:
        manager.get_stream_status()
    assert backoff.value.retry_after_seconds == 2

    clock.advance(2)
    assert manager.get_stream_status().output_duration_ms == 10
    assert_state(manager, ObsConnectionState.CONNECTED)
    assert manager.retry_after_seconds == 0


def test_connection_failures_use_bounded_exponential_backoff() -> None:
    clock = FakeMonotonicClock()
    attempts = 0

    def factory(host: str, port: int, password: str, timeout: float) -> _RequestClient:
        nonlocal attempts
        del host, port, password, timeout
        attempts += 1
        raise OSError("OBS offline")

    manager = ObsConnectionManager(
        ObsSettings(initial_backoff_seconds=2, max_backoff_seconds=3),
        "secret",
        client_factory=factory,
        monotonic_clock=clock,
    )

    with pytest.raises(ObsUnavailableError):
        manager.get_stream_status()
    assert manager.retry_after_seconds == 2

    clock.advance(2)
    with pytest.raises(ObsUnavailableError):
        manager.get_stream_status()
    assert manager.retry_after_seconds == 3
    assert attempts == 2


def test_sdk_info_logs_cannot_expose_password(caplog: pytest.LogCaptureFixture) -> None:
    logging.getLogger("obsws_python").setLevel(logging.NOTSET)
    caplog.set_level(logging.INFO)
    client = FakeClient(FakeResponse())

    def factory(host: str, port: int, password: str, timeout: float) -> _RequestClient:
        del host, port, timeout
        logging.getLogger("obsws_python.baseclient").info("password=%s", password)
        return cast(_RequestClient, client)

    manager = ObsConnectionManager(
        ObsSettings(),
        "super-secret",
        client_factory=factory,
    )

    manager.get_stream_status()

    assert "super-secret" not in caplog.text


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (FakeResponse(output_duration=-1), "Invalid GetStreamStatus"),
        (FakeResponse(output_duration=1.5), "Invalid GetStreamStatus"),
        (FakeResponse(output_active=cast(bool, 1)), "Invalid GetStreamStatus"),
    ],
)
def test_invalid_protocol_response_is_rejected(
    response: FakeResponse,
    message: str,
) -> None:
    client = FakeClient(response)

    def factory(host: str, port: int, password: str, timeout: float) -> _RequestClient:
        del host, port, password, timeout
        return cast(_RequestClient, client)

    manager = ObsConnectionManager(
        ObsSettings(),
        "secret",
        client_factory=factory,
    )

    with pytest.raises(ObsProtocolError, match=message):
        manager.get_stream_status()

    assert client.disconnect_calls == 1
    assert_state(manager, ObsConnectionState.DISCONNECTED)


def test_event_listener_subscribes_with_sdk_callback_name_and_closes() -> None:
    client = FakeEventClient()
    events: list[ObsStreamStateEvent] = []
    factory_calls = 0
    received_at = datetime(2026, 7, 29, 22, 30, tzinfo=UTC)

    def factory(host: str, port: int, password: str, timeout: float) -> _EventClient:
        nonlocal factory_calls
        del host, port, password, timeout
        factory_calls += 1
        return cast(_EventClient, client)

    listener = ObsStreamEventListener(
        ObsSettings(),
        "secret",
        client_factory=factory,
        utc_clock=lambda: received_at,
    )
    listener.start(events.append)
    listener.start(events.append)

    callback = client.callback.callback
    assert callback == listener.on_stream_state_changed
    assert callback is not None
    callback(FakeStateEvent())

    assert_running(listener, True)
    assert factory_calls == 1
    assert events == [
        ObsStreamStateEvent(
            output_active=True,
            output_state="OBS_WEBSOCKET_OUTPUT_STARTED",
            received_at=received_at,
        )
    ]

    listener.close()
    listener.close()
    assert_running(listener, False)
    assert client.disconnect_calls == 1


def test_event_listener_ignores_invalid_event_and_translates_connection_failure() -> None:
    client = FakeEventClient()
    events: list[ObsStreamStateEvent] = []

    def working_factory(host: str, port: int, password: str, timeout: float) -> _EventClient:
        del host, port, password, timeout
        return cast(_EventClient, client)

    listener = ObsStreamEventListener(
        ObsSettings(),
        "secret",
        client_factory=working_factory,
    )
    listener.start(events.append)
    callback = client.callback.callback
    assert callback is not None
    callback(object())
    assert events == []
    listener.close()

    def failing_factory(host: str, port: int, password: str, timeout: float) -> _EventClient:
        del host, port, password, timeout
        raise OSError("OBS offline")

    unavailable_listener = ObsStreamEventListener(
        ObsSettings(),
        "secret",
        client_factory=failing_factory,
    )
    with pytest.raises(ObsUnavailableError, match="subscribe"):
        unavailable_listener.start(events.append)
