"""Integration tests for OBS-driven local session identification."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.domain import ObsStreamSnapshot, StreamStatus
from streammark.repositories import StreamRepository
from streammark.services import SessionAction, StreamSessionService


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "streammark.db")
    upgrade_database(database)
    yield database
    database.close()


def _snapshot(
    *,
    active: bool = True,
    duration_ms: int = 60_000,
    reconnecting: bool = False,
    sampled_at: datetime | None = None,
) -> ObsStreamSnapshot:
    return ObsStreamSnapshot(
        output_active=active,
        output_duration_ms=duration_ms,
        output_timecode="00:01:00.000",
        output_reconnecting=reconnecting,
        sampled_at=sampled_at or datetime(2026, 7, 29, 22, 0, tzinfo=UTC),
    )


def test_active_output_creates_and_continues_one_local_session(database: Database) -> None:
    stream_id = UUID("00000000-0000-0000-0000-000000000101")
    service = StreamSessionService(database, uuid_factory=lambda: stream_id)

    started = service.observe(_snapshot())
    continued = service.observe(_snapshot(duration_ms=61_000))

    assert started.action is SessionAction.STARTED
    assert started.stream is not None
    assert started.stream.id == stream_id
    assert started.stream.started_at == datetime(2026, 7, 29, 21, 59, tzinfo=UTC)
    assert continued.action is SessionAction.CONTINUED
    assert continued.stream == started.stream
    with database.new_session() as session:
        assert StreamRepository(session).list_active() == [started.stream]


def test_reconnection_does_not_split_session_when_duration_regresses(database: Database) -> None:
    service = StreamSessionService(database)
    started = service.observe(_snapshot(duration_ms=120_000))

    reconnecting = service.observe(_snapshot(duration_ms=0, reconnecting=True))
    continued = service.observe(_snapshot(duration_ms=121_000))

    assert reconnecting.action is SessionAction.RECONNECTING
    assert reconnecting.stream == started.stream
    assert continued.action is SessionAction.CONTINUED
    assert continued.stream == started.stream


def test_duration_reset_splits_sessions_atomically(database: Database) -> None:
    ids = iter(
        [
            UUID("00000000-0000-0000-0000-000000000201"),
            UUID("00000000-0000-0000-0000-000000000202"),
        ]
    )
    service = StreamSessionService(database, uuid_factory=lambda: next(ids))
    first = service.observe(_snapshot(duration_ms=300_000))
    reset_time = datetime(2026, 7, 29, 22, 10, tzinfo=UTC)

    restarted = service.observe(_snapshot(duration_ms=2_000, sampled_at=reset_time))

    assert first.stream is not None
    assert restarted.action is SessionAction.RESTARTED
    assert restarted.stream is not None
    assert restarted.stream.id != first.stream.id
    assert restarted.stream.started_at == reset_time - timedelta(seconds=2)
    assert restarted.ended_stream_ids == (first.stream.id,)
    with database.new_session() as session:
        first_persisted = StreamRepository(session).get(first.stream.id)
        active_streams = StreamRepository(session).list_active()
    assert first_persisted is not None
    assert first_persisted.status is StreamStatus.ENDED
    assert first_persisted.ended_at == reset_time
    assert active_streams == [restarted.stream]


def test_inactive_output_ends_current_session(database: Database) -> None:
    service = StreamSessionService(database)
    started = service.observe(_snapshot())
    end_time = datetime(2026, 7, 29, 23, 0, tzinfo=UTC)

    ended = service.observe(_snapshot(active=False, duration_ms=0, sampled_at=end_time))
    inactive = service.observe(_snapshot(active=False, duration_ms=0, sampled_at=end_time))

    assert started.stream is not None
    assert ended.action is SessionAction.ENDED
    assert ended.stream is None
    assert ended.ended_stream_ids == (started.stream.id,)
    assert inactive.action is SessionAction.INACTIVE
    assert service.current_stream is None
    with database.new_session() as session:
        persisted = StreamRepository(session).get(started.stream.id)
    assert persisted is not None
    assert persisted.status is StreamStatus.ENDED
    assert persisted.ended_at == end_time


def test_process_restart_does_not_merge_active_session_without_twitch_evidence(
    database: Database,
) -> None:
    first_id = UUID("00000000-0000-0000-0000-000000000301")
    second_id = UUID("00000000-0000-0000-0000-000000000302")
    first_service = StreamSessionService(database, uuid_factory=lambda: first_id)
    first = first_service.observe(_snapshot(duration_ms=600_000))
    restart_time = datetime(2026, 7, 29, 22, 5, tzinfo=UTC)
    second_service = StreamSessionService(database, uuid_factory=lambda: second_id)

    second = second_service.observe(_snapshot(duration_ms=900_000, sampled_at=restart_time))

    assert first.stream is not None
    assert second.action is SessionAction.STARTED
    assert second.stream is not None
    assert second.stream.id == second_id
    assert second.ended_stream_ids == (first_id,)
    with database.new_session() as session:
        previous = StreamRepository(session).get(first_id)
        active_streams = StreamRepository(session).list_active()
    assert previous is not None
    assert previous.status is StreamStatus.ENDED
    assert active_streams == [second.stream]


def test_reconnecting_without_continuity_does_not_invent_session(database: Database) -> None:
    service = StreamSessionService(database)

    result = service.observe(_snapshot(duration_ms=0, reconnecting=True))

    assert result.action is SessionAction.RECONNECTING
    assert result.stream is None
    with database.new_session() as session:
        assert StreamRepository(session).list_active() == []
