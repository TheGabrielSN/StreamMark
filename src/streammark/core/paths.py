"""Resolve StreamMark data directories outside the installation tree."""

from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_cache_path, user_config_path, user_data_path, user_log_path


@dataclass(frozen=True, slots=True)
class AppPaths:
    """Persistent paths owned by the current operating-system user."""

    data_dir: Path
    config_dir: Path
    cache_dir: Path
    log_dir: Path

    @classmethod
    def for_current_user(cls) -> "AppPaths":
        """Build the default StreamMark paths without creating them."""
        return cls(
            data_dir=user_data_path("StreamMark", appauthor=False),
            config_dir=user_config_path("StreamMark", appauthor=False),
            cache_dir=user_cache_path("StreamMark", appauthor=False),
            log_dir=user_log_path("StreamMark", appauthor=False),
        )

    @property
    def database_path(self) -> Path:
        """Return the default SQLite database path."""
        return self.data_dir / "streammark.db"
