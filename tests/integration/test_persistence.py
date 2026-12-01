"""Integration tests for migrations, repositories, and SQLite constraints."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import delete, inspect, text
from sqlalchemy.exc import IntegrityError

from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.database.models import Base, GameModel
from streammark.domain import Game, GameSource, Marker, Stream, StreamStatus
from streammark.repositories import GameRepository, MarkerRepository, StreamRepository


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "streammark.db")
    upgrade_database(database)
    yield database
    database.close()


def _entities() -> tuple[Game, Stream, Marker]:
    local_timezone = timezone(timedelta(hours=-3))
    created_at = datetime(2026, 7, 29, 19, 23, 15, 123456, tzinfo=local_timezone)
    game = Game(
        id=uuid4(),
        twitch_game_id="12345",
        name="Finding Polka",
        cover_url="https://example.test/cover.jpg",
        created_at=created_at,
    )
    stream = Stream(
        id=uuid4(),
        twitch_stream_id="98765",
        started_at=created_at - timedelta(minutes=23),
        status=StreamStatus.ACTIVE,
    )
    marker = Marker(
        id=uuid4(),
        stream_id=stream.id,
        game_id=game.id,
        obs_duration_ms=1_395_000,
        created_at=created_at,
        obs_sampled_at=created_at + timedelta(milliseconds=80),
        game_source=GameSource.TWITCH_CACHE,
        note="Primeiro momento",
    )
    return game, stream, marker


def test_initial_migration_creates_schema_indexes_and_connection_pragmas(
    database: Database,
) -> None:
    inspector = inspect(database.engine)

    assert set(inspector.get_table_names()) == {
        "alembic_version",
        "games",
        "markers",
        "streams",
        "steam_game_mappings",
        "steam_sync_state",
        "stream_timeline_samples",
        "steam_achievement_events",
    }
    assert {index["name"] for index in inspector.get_indexes("markers")} == {
        "ix_markers_game_created_at",
        "ix_markers_stream_duration",
    }
    with database.engine.connect() as connection:
        assert connection.scalar(text("PRAGMA foreign_keys")) == 1
        assert connection.scalar(text("PRAGMA journal_mode")) == "wal"
        assert connection.scalar(text("PRAGMA busy_timeout")) == 5000
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
            "0004_steam_achievement_names"
        )


def test_migration_schema_matches_sqlalchemy_metadata(database: Database) -> None:
    with database.engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})

        assert compare_metadata(context, Base.metadata) == []


def test_marker_round_trip_survives_database_restart(tmp_path: Path) -> None:
    database_path = tmp_path / "streammark.db"
    game, stream, marker = _entities()

    with Database(database_path) as first_database:
        upgrade_database(first_database)
        with first_database.transaction() as session:
            GameRepository(session).add(game)
            StreamRepository(session).add(stream)
            MarkerRepository(session).add(marker)

    with Database(database_path) as reopened_database:
        with reopened_database.new_session() as session:
            stored_game = GameRepository(session).get_by_twitch_id("12345")
            stored_stream = StreamRepository(session).get_by_twitch_id("98765")
            stored_marker = MarkerRepository(session).get(marker.id)

    assert stored_game == game
    assert stored_stream == stream
    assert stored_marker == marker
    assert stored_marker is not None
    assert stored_marker.created_at.tzinfo is UTC
    assert stored_marker.created_at.microsecond == 123456


def test_grouped_queries_include_counts_ordering_and_unknown_game(database: Database) -> None:
    game, stream, first_marker = _entities()
    second_marker = Marker(
        id=uuid4(),
        stream_id=stream.id,
        game_id=game.id,
        obs_duration_ms=2_000_000,
        created_at=first_marker.created_at + timedelta(minutes=10),
        obs_sampled_at=first_marker.obs_sampled_at + timedelta(minutes=10),
        game_source=GameSource.MANUAL,
    )
    unknown_marker = Marker(
        id=uuid4(),
        stream_id=stream.id,
        game_id=None,
        obs_duration_ms=3_000_000,
        created_at=first_marker.created_at + timedelta(minutes=20),
        obs_sampled_at=first_marker.obs_sampled_at + timedelta(minutes=20),
        game_source=GameSource.UNKNOWN,
    )

    with database.transaction() as session:
        GameRepository(session).add(game)
        StreamRepository(session).add(stream)
        marker_repository = MarkerRepository(session)
        marker_repository.add(first_marker)
        marker_repository.add(second_marker)
        marker_repository.add(unknown_marker)

    with database.new_session() as session:
        summaries = GameRepository(session).list_summaries(search="polka")
        session_markers = MarkerRepository(session).list_by_stream(stream.id)
        unknown_markers = MarkerRepository(session).list_by_game(None)

    assert len(summaries) == 1
    assert summaries[0].marker_count == 2
    assert summaries[0].last_marker_at == second_marker.created_at
    assert [item.id for item in session_markers] == [
        first_marker.id,
        second_marker.id,
        unknown_marker.id,
    ]
    assert unknown_markers == [unknown_marker]


def test_foreign_keys_and_transaction_rollback_prevent_partial_capture(
    database: Database,
) -> None:
    game, _, marker = _entities()
    invalid_marker = Marker(
        id=marker.id,
        stream_id=uuid4(),
        game_id=game.id,
        obs_duration_ms=marker.obs_duration_ms,
        created_at=marker.created_at,
        obs_sampled_at=marker.obs_sampled_at,
        game_source=marker.game_source,
    )

    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            GameRepository(session).add(game)
            MarkerRepository(session).add(invalid_marker)

    with database.new_session() as session:
        assert GameRepository(session).get(game.id) is None
        assert MarkerRepository(session).get(marker.id) is None


def test_external_ids_are_unique_and_referenced_games_are_not_cascade_deleted(
    database: Database,
) -> None:
    game, stream, marker = _entities()

    with database.transaction() as session:
        GameRepository(session).add(game)
        StreamRepository(session).add(stream)
        MarkerRepository(session).add(marker)

    duplicate = Game(
        id=uuid4(),
        twitch_game_id=game.twitch_game_id,
        name="Duplicate",
        created_at=datetime.now(UTC),
    )
    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            GameRepository(session).add(duplicate)

    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            session.execute(delete(GameModel).where(GameModel.id == game.id))

    with database.new_session() as session:
        assert GameRepository(session).get(game.id) == game
        assert MarkerRepository(session).get(marker.id) == marker


def test_database_constraints_reject_negative_duration(database: Database) -> None:
    _, stream, _ = _entities()
    marker_id = uuid4()

    with database.transaction() as session:
        StreamRepository(session).add(stream)

    with pytest.raises(IntegrityError):
        with database.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO markers (
                        id, stream_id, obs_duration_ms, created_at,
                        obs_sampled_at, game_source
                    ) VALUES (
                        :id, :stream_id, -1, :created_at,
                        :obs_sampled_at, 'unknown'
                    )
                    """
                ),
                {
                    "id": marker_id.hex,
                    "stream_id": stream.id.hex,
                    "created_at": "2026-07-29T22:23:15.000000Z",
                    "obs_sampled_at": "2026-07-29T22:23:15.000000Z",
                },
            )


def test_repository_returns_none_for_missing_identifier(database: Database) -> None:
    missing_id = UUID("00000000-0000-0000-0000-000000000001")

    with database.new_session() as session:
        assert GameRepository(session).get(missing_id) is None
        assert StreamRepository(session).get(missing_id) is None
        assert MarkerRepository(session).get(missing_id) is None
