"""Tests for the pynput global-hotkey lifecycle wrapper."""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from streammark.core.config import CaptureSettings
from streammark.domain import CaptureRequest, CaptureSubmission, SubmissionStatus
from streammark.integrations.hotkeys import (
    GlobalHotkeyListener,
    HotkeyRegistrationError,
    HotkeyShutdownError,
    _KeyboardListener,
)


class FakeKeyboardListener:
    def __init__(self, callback: Callable[[], None], *, stops: bool = True) -> None:
        self.callback = callback
        self.stops = stops
        self.alive = False
        self.start_calls = 0
        self.wait_calls = 0
        self.stop_calls = 0

    def start(self) -> None:
        self.start_calls += 1
        self.alive = True

    def wait(self) -> None:
        self.wait_calls += 1

    def stop(self) -> None:
        self.stop_calls += 1
        if self.stops:
            self.alive = False

    def join(self, timeout: float | None = None) -> None:
        del timeout

    def is_alive(self) -> bool:
        return self.alive


def _submission() -> CaptureSubmission:
    return CaptureSubmission(
        SubmissionStatus.QUEUED,
        CaptureRequest(datetime(2026, 7, 29, 22, tzinfo=UTC), 1),
    )


def test_hotkey_listener_forwards_submission_and_restarts_with_new_listener() -> None:
    listeners: list[FakeKeyboardListener] = []
    submissions: list[CaptureSubmission] = []
    hotkeys: list[str] = []

    def factory(hotkey: str, callback: Callable[[], None]) -> _KeyboardListener:
        hotkeys.append(hotkey)
        listener = FakeKeyboardListener(callback)
        listeners.append(listener)
        return listener

    listener = GlobalHotkeyListener(
        CaptureSettings(),
        _submission,
        submissions.append,
        listener_factory=factory,
    )

    listener.start()
    listener.start()
    listeners[0].callback()
    listener.stop()
    listener.start()
    listener.stop()

    assert hotkeys == ["<f9>", "<f9>"]
    assert len(listeners) == 2
    assert listeners[0].start_calls == 1
    assert listeners[0].wait_calls == 1
    assert submissions == [_submission()]


def test_hotkey_registration_and_shutdown_failures_are_explicit() -> None:
    def failing_factory(hotkey: str, callback: Callable[[], None]) -> _KeyboardListener:
        del hotkey, callback
        raise OSError("hook unavailable")

    failing_start = GlobalHotkeyListener(
        CaptureSettings(),
        _submission,
        lambda submission: None,
        listener_factory=failing_factory,
    )
    with pytest.raises(HotkeyRegistrationError):
        failing_start.start()

    stuck = FakeKeyboardListener(lambda: None, stops=False)
    failing_stop = GlobalHotkeyListener(
        CaptureSettings(shutdown_timeout_seconds=0.01),
        _submission,
        lambda submission: None,
        listener_factory=lambda hotkey, callback: stuck,
    )
    failing_stop.start()
    with pytest.raises(HotkeyShutdownError):
        failing_stop.stop()
