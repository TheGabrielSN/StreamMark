"""Lifecycle composition for the capture worker and global hotkey."""

from streammark.domain.contracts import ObsGateway
from streammark.integrations.hotkeys import GlobalHotkeyListener
from streammark.services.capture_pipeline import CapturePipeline


class CaptureRuntime:
    """Start and stop capture resources in dependency-safe order."""

    def __init__(
        self,
        pipeline: CapturePipeline,
        hotkey_listener: GlobalHotkeyListener,
        obs_gateway: ObsGateway,
    ) -> None:
        self._pipeline = pipeline
        self._hotkey_listener = hotkey_listener
        self._obs_gateway = obs_gateway

    def start(self) -> None:
        """Start the worker before accepting global hotkey events."""
        self._pipeline.start()
        try:
            self._hotkey_listener.start()
        except Exception:
            self._pipeline.stop()
            self._obs_gateway.close()
            raise

    def stop(self) -> None:
        """Stop input, drain work, and finally disconnect OBS."""
        try:
            self._hotkey_listener.stop()
        finally:
            try:
                self._pipeline.stop()
            finally:
                self._obs_gateway.close()
