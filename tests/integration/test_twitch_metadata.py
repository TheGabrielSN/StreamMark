"""Integration tests for Twitch cache, game persistence, and session reconciliation."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from streammark.core.config import TwitchSettings
from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.domain import (
    GameSource,
    Marker,
    ObsStreamSnapshot,
    Stream,
    StreamStatus,
    TwitchGame,
    TwitchStream,
    TwitchUnavailableError,
)
from streammark.repositories import GameRepository, MarkerRepository, StreamRepository
from streammark.services.sessions import StreamSessionService
from streammark.services.twitch import TwitchGameSelectionProvider, TwitchMetadataService


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    instance = Database(tmp_path / "streammark.db")
    upgrade_database(instance)
    yield instance
    instance.close()


class FakeAuth:
    def access_token(self) -> str:
        return "access"

    def force_refresh(self) -> str:
        return "fresh"


class FakeHelix:
    def __init__(self, stream: TwitchStream, game: TwitchGame) -> None:
        self.stream = stream
        self.game = game
        self.error: Exception | None = None

    def get_stream(self, access_token: str) -> TwitchStream | None:
        if self.error is not None:
            raise self.error
        return self.stream

    def get_game(self, game_id: str, access_token: str) -> TwitchGame | None:
        return self.game


class FakeCovers:
    def __init__(self, path: Path) -> None:
        self.path = path

    def download(self, game: TwitchGame) -> Path:
        return self.path


def _active_snapshot(now: datetime, duration_ms: int = 60_000) -> ObsStreamSnapshot:
    return ObsStreamSnapshot(True, duration_ms, "00:00:60.000", False, now)


def test_refresh_persists_game_reconciles_session_and_keeps_capture_lookup_in_memory(
    database: Database, tmp_path: Path
) -> None:
    now = datetime(2026, 7, 30, 1, 30, tzinfo=UTC)
    twitch_started_at = datetime(2026, 7, 30, 1, tzinfo=UTC)
    sessions = StreamSessionService(database)
    local = sessions.observe(_active_snapshot(now)).stream
    assert local is not None
    selection = TwitchGameSelectionProvider(
        TwitchSettings(client_id="client", broadcaster_login="streamer"),
        utc_clock=lambda: now,
    )
    helix = FakeHelix(
        TwitchStream("live-1", "user", "streamer", "123", "Live", twitch_started_at),
        TwitchGame("123", "Finding Polka", "https://cdn.test/{width}x{height}.jpg"),
    )
    service = TwitchMetadataService(
        TwitchSettings(client_id="client", broadcaster_login="streamer"),
        FakeAuth(),
        helix,
        FakeCovers(tmp_path / "123.img"),
        database,
        sessions,
        selection,
        utc_clock=lambda: now,
    )

    snapshot = service.refresh()
    helix.error = TwitchUnavailableError("network must not be used during lookup")
    game_context = selection.current_game()

    assert game_context.source is GameSource.TWITCH_CACHE
    assert game_context.game_id is not None
    assert snapshot.stream is not None
    assert snapshot.cover_path == tmp_path / "123.img"
    assert not snapshot.is_stale
    with database.new_session() as session:
        game = GameRepository(session).get(game_context.game_id)
        stream = StreamRepository(session).get(local.id)
    assert game is not None
    assert game.twitch_game_id == "123"
    assert stream is not None
    assert stream.twitch_stream_id == "live-1"
    assert stream.started_at == twitch_started_at


def test_manual_selection_wins_and_refresh_failure_retains_last_good_cache(
    database: Database, tmp_path: Path
) -> None:
    now = datetime(2026, 7, 30, 1, 30, tzinfo=UTC)
    settings = TwitchSettings(client_id="client", broadcaster_login="streamer")
    sessions = StreamSessionService(database)
    sessions.observe(_active_snapshot(now))
    selection = TwitchGameSelectionProvider(settings, utc_clock=lambda: now)
    helix = FakeHelix(
        TwitchStream("live-1", "user", "streamer", "123", "Live", now),
        TwitchGame("123", "Finding Polka", ""),
    )
    service = TwitchMetadataService(
        settings,
        FakeAuth(),
        helix,
        FakeCovers(tmp_path / "123.img"),
        database,
        sessions,
        selection,
        utc_clock=lambda: now,
    )
    automatic = service.refresh().game_context
    assert automatic.game_id is not None

    service.select_manual_game(automatic.game_id)
    assert selection.current_game().source is GameSource.MANUAL
    helix.error = TwitchUnavailableError("offline")
    failed = service.refresh()

    assert failed.game_context.source is GameSource.MANUAL
    assert failed.game is not None
    assert failed.last_error_type == "TwitchUnavailableError"
    selection.use_automatic()
    assert selection.current_game() == automatic


def test_twitch_id_merges_duplicate_local_session_and_preserves_markers(
    database: Database,
) -> None:
    started_at = datetime(2026, 7, 30, 1, tzinfo=UTC)
    existing = Stream(uuid4(), started_at, StreamStatus.ENDED, twitch_stream_id="live-1")
    sessions = StreamSessionService(database)
    current = sessions.observe(_active_snapshot(started_at, 30_000)).stream
    assert current is not None
    marker = Marker(
        id=uuid4(),
        stream_id=current.id,
        obs_duration_ms=30_000,
        created_at=started_at,
        obs_sampled_at=started_at,
        game_source=GameSource.UNKNOWN,
    )
    with database.transaction() as session:
        StreamRepository(session).add(existing)
        MarkerRepository(session).add(marker)

    reconciled = sessions.reconcile_twitch_session("live-1", started_at)

    assert reconciled is not None
    assert reconciled.id == existing.id
    with database.new_session() as session:
        assert StreamRepository(session).get(current.id) is None
        stored = MarkerRepository(session).get(marker.id)
    assert stored is not None
    assert stored.stream_id == existing.id
