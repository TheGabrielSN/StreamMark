"""Tests for debounce, queue pressure, worker feedback, and shutdown."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from typing import cast
from uuid import uuid4

from streammark.core.config import CaptureSettings
from streammark.domain import (
    CaptureRequest,
    CaptureResult,
    CaptureStatus,
    SubmissionStatus,
)
from streammark.services.capture import CaptureService
from streammark.services.capture_pipeline import CapturePipeline


class FakeCaptureService:
    def __init__(
        self,
        operation: Callable[[CaptureRequest], CaptureResult],
    ) -> None:
        self.operation = operation
        self.requests: list[CaptureRequest] = []

    def capture(self, request: CaptureRequest) -> CaptureResult:
        self.requests.append(request)
        return self.operation(request)


class SequenceClock:
    def __init__(self, *values: int) -> None:
        self.values = iter(values)

    def __call__(self) -> int:
        return next(self.values)


def _saved(request: CaptureRequest) -> CaptureResult:
    return CaptureResult(
        CaptureStatus.SAVED,
        request,
        marker_id=uuid4(),
        stream_id=uuid4(),
    )


def test_pipeline_reports_stopped_and_debounces_without_processing_callback() -> None:
    results: list[CaptureResult] = []
    service = FakeCaptureService(_saved)
    clock = SequenceClock(0, 100_000_000, 400_000_000, 800_000_000)
    pipeline = CapturePipeline(
        cast(CaptureService, service),
        CaptureSettings(debounce_ms=500, queue_capacity=4),
        results.append,
        utc_clock=lambda: datetime(2026, 7, 29, 22, tzinfo=UTC),
        monotonic_clock_ns=clock,
    )

    before_start = pipeline.submit()
    pipeline.start()
    first = pipeline.submit()
    debounced = pipeline.submit()
    pipeline.stop()
    after_stop = pipeline.submit()

    assert before_start.status is SubmissionStatus.STOPPED
    assert first.status is SubmissionStatus.QUEUED
    assert debounced.status is SubmissionStatus.DEBOUNCED
    assert after_stop.status is SubmissionStatus.STOPPED
    assert service.requests == [first.request]
    assert len(results) == 1
    assert results[0].status is CaptureStatus.SAVED


def test_bounded_queue_reports_full_and_feedback_waits_for_worker_completion() -> None:
    entered = Event()
    release = Event()
    results: list[CaptureResult] = []

    def blocking_capture(request: CaptureRequest) -> CaptureResult:
        entered.set()
        assert release.wait(timeout=2)
        return _saved(request)

    service = FakeCaptureService(blocking_capture)
    pipeline = CapturePipeline(
        cast(CaptureService, service),
        CaptureSettings(debounce_ms=0, queue_capacity=1),
        results.append,
        monotonic_clock_ns=SequenceClock(1, 2, 3),
    )
    pipeline.start()

    first = pipeline.submit()
    assert entered.wait(timeout=2)
    second = pipeline.submit()
    full = pipeline.submit()

    assert first.status is SubmissionStatus.QUEUED
    assert second.status is SubmissionStatus.QUEUED
    assert full.status is SubmissionStatus.QUEUE_FULL
    assert results == []

    release.set()
    pipeline.stop()

    assert [result.status for result in results] == [CaptureStatus.SAVED, CaptureStatus.SAVED]
    assert pipeline.pending_count == 0
    assert pipeline.running is False


def test_worker_converts_unexpected_failure_and_continues_draining() -> None:
    calls = 0
    results: list[CaptureResult] = []

    def sometimes_fails(request: CaptureRequest) -> CaptureResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("unexpected")
        return _saved(request)

    pipeline = CapturePipeline(
        cast(CaptureService, FakeCaptureService(sometimes_fails)),
        CaptureSettings(debounce_ms=0, queue_capacity=2),
        results.append,
        monotonic_clock_ns=SequenceClock(1, 2),
    )
    pipeline.start()
    pipeline.submit()
    pipeline.submit()
    pipeline.stop()

    assert [result.status for result in results] == [
        CaptureStatus.INTERNAL_ERROR,
        CaptureStatus.SAVED,
    ]


def test_concurrent_inputs_are_debounced_once_for_the_shared_window() -> None:
    results: list[CaptureResult] = []
    pipeline = CapturePipeline(
        FakeCaptureService(_saved),
        CaptureSettings(debounce_ms=500),
        results.append,
        monotonic_clock_ns=lambda: 1_000_000_000,
    )
    pipeline.start()
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            statuses = list(pool.map(lambda _: pipeline.submit().status, range(24)))
    finally:
        pipeline.stop()

    assert statuses.count(SubmissionStatus.QUEUED) == 1
    assert statuses.count(SubmissionStatus.DEBOUNCED) == 23
    assert [result.status for result in results] == [CaptureStatus.SAVED]
