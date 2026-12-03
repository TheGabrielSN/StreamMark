"""Publish the active game's Steam progress as a local OBS text source."""

from collections.abc import Callable
from pathlib import Path
from tempfile import NamedTemporaryFile

from loguru import logger


class AchievementOverlay:
    """Keep the last confirmed count for the active account and AppID."""

    def __init__(self, path: Path, template: Callable[[], str]) -> None:
        self.path = path
        self._template = template
        self._identity: tuple[str, int] | None = None
        self._name = ""
        self._count: tuple[int, int] | None = None
        self._written: str | None = None

    def select(self, identity: tuple[str, int] | None, name: str = "") -> None:
        if identity != self._identity:
            self._count = None
        self._identity = identity
        self._name = name
        self._publish()

    def update(self, obtained: int, total: int) -> None:
        self._count = (obtained, total)
        self._publish()

    def _publish(self) -> None:
        text = ""
        if self._count is not None:
            obtained, total = self._count
            text = self._template().format(nome=self._name, obtidas=obtained, total=total) + "\n"
        if self._written == text and self.path.is_file():
            return
        temporary: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                output.write(text)
            temporary.replace(self.path)
            self._written = text
        except OSError as error:
            logger.warning("Steam overlay could not be written ({})", type(error).__name__)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(
                        "Steam overlay temporary cleanup failed ({})", type(error).__name__
                    )
