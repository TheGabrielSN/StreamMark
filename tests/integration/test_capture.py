"""End-to-end capture tests using fake OBS and temporary SQLite."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.database.models import MarkerModel, StreamModel
from streammark.domain import (
    CaptureRequest,
    CaptureStatus,
    Game,
    GameContext,
    GameSource,
    ObsConnectionState,
    ObsStreamSnapshot,
    ObsUnavailableError,
)
from streammark.repositories import GameRepository, MarkerRepository
from streammark.services import CaptureService, StreamSessionService


class FakeObsGateway:
    def __init__(self, result: ObsStreamSnapshot | ObsUnavailableError) -> None:
        self.result = result
        self.close_calls = 0

    @property
    def state(self) -> ObsConnectionState:
        return ObsConnectionState.CONNECTED

    def get_stream_status(self) -> ObsStreamSnapshot:
        if isinstance(self.result, ObsUnavailableError):
            raise self.result
        return self.result

    def close(self) -> None:
        self.close_calls += 1


class FixedGameProvider:
    def __init__(self, context: GameContext) -> None:
        self.context = context

    def current_game(self) -> GameContext:
        return self.context


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "streammark.db")
    upgrade_database(database)
    yield database
    database.close()


def _snapshot(
    *,
    active: bool = True,
    reconnecting: bool = False,
) -> ObsStreamSnapshot:
    return ObsStreamSnapshot(
        output_active=active,
        output_duration_ms=1_395_000 if active else 0,
        output_timecode="00:23:15.000" if active else "00:00:00.000",
        output_reconnecting=reconnecting,
        sampled_at=datetime(2026, 7, 29, 22, 23, 15, 80_000, tzinfo=UTC),
    )


def _request() -> CaptureRequest:
    return CaptureRequest(
        created_at=datetime(2026, 7, 29, 22, 23, 15, tzinfo=UTC),
        monotonic_ns=123_456_789,
    )


def _counts(database: Database) -> tuple[int, int]:
    with database.new_session() as session:
        streams = session.scalar(select(func.count()).select_from(StreamModel))
        markers = session.scalar(select(func.count()).select_from(MarkerModel))
    return int(streams or 0), int(markers or 0)


def test_active_stream_persists_exactly_one_unknown_game_marker(database: Database) -> None:
    marker_id = UUID("00000000-0000-0000-0000-000000000401")
    stream_id = UUID("00000000-0000-0000-0000-000000000402")
    service = CaptureService(
        FakeObsGateway(_snapshot()),
        StreamSessionService(database, uuid_factory=lambda: stream_id),
        uuid_factory=lambda: marker_id,
    )

    result = service.capture(_request())

    assert result.status is CaptureStatus.SAVED
    assert result.marker_id == marker_id
    assert result.stream_id == stream_id
    assert _counts(database) == (1, 1)
    with database.new_session() as session:
        marker = MarkerRepository(session).get(marker_id)
    assert marker is not None
    assert marker.created_at == _request().created_at
    assert marker.obs_sampled_at == _snapshot().sampled_at
    assert marker.obs_duration_ms == 1_395_000
    assert marker.game_id is None
    assert marker.game_source is GameSource.UNKNOWN


def test_inactive_or_unavailable_obs_never_creates_marker(database: Database) -> None:
    inactive = CaptureService(
        FakeObsGateway(_snapshot(active=False)),
        StreamSessionService(database),
    )
    unavailable = CaptureService(
        FakeObsGateway(ObsUnavailableError("offline")),
        StreamSessionService(database),
    )

    inactive_result = inactive.capture(_request())
    unavailable_result = unavailable.capture(_request())

    assert inactive_result.status is CaptureStatus.NOT_STREAMING
    assert unavailable_result.status is CaptureStatus.OBS_UNAVAILABLE
    assert _counts(database) == (0, 0)


def test_reconnecting_obs_does_not_create_marker(database: Database) -> None:
    service = CaptureService(
        FakeObsGateway(_snapshot(reconnecting=True)),
        StreamSessionService(database),
    )

    result = service.capture(_request())

    assert result.status is CaptureStatus.OBS_RECONNECTING
    assert _counts(database) == (0, 0)


def test_manual_game_context_is_persisted_without_network(database: Database) -> None:
    game = Game(
        id=uuid4(),
        name="Finding Polka",
        created_at=datetime.now(UTC),
    )
    with database.transaction() as session:
        GameRepository(session).add(game)
    service = CaptureService(
        FakeObsGateway(_snapshot()),
        StreamSessionService(database),
        game_provider=FixedGameProvider(GameContext(game.id, GameSource.MANUAL)),
    )

    result = service.capture(_request())

    assert result.status is CaptureStatus.SAVED
    assert result.marker_id is not None
    with database.new_session() as session:
        marker = MarkerRepository(session).get(result.marker_id)
    assert marker is not None
    assert marker.game_id == game.id
    assert marker.game_source is GameSource.MANUAL


def test_marker_failure_rolls_back_new_session_and_continuity(database: Database) -> None:
    session_service = StreamSessionService(database)
    missing_game = uuid4()
    failing_service = CaptureService(
        FakeObsGateway(_snapshot()),
        session_service,
        game_provider=FixedGameProvider(GameContext(missing_game, GameSource.MANUAL)),
    )

    failed = failing_service.capture(_request())

    assert failed.status is CaptureStatus.PERSISTENCE_FAILED
    assert session_service.current_stream is None
    assert _counts(database) == (0, 0)

    recovered_service = CaptureService(
        FakeObsGateway(_snapshot()),
        session_service,
    )
    recovered = recovered_service.capture(
        CaptureRequest(
            created_at=_request().created_at + timedelta(seconds=1),
            monotonic_ns=_request().monotonic_ns + 1_000_000_000,
        )
    )
    assert recovered.status is CaptureStatus.SAVED
    assert _counts(database) == (1, 1)
