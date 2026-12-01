"""Capture one OBS moment and persist it atomically."""

from collections.abc import Callable
from uuid import UUID, uuid4

from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from streammark.domain import (
    CaptureRequest,
    CaptureResult,
    CaptureStatus,
    GameContext,
    GameSource,
    Marker,
    ObsProtocolError,
    ObsUnavailableError,
)
from streammark.domain.contracts import CurrentGameProvider, ObsGateway
from streammark.repositories import MarkerRepository
from streammark.services.sessions import SessionObservation, StreamSessionService


class GameContextUnavailableError(RuntimeError):
    """Cached/manual game metadata could not be read at capture time."""


class UnknownGameProvider:
    """Fallback used until manual selection or Twitch cache is available."""

    def current_game(self) -> GameContext:
        return GameContext(game_id=None, source=GameSource.UNKNOWN)


class _NoActiveSessionError(RuntimeError):
    pass


class CaptureService:
    """Orchestrate OBS sampling, session resolution, and marker persistence."""

    def __init__(
        self,
        obs_gateway: ObsGateway,
        session_service: StreamSessionService,
        *,
        game_provider: CurrentGameProvider | None = None,
        uuid_factory: Callable[[], UUID] = uuid4,
    ) -> None:
        self._obs_gateway = obs_gateway
        self._session_service = session_service
        self._game_provider = game_provider or UnknownGameProvider()
        self._uuid_factory = uuid_factory

    def capture(self, request: CaptureRequest) -> CaptureResult:
        """Process a queued request; success is returned only after commit."""
        try:
            snapshot = self._obs_gateway.get_stream_status()
        except (ObsUnavailableError, ObsProtocolError) as error:
            logger.warning("Capture rejected because OBS is unavailable ({})", type(error).__name__)
            return CaptureResult(CaptureStatus.OBS_UNAVAILABLE, request)

        if snapshot.output_reconnecting:
            return CaptureResult(CaptureStatus.OBS_RECONNECTING, request)

        if not snapshot.output_active:
            try:
                self._session_service.observe(snapshot)
            except (SQLAlchemyError, LookupError) as error:
                logger.error("Unable to persist inactive OBS state ({})", type(error).__name__)
                return CaptureResult(CaptureStatus.PERSISTENCE_FAILED, request)
            return CaptureResult(CaptureStatus.NOT_STREAMING, request)

        game_context = self._read_game_context()
        marker_id = self._uuid_factory()

        def persist_marker(
            observation: SessionObservation,
            session: Session,
        ) -> Marker:
            stream = observation.stream
            if stream is None:
                raise _NoActiveSessionError("active OBS output has no local session")
            marker = Marker(
                id=marker_id,
                stream_id=stream.id,
                game_id=game_context.game_id,
                obs_duration_ms=snapshot.output_duration_ms,
                created_at=request.created_at,
                obs_sampled_at=snapshot.sampled_at,
                game_source=game_context.source,
            )
            MarkerRepository(session).add(marker)
            return marker

        try:
            _, marker = self._session_service.transact(snapshot, persist_marker)
        except (SQLAlchemyError, LookupError, _NoActiveSessionError) as error:
            logger.error("Capture persistence failed ({})", type(error).__name__)
            return CaptureResult(CaptureStatus.PERSISTENCE_FAILED, request)

        return CaptureResult(
            CaptureStatus.SAVED,
            request,
            marker_id=marker.id,
            stream_id=marker.stream_id,
        )

    def _read_game_context(self) -> GameContext:
        try:
            return self._game_provider.current_game()
        except GameContextUnavailableError as error:
            logger.warning("Game metadata unavailable during capture ({})", type(error).__name__)
            return GameContext(game_id=None, source=GameSource.UNKNOWN)
