"""Steam achievement recording with synthetic Steam snapshots and OBS samples."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.database.models import SteamAchievementEvent, SteamGameMapping, TimelineSample
from streammark.domain import (
    Game,
    GameContext,
    GameSource,
    Marker,
    ObsStreamSnapshot,
    Stream,
    StreamStatus,
)
from streammark.integrations.steam import SteamError
from streammark.integrations.steam.client import SteamAchievement
from streammark.repositories import GameRepository, MarkerRepository, StreamRepository
from streammark.services.achievement_overlay import AchievementOverlay
from streammark.services.achievement_tracker import AchievementTracker, TrackingTarget
from streammark.ui.viewmodels import UiRuntimeState, WebUiViewModel


def test_steam_poll_runs_every_fifteen_seconds_and_respects_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delays = []
    responses = iter(
        [None, SteamError("unavailable", "Rate limited", retry_after_seconds=120), None]
    )
    with Database(tmp_path / "steam.db") as database:
        tracker = AchievementTracker(database, lambda _: None, lambda: None)

        def poll(_: httpx.Client) -> None:
            error = next(responses)
            if error is not None:
                raise error

        def wait(seconds: float) -> bool:
            delays.append(seconds)
            if len(delays) == 3:
                tracker._stop.set()
            return tracker._stop.is_set()

        monkeypatch.setattr(tracker, "_poll_targets", poll)
        monkeypatch.setattr(tracker._stop, "wait", wait)
        tracker._run()
    assert delays == [15.0, 120, 15.0]


@pytest.mark.parametrize(
    ("sample_account", "expected"),
    [(None, 1), ("76561190000000001", 1), ("76561190000000002", 0)],
)
def test_recovers_pending_unlock_from_previous_segment_after_restart(
    tmp_path: Path, sample_account: str | None, expected: int
) -> None:
    start = datetime(2026, 11, 30, 22, 51, 38, tzinfo=UTC)
    game_id, stream_id, old_segment, new_segment = (uuid4() for _ in range(4))
    steam_id = "76561190000000001"
    unlocked = start + timedelta(seconds=1)
    detected = start + timedelta(seconds=45)
    target = TrackingTarget(
        steam_id, 440, game_id, stream_id, new_segment, GameSource.MANUAL, "english"
    )
    with Database(tmp_path / "steam.db") as database:
        upgrade_database(database)
        with database.transaction() as session:
            GameRepository(session).add(Game(game_id, "Teste", start))
            StreamRepository(session).add(Stream(stream_id, start, StreamStatus.ACTIVE))
            session.add(SteamGameMapping(game_id=game_id, app_id=440))
            session.add(
                SteamAchievementEvent(
                    steam_id=steam_id,
                    app_id=440,
                    api_name="unlock",
                    game_id=game_id,
                    unlocked_at=unlocked,
                    detected_at=detected,
                    status="pending",
                )
            )
            for seconds in (0, 2):
                session.add(
                    TimelineSample(
                        steam_id=sample_account,
                        steam_app_id=440 if sample_account else None,
                        stream_id=stream_id,
                        game_id=game_id,
                        segment=old_segment,
                        duration_ms=2_702_949 + seconds * 1000,
                        monotonic_ms=seconds * 1000,
                        sampled_at=start + timedelta(seconds=seconds),
                    )
                )
        tracker = AchievementTracker(
            database,
            lambda _: None,
            lambda: None,
            clock=lambda: detected + timedelta(hours=1),
        )
        assert tracker.recover_pending("76561190000000003") == 0
        assert tracker.recover_pending(target.steam_id) == expected
        assert tracker.recover_pending(target.steam_id) == 0
        with database.new_session() as session:
            markers = MarkerRepository(session).list_by_stream(stream_id)
            assert len(markers) == expected
            if expected:
                assert markers[0].obs_duration_ms == 2_703_949


@pytest.mark.parametrize(
    ("steam_title", "reliable", "duplicate_title", "mapped_app", "expected"),
    [
        ("  jogo  EXEMPLO ", True, False, None, 440),
        ("Jogo Exemplo 2", True, False, None, None),
        ("Jogo Exemplo", False, False, None, None),
        ("Jogo Exemplo", True, True, None, None),
        ("Jogo Exemplo", True, False, 730, 730),
    ],
)
def test_auto_mapping_requires_reliable_exact_unambiguous_match(
    tmp_path: Path,
    steam_title: str,
    reliable: bool,
    duplicate_title: bool,
    mapped_app: int | None,
    expected: int | None,
) -> None:
    now = datetime(2026, 11, 30, 21, tzinfo=UTC)
    game_id, stream_id = uuid4(), uuid4()
    steam_id = "76561190000000001"
    with Database(tmp_path / "steam.db") as database:
        upgrade_database(database)
        with database.transaction() as session:
            GameRepository(session).add(Game(game_id, "Jogo Exemplo", now))
            StreamRepository(session).add(Stream(stream_id, now, StreamStatus.ACTIVE))
            if duplicate_title:
                GameRepository(session).add(Game(uuid4(), "JOGO EXEMPLO", now))
            if mapped_app:
                session.add(SteamGameMapping(game_id=game_id, app_id=mapped_app))
        tracker = AchievementTracker(database, lambda _: "synthetic", lambda: None)
        tracker.observe(
            ObsStreamSnapshot(True, 1000, "00:00:01", False, now),
            stream_id,
            GameContext(game_id, GameSource.TWITCH_CACHE),
            steam_id,
            "brazilian",
            reliable_game=reliable,
        )

        def profile(_: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "players": [
                            {
                                "steamid": steam_id,
                                "personaname": "Teste",
                                "gameid": "440",
                                "gameextrainfo": steam_title,
                            }
                        ]
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(profile)) as http:
            tracker._poll_targets(http)
        with database.new_session() as session:
            mapping = session.get(SteamGameMapping, game_id)
            assert (mapping.app_id if mapping else None) == expected


def test_poll_validates_steam_presence_and_notifies_only_after_commit(tmp_path: Path) -> None:
    started = datetime(2026, 11, 30, 21, tzinfo=UTC)
    game_id, stream_id = uuid4(), uuid4()
    steam_id = "76561190000000001"
    app_id = "other"
    unlocked = False
    unavailable = False
    template = "{nome} · {obtidas}/{total}"
    overlay = AchievementOverlay(tmp_path / "overlay.txt", lambda: template)
    with Database(tmp_path / "steam.db") as database:
        upgrade_database(database)
        with database.transaction() as session:
            GameRepository(session).add(Game(game_id, "Jogo exemplo", started))
            StreamRepository(session).add(Stream(stream_id, started, StreamStatus.ACTIVE))
            session.add(SteamGameMapping(game_id=game_id, app_id=440))

        notified: list[int] = []

        def on_saved() -> None:
            with database.new_session() as session:
                notified.append(len(MarkerRepository(session).list_by_stream(stream_id)))

        tracker = AchievementTracker(
            database,
            lambda _: "synthetic",
            on_saved,
            clock=lambda: started + timedelta(seconds=5),
            overlay=overlay,
        )
        tracker.observe(
            ObsStreamSnapshot(True, 0, "00:00:00", False, started),
            stream_id,
            GameContext(game_id, GameSource.MANUAL),
            steam_id,
            "english",
        )
        with database.transaction() as session:
            first = session.scalar(select(TimelineSample))
            assert first is not None
            session.add(
                TimelineSample(
                    stream_id=stream_id,
                    game_id=game_id,
                    segment=first.segment,
                    duration_ms=2000,
                    monotonic_ms=first.monotonic_ms + 2000,
                    sampled_at=started + timedelta(seconds=2),
                )
            )

        def handler(request: httpx.Request) -> httpx.Response:
            if unavailable:
                return httpx.Response(503)
            if "GetSchemaForGame" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "game": {
                            "availableGameStats": {
                                "achievements": [{"name": "test"}, {"name": "secret", "hidden": 1}]
                            }
                        }
                    },
                )
            if "GetPlayerSummaries" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "response": {
                            "players": [
                                {"steamid": steam_id, "personaname": "Teste", "gameid": app_id}
                            ]
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "playerstats": {
                        "steamID": steam_id,
                        "success": True,
                        "achievements": [
                            {
                                "apiname": "test",
                                "achieved": int(unlocked),
                                "unlocktime": int(started.timestamp()) + 1 if unlocked else 0,
                            }
                        ],
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            tracker._poll_targets(http)
            assert not notified
            assert overlay.path.read_text("utf-8") == ""
            app_id = "440"
            tracker._poll_targets(http)
            assert not notified
            assert overlay.path.read_text("utf-8") == "Jogo exemplo · 0/2\n"
            unlocked = True
            tracker._poll_targets(http)
            assert overlay.path.read_text("utf-8") == "Jogo exemplo · 1/2\n"
            unavailable = True
            with pytest.raises(SteamError):
                tracker._poll_targets(http)
            assert overlay.path.read_text("utf-8") == "Jogo exemplo · 1/2\n"
            template = "{obtidas} de {total}"
            tracker.observe(
                ObsStreamSnapshot(True, 4000, "00:00:04", False, started + timedelta(seconds=4)),
                stream_id,
                GameContext(game_id, GameSource.MANUAL),
                steam_id,
                "english",
            )
            assert overlay.path.read_text("utf-8") == "1 de 2\n"
            tracker.observe(
                None,
                None,
                GameContext(None, GameSource.UNKNOWN),
                steam_id,
                "english",
            )
            assert overlay.path.read_text("utf-8") == ""
        assert notified == [1]


@pytest.mark.parametrize(("delay_minutes", "first_poll"), [(0, False), (10, False), (10, True)])
def test_steam_baseline_interpolation_and_deduplication_after_delete(
    tmp_path: Path, delay_minutes: int, first_poll: bool
) -> None:
    sample_time = datetime(2026, 11, 30, 21, tzinfo=UTC)
    detected = sample_time + timedelta(minutes=delay_minutes, seconds=30)
    unlock = sample_time + timedelta(seconds=3)
    game_id, stream_id, segment = uuid4(), uuid4(), uuid4()
    target = TrackingTarget(
        "76561190000000001", 440, game_id, stream_id, segment, GameSource.MANUAL, "brazilian"
    )
    old = SteamAchievement(apiname="old", achieved=1)
    locked = SteamAchievement(apiname="new", achieved=0)
    unlocked = SteamAchievement(apiname="new", achieved=1, unlocktime=int(unlock.timestamp()))
    unknown = SteamAchievement(apiname="pending", achieved=0)
    unknown_unlocked = SteamAchievement(apiname="pending", achieved=1, unlocktime=0)
    with Database(tmp_path / "steam.db") as database:
        upgrade_database(database)
        with database.transaction() as session:
            GameRepository(session).add(Game(game_id, "Jogo exemplo", sample_time))
            StreamRepository(session).add(
                Stream(stream_id, sample_time - timedelta(minutes=10), StreamStatus.ACTIVE)
            )
            session.add(SteamGameMapping(game_id=game_id, app_id=target.app_id))
            for seconds in (0, 5):
                session.add(
                    TimelineSample(
                        steam_id=target.steam_id,
                        steam_app_id=target.app_id,
                        stream_id=stream_id,
                        game_id=game_id,
                        segment=segment,
                        duration_ms=600_000 + seconds * 1000,
                        sampled_at=sample_time + timedelta(seconds=seconds),
                        monotonic_ms=seconds * 1000,
                    )
                )
        tracker = AchievementTracker(database, lambda _: None, lambda: None, clock=lambda: detected)
        if not first_poll:
            assert tracker.apply_snapshot(target, [old, locked, unknown]) == 0
        assert tracker.apply_snapshot(target, [old, unlocked, unknown_unlocked]) == 1
        stream = WebUiViewModel(
            database,
            runtime_state=lambda: UiRuntimeState(
                current_stream_id=stream_id,
                current_game_id=game_id,
                can_capture=True,
                steam_automatic=True,
                steam_account_id=target.steam_id,
            ),
        ).snapshot()["stream"]
        assert stream["moments"][0]["origin"] == "steam_achievement"
        tracking = stream["steam_tracking"]
        assert tracking["checked_at"] == detected.isoformat().replace("+00:00", "Z")
        assert tracking["last_detected_at"] == tracking["checked_at"]
        assert tracking["last_duration_ms"] == 603_000
        with database.transaction() as session:
            repository = MarkerRepository(session)
            markers = repository.list_by_stream(stream_id)
            assert len(markers) == 1
            assert markers[0].obs_duration_ms == 603_000
            assert markers[0].origin == "steam_achievement"
            events = {
                event.api_name: event for event in session.scalars(select(SteamAchievementEvent))
            }
            assert events["new"].status == "associated"
            if not first_poll:
                assert events["pending"].status == "pending"
                assert events["pending"].estimated_ms is None
            repository.delete(markers[0].id)
        restarted = AchievementTracker(
            database, lambda _: None, lambda: None, clock=lambda: detected
        )
        assert restarted.apply_snapshot(target, [old, unlocked, unknown_unlocked]) == 0
        with database.new_session() as session:
            assert MarkerRepository(session).list_by_stream(stream_id) == []
            event = session.get(SteamAchievementEvent, (target.steam_id, 440, "new"))
            assert event is not None and event.marker_id is None


def test_existing_manual_marker_keeps_its_note_and_duration(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 21, tzinfo=UTC)
    game_id, stream_id, segment = uuid4(), uuid4(), uuid4()
    target = TrackingTarget(
        "76561190000000001", 440, game_id, stream_id, segment, GameSource.MANUAL, "english"
    )
    marker = Marker(
        uuid4(), stream_id, 7111, now, now, GameSource.MANUAL, game_id=game_id, note="Meu momento"
    )
    with Database(tmp_path / "steam.db") as database:
        upgrade_database(database)
        with database.transaction() as session:
            GameRepository(session).add(Game(game_id, "Jogo exemplo", now))
            StreamRepository(session).add(Stream(stream_id, now, StreamStatus.ACTIVE))
            MarkerRepository(session).add(marker)
            for seconds in (0, 2):
                session.add(
                    TimelineSample(
                        stream_id=stream_id,
                        game_id=game_id,
                        segment=segment,
                        duration_ms=seconds * 1000,
                        sampled_at=now + timedelta(seconds=seconds),
                        monotonic_ms=seconds * 1000,
                    )
                )
        tracker = AchievementTracker(
            database, lambda _: None, lambda: None, clock=lambda: now + timedelta(seconds=5)
        )
        item = SteamAchievement(apiname="test", achieved=1, unlocktime=int(now.timestamp()) + 1)
        # The initial poll may include a new unlock when two valid OBS samples prove its time.
        assert tracker.apply_snapshot(target, [item]) == 1
        assert tracker.apply_snapshot(target, [item]) == 0
        with database.new_session() as session:
            assert MarkerRepository(session).list_by_stream(stream_id) == [marker]
            event = session.get(SteamAchievementEvent, (target.steam_id, 440, "test"))
            assert event is not None and event.marker_id == marker.id
