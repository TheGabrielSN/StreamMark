"""Global keyboard hotkey adapter backed by pynput."""

from collections.abc import Callable
from threading import RLock
from typing import Protocol, cast

from loguru import logger
from pynput import keyboard

from streammark.core.config import CaptureSettings
from streammark.domain import CaptureSubmission


class HotkeyRegistrationError(RuntimeError):
    """The configured global hotkey could not be registered."""


class HotkeyShutdownError(RuntimeError):
    """The pynput listener did not stop within the configured timeout."""


class _KeyboardListener(Protocol):
    def start(self) -> None: ...

    def wait(self) -> None: ...

    def stop(self) -> None: ...

    def join(self, timeout: float | None = None) -> None: ...

    def is_alive(self) -> bool: ...


ListenerFactory = Callable[[str, Callable[[], None]], _KeyboardListener]


def _default_listener_factory(hotkey: str, callback: Callable[[], None]) -> _KeyboardListener:
    return cast(_KeyboardListener, keyboard.GlobalHotKeys({hotkey: callback}))


class GlobalHotkeyListener:
    """Register a restartable global hotkey while keeping callbacks minimal."""

    def __init__(
        self,
        settings: CaptureSettings,
        submit_capture: Callable[[], CaptureSubmission],
        on_submission: Callable[[CaptureSubmission], None],
        *,
        listener_factory: ListenerFactory = _default_listener_factory,
    ) -> None:
        self._settings = settings
        self._submit_capture = submit_capture
        self._on_submission = on_submission
        self._listener_factory = listener_factory
        self._listener: _KeyboardListener | None = None
        self._lock = RLock()

    @property
    def running(self) -> bool:
        """Return whether a listener thread is alive."""
        with self._lock:
            return self._listener is not None and self._listener.is_alive()

    def start(self) -> None:
        """Create and start a new pynput listener instance."""
        with self._lock:
            if self._listener is not None and self._listener.is_alive():
                return
            try:
                listener = self._listener_factory(self._settings.hotkey, self._handle_hotkey)
                listener.start()
                listener.wait()
            except (OSError, RuntimeError, ValueError) as error:
                raise HotkeyRegistrationError(
                    f"Unable to register global hotkey {self._settings.hotkey!r}"
                ) from error
            self._listener = listener

    def stop(self) -> None:
        """Stop and join the current listener; stopped instances are not reused."""
        with self._lock:
            listener, self._listener = self._listener, None
        if listener is None:
            return
        listener.stop()
        listener.join(timeout=self._settings.shutdown_timeout_seconds)
        if listener.is_alive():
            raise HotkeyShutdownError("Global hotkey listener did not stop in time")

    def _handle_hotkey(self) -> None:
        try:
            submission = self._submit_capture()
            self._on_submission(submission)
        except Exception:
            logger.exception("Global hotkey callback failed")
