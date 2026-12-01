"""Bounded capture queue and dedicated worker lifecycle."""

from collections.abc import Callable
from datetime import UTC, datetime
from queue import Empty, Full, Queue
from threading import Event, RLock, Thread
from time import monotonic_ns, perf_counter
from typing import Protocol

from loguru import logger

from streammark.core.config import CaptureSettings
from streammark.domain import (
    CaptureRequest,
    CaptureResult,
    CaptureStatus,
    CaptureSubmission,
    SubmissionStatus,
)


class CaptureProcessor(Protocol):
    def capture(self, request: CaptureRequest) -> CaptureResult: ...


class CaptureWorkerShutdownError(RuntimeError):
    """The worker did not drain and stop within the configured timeout."""


class CapturePipeline:
    """Accept hotkey events without blocking and process them on one worker."""

    def __init__(
        self,
        capture_service: CaptureProcessor,
        settings: CaptureSettings,
        on_result: Callable[[CaptureResult], None],
        *,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic_clock_ns: Callable[[], int] = monotonic_ns,
    ) -> None:
        self._capture_service = capture_service
        self._settings = settings
        self._on_result = on_result
        self._utc_clock = utc_clock
        self._monotonic_clock_ns = monotonic_clock_ns
        self._queue: Queue[CaptureRequest] = Queue(maxsize=settings.queue_capacity)
        self._stop_requested = Event()
        self._worker: Thread | None = None
        self._accepting = False
        self._last_accepted_ns: int | None = None
        self._lock = RLock()

    @property
    def running(self) -> bool:
        """Return whether the worker is alive and accepting events."""
        with self._lock:
            return bool(self._accepting and self._worker is not None and self._worker.is_alive())

    @property
    def pending_count(self) -> int:
        """Return an approximate count useful for UI state and tests."""
        return self._queue.qsize()

    def start(self) -> None:
        """Start a fresh worker if one is not already running."""
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_requested.clear()
            self._accepting = True
            self._last_accepted_ns = None
            self._worker = Thread(
                target=self._run,
                name="streammark-capture-worker",
                daemon=False,
            )
            self._worker.start()

    def submit(self) -> CaptureSubmission:
        """Capture clocks, debounce, and enqueue without waiting."""
        request = CaptureRequest(
            created_at=self._utc_clock(),
            monotonic_ns=self._monotonic_clock_ns(),
        )
        with self._lock:
            if not self._accepting:
                return CaptureSubmission(SubmissionStatus.STOPPED, request)

            debounce_ns = self._settings.debounce_ms * 1_000_000
            if (
                debounce_ns > 0
                and self._last_accepted_ns is not None
                and request.monotonic_ns - self._last_accepted_ns < debounce_ns
            ):
                return CaptureSubmission(SubmissionStatus.DEBOUNCED, request)

            try:
                self._queue.put_nowait(request)
            except Full:
                return CaptureSubmission(SubmissionStatus.QUEUE_FULL, request)

            self._last_accepted_ns = request.monotonic_ns
            return CaptureSubmission(SubmissionStatus.QUEUED, request)

    def stop(self) -> None:
        """Stop accepting, drain queued captures, and join the worker."""
        with self._lock:
            self._accepting = False
            self._stop_requested.set()
            worker = self._worker
        if worker is None:
            return
        worker.join(timeout=self._settings.shutdown_timeout_seconds)
        if worker.is_alive():
            raise CaptureWorkerShutdownError("Capture worker did not stop in time")
        with self._lock:
            if self._worker is worker:
                self._worker = None

    def _run(self) -> None:
        while not self._stop_requested.is_set() or not self._queue.empty():
            try:
                request = self._queue.get(timeout=self._settings.worker_poll_seconds)
            except Empty:
                continue

            try:
                started = perf_counter()
                try:
                    result = self._capture_service.capture(request)
                except Exception as error:
                    logger.error("Unexpected capture worker failure ({})", type(error).__name__)
                    result = CaptureResult(CaptureStatus.INTERNAL_ERROR, request)
                logger.debug(
                    "Capture completed status={} worker_ms={:.1f}",
                    result.status.value,
                    (perf_counter() - started) * 1000,
                )
                try:
                    self._on_result(result)
                except Exception:
                    logger.exception("Capture result callback failed")
            finally:
                self._queue.task_done()
