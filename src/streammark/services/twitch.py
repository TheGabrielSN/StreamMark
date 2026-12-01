"""Background Twitch metadata cache and manual game selection."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Protocol
from uuid import UUID, uuid4

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError

from streammark.core.config import TwitchSettings
from streammark.database import Database
from streammark.domain import (
    Game,
    GameContext,
    GameSource,
    TwitchError,
    TwitchGame,
    TwitchRateLimitedError,
    TwitchStream,
    TwitchUnauthorizedError,
)
from streammark.repositories import GameRepository
from streammark.services.sessions import StreamSessionService


class _TwitchAuthGateway(Protocol):
    def access_token(self) -> str: ...

    def force_refresh(self) -> str: ...


class _TwitchHelixGateway(Protocol):
    def get_stream(self, access_token: str) -> TwitchStream | None: ...

    def get_game(self, game_id: str, access_token: str) -> TwitchGame | None: ...


class _TwitchCoverGateway(Protocol):
    def download(self, game: TwitchGame) -> Path | None: ...


class GameSelectionMode(StrEnum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"


@dataclass(frozen=True, slots=True)
class TwitchMetadataSnapshot:
    """Current cache state exposed to UI without triggering network access."""

    stream: TwitchStream | None
    game: TwitchGame | None
    game_context: GameContext
    cover_path: Path | None
    updated_at: datetime | None
    last_error_at: datetime | None
    last_error_type: str | None
    is_stale: bool


class TwitchGameSelectionProvider:
    """Serve manual or cached game context entirely from memory."""

    def __init__(
        self,
        settings: TwitchSettings,
        *,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._utc_clock = utc_clock
        self._mode = GameSelectionMode.AUTOMATIC
        self._manual_context: GameContext | None = None
        self._stream: TwitchStream | None = None
        self._game: TwitchGame | None = None
        self._cached_context = GameContext(None, GameSource.UNKNOWN)
        self._cover_path: Path | None = None
        self._updated_at: datetime | None = None
        self._last_error_at: datetime | None = None
        self._last_error_type: str | None = None
        self._lock = RLock()

    def current_game(self) -> GameContext:
        """Return immediately; this method never performs I/O."""
        with self._lock:
            if self._mode is GameSelectionMode.MANUAL and self._manual_context is not None:
                return self._manual_context
            return self._cached_context

    def select_manual(self, game_id: UUID) -> None:
        with self._lock:
            self._manual_context = GameContext(game_id, GameSource.MANUAL)
            self._mode = GameSelectionMode.MANUAL

    def use_automatic(self) -> None:
        with self._lock:
            self._mode = GameSelectionMode.AUTOMATIC
            self._manual_context = None

    def clear_cache(self) -> None:
        """Discard account metadata while retaining an explicit manual selection."""
        with self._lock:
            self._stream = None
            self._game = None
            self._cached_context = GameContext(None, GameSource.UNKNOWN)
            self._cover_path = None
            self._updated_at = None
            self._last_error_at = None
            self._last_error_type = None

    def update(
        self,
        *,
        stream: TwitchStream | None,
        game: TwitchGame | None,
        game_context: GameContext,
        cover_path: Path | None,
        updated_at: datetime,
    ) -> None:
        with self._lock:
            self._stream = stream
            self._game = game
            self._cached_context = game_context
            self._cover_path = cover_path
            self._updated_at = updated_at
            self._last_error_at = None
            self._last_error_type = None

    def mark_error(self, error: BaseException, occurred_at: datetime) -> None:
        """Retain the last good metadata while exposing stale/error state."""
        with self._lock:
            self._last_error_at = occurred_at
            self._last_error_type = type(error).__name__

    def snapshot(self) -> TwitchMetadataSnapshot:
        with self._lock:
            updated_at = self._updated_at
            stale = (
                updated_at is None
                or (self._utc_clock() - updated_at).total_seconds()
                >= self._settings.stale_after_seconds
            )
            return TwitchMetadataSnapshot(
                stream=self._stream,
                game=self._game,
                game_context=self.current_game(),
                cover_path=self._cover_path,
                updated_at=updated_at,
                last_error_at=self._last_error_at,
                last_error_type=self._last_error_type,
                is_stale=stale,
            )


class TwitchMetadataService:
    """Refresh Twitch metadata on one background thread."""

    def __init__(
        self,
        settings: TwitchSettings,
        auth: _TwitchAuthGateway,
        helix: _TwitchHelixGateway,
        covers: _TwitchCoverGateway,
        database: Database,
        sessions: StreamSessionService,
        selection: TwitchGameSelectionProvider,
        *,
        on_update: Callable[[TwitchMetadataSnapshot], None] = lambda snapshot: None,
        uuid_factory: Callable[[], UUID] = uuid4,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._auth = auth
        self._helix = helix
        self._covers = covers
        self._database = database
        self._sessions = sessions
        self._selection = selection
        self._on_update = on_update
        self._uuid_factory = uuid_factory
        self._utc_clock = utc_clock
        self._stop_requested = Event()
        self._worker: Thread | None = None
        self._rate_limit_reset_at: datetime | None = None
        self._lock = RLock()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._worker is not None and self._worker.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stop_requested.clear()
            self._worker = Thread(
                target=self._run,
                name="streammark-twitch-cache",
                daemon=False,
            )
            self._worker.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_requested.set()
            worker = self._worker
        if worker is None:
            return
        # A refresh can be inside validation, Helix and cover requests in sequence.
        worker.join(timeout=(self._settings.timeout_seconds * 4) + 1)
        if worker.is_alive():
            raise RuntimeError("Twitch metadata worker did not stop in time")
        with self._lock:
            if self._worker is worker:
                self._worker = None

    def refresh(self) -> TwitchMetadataSnapshot:
        """Perform one refresh; intended for the background worker or tests."""
        now = self._utc_clock()
        try:
            access_token = self._auth.access_token()
            try:
                stream = self._helix.get_stream(access_token)
                game = self._helix.get_game(stream.game_id, access_token) if stream else None
            except TwitchUnauthorizedError:
                access_token = self._auth.force_refresh()
                stream = self._helix.get_stream(access_token)
                game = self._helix.get_game(stream.game_id, access_token) if stream else None

            if stream is None:
                self._selection.update(
                    stream=None,
                    game=None,
                    game_context=GameContext(None, GameSource.UNKNOWN),
                    cover_path=None,
                    updated_at=now,
                )
            else:
                self._sessions.reconcile_twitch_session(stream.id, stream.started_at)
                game_context, cover_path = self._persist_game(game, now)
                self._selection.update(
                    stream=stream,
                    game=game,
                    game_context=game_context,
                    cover_path=cover_path,
                    updated_at=now,
                )
            self._rate_limit_reset_at = None
        except TwitchRateLimitedError as error:
            self._rate_limit_reset_at = error.reset_at
            logger.warning("Twitch rate limit reached: reset_at={}", error.reset_at)
            self._selection.mark_error(error, now)
        except (TwitchError, SQLAlchemyError, LookupError) as error:
            logger.warning("Twitch metadata refresh failed ({})", type(error).__name__)
            self._selection.mark_error(error, now)

        snapshot = self._selection.snapshot()
        try:
            self._on_update(snapshot)
        except Exception:
            logger.exception("Twitch metadata update callback failed")
        return snapshot

    def select_manual_game(self, game_id: UUID) -> None:
        """Validate a local game before enabling explicit manual selection."""
        with self._database.new_session() as session:
            if GameRepository(session).get(game_id) is None:
                raise LookupError(f"Game {game_id} was not found")
        self._selection.select_manual(game_id)

    def _persist_game(
        self,
        game: TwitchGame | None,
        now: datetime,
    ) -> tuple[GameContext, Path | None]:
        if game is None:
            return GameContext(None, GameSource.UNKNOWN), None
        with self._database.transaction() as session:
            repository = GameRepository(session)
            existing = repository.get_by_twitch_id(game.id)
            if existing is None:
                persisted = Game(
                    id=self._uuid_factory(),
                    twitch_game_id=game.id,
                    name=game.name,
                    cover_url=game.box_art_url or None,
                    created_at=now,
                )
                repository.add(persisted)
            else:
                persisted = Game(
                    id=existing.id,
                    twitch_game_id=game.id,
                    name=game.name,
                    cover_url=game.box_art_url or None,
                    created_at=existing.created_at,
                )
                repository.update(persisted)

        cover_path: Path | None = None
        try:
            cover_path = self._covers.download(game)
        except TwitchError as error:
            logger.warning(
                "Twitch cover cache failed: game_id={} game={!r} error_type={} "
                "transport_error={} reason={}",
                game.id,
                game.name,
                type(error).__name__,
                type(error.__cause__).__name__ if error.__cause__ else "-",
                error,
            )
        return GameContext(persisted.id, GameSource.TWITCH_CACHE), cover_path

    def _run(self) -> None:
        while not self._stop_requested.is_set():
            try:
                self.refresh()
            except Exception:
                logger.exception("Unexpected Twitch metadata worker failure")
            delay = self._settings.refresh_interval_seconds
            if self._rate_limit_reset_at is not None:
                rate_limit_delay = (self._rate_limit_reset_at - self._utc_clock()).total_seconds()
                delay = max(delay, rate_limit_delay)
            self._stop_requested.wait(max(0.0, delay))
