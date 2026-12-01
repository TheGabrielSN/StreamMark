"""Tests for persistence-related domain invariants."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from streammark.domain import Game, GameSource, Marker, Stream, StreamStatus


def test_entities_normalize_aware_datetimes_to_utc() -> None:
    local_time = datetime(2026, 7, 29, 19, 23, 15, tzinfo=timezone(timedelta(hours=-3)))

    game = Game(id=uuid4(), name="  Finding Polka  ", created_at=local_time)
    stream = Stream(id=uuid4(), started_at=local_time, status=StreamStatus.ACTIVE)
    marker = Marker(
        id=uuid4(),
        stream_id=stream.id,
        game_id=game.id,
        obs_duration_ms=1_395_000,
        created_at=local_time,
        obs_sampled_at=local_time + timedelta(milliseconds=50),
        game_source=GameSource.MANUAL,
    )

    assert game.name == "Finding Polka"
    assert game.created_at == datetime(2026, 7, 29, 22, 23, 15, tzinfo=UTC)
    assert stream.started_at.tzinfo is UTC
    assert marker.created_at.tzinfo is UTC
    assert marker.obs_sampled_at.tzinfo is UTC


@pytest.mark.parametrize("field", ["game", "stream", "marker"])
def test_entities_reject_naive_datetimes(field: str) -> None:
    naive = datetime(2026, 7, 29, 22, 23, 15)

    with pytest.raises(ValueError, match="timezone-aware"):
        if field == "game":
            Game(id=uuid4(), name="Game", created_at=naive)
        elif field == "stream":
            Stream(id=uuid4(), started_at=naive, status=StreamStatus.ACTIVE)
        else:
            Marker(
                id=uuid4(),
                stream_id=uuid4(),
                obs_duration_ms=0,
                created_at=naive,
                obs_sampled_at=naive,
                game_source=GameSource.UNKNOWN,
            )


def test_marker_rejects_negative_positions() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="obs_duration_ms"):
        Marker(
            id=uuid4(),
            stream_id=uuid4(),
            obs_duration_ms=-1,
            created_at=now,
            obs_sampled_at=now,
            game_source=GameSource.UNKNOWN,
        )


def test_stream_rejects_end_before_start() -> None:
    started_at = datetime.now(UTC)

    with pytest.raises(ValueError, match="ended_at"):
        Stream(
            id=uuid4(),
            started_at=started_at,
            ended_at=started_at - timedelta(seconds=1),
            status=StreamStatus.ENDED,
        )
