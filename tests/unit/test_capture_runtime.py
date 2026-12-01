"""Tests for ordered startup and shutdown of capture resources."""

from typing import cast

import pytest

from streammark.domain.contracts import ObsGateway
from streammark.integrations.hotkeys import GlobalHotkeyListener
from streammark.services.capture_pipeline import CapturePipeline
from streammark.services.runtime import CaptureRuntime


class FakePipeline:
    def __init__(self, events: list[str], *, stop_error: Exception | None = None) -> None:
        self.events = events
        self.stop_error = stop_error

    def start(self) -> None:
        self.events.append("pipeline.start")

    def stop(self) -> None:
        self.events.append("pipeline.stop")
        if self.stop_error is not None:
            raise self.stop_error


class FakeHotkey:
    def __init__(self, events: list[str], *, start_error: Exception | None = None) -> None:
        self.events = events
        self.start_error = start_error

    def start(self) -> None:
        self.events.append("hotkey.start")
        if self.start_error is not None:
            raise self.start_error

    def stop(self) -> None:
        self.events.append("hotkey.stop")


class FakeObs:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def close(self) -> None:
        self.events.append("obs.close")


def _runtime(
    events: list[str],
    *,
    pipeline: FakePipeline | None = None,
    hotkey: FakeHotkey | None = None,
) -> CaptureRuntime:
    return CaptureRuntime(
        cast(CapturePipeline, pipeline or FakePipeline(events)),
        cast(GlobalHotkeyListener, hotkey or FakeHotkey(events)),
        cast(ObsGateway, FakeObs(events)),
    )


def test_runtime_orders_start_and_graceful_shutdown() -> None:
    events: list[str] = []
    runtime = _runtime(events)

    runtime.start()
    runtime.stop()

    assert events == [
        "pipeline.start",
        "hotkey.start",
        "hotkey.stop",
        "pipeline.stop",
        "obs.close",
    ]


def test_runtime_cleans_up_when_hotkey_start_fails() -> None:
    events: list[str] = []
    runtime = _runtime(events, hotkey=FakeHotkey(events, start_error=RuntimeError("failed")))

    with pytest.raises(RuntimeError, match="failed"):
        runtime.start()

    assert events == ["pipeline.start", "hotkey.start", "pipeline.stop", "obs.close"]


def test_runtime_closes_obs_even_when_worker_shutdown_fails() -> None:
    events: list[str] = []
    runtime = _runtime(events, pipeline=FakePipeline(events, stop_error=RuntimeError("stuck")))

    with pytest.raises(RuntimeError, match="stuck"):
        runtime.stop()

    assert events == ["hotkey.stop", "pipeline.stop", "obs.close"]
