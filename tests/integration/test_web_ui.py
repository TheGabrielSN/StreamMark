"""Integration tests for the database-backed local HTML interface."""

import json
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.database.models import SteamAchievementEvent, SteamGameMapping
from streammark.domain import Game, GameSource, Marker, Stream, StreamStatus
from streammark.integrations.steam.artwork import store_cover_url
from streammark.repositories import GameRepository, MarkerRepository, StreamRepository
from streammark.ui.desktop import LocalUiHost, StreamMarkWindow
from streammark.ui.server import StreamMarkWebServer
from streammark.ui.viewmodels import UiResourceNotFoundError, UiRuntimeState, WebUiViewModel


def _seed_database(database: Database) -> tuple[Game, Stream, Stream]:
    now = datetime(2026, 7, 30, 1, tzinfo=UTC)
    game = Game(uuid4(), "Finding Polka", now, twitch_game_id="123")
    first_stream = Stream(uuid4(), now, StreamStatus.ENDED, ended_at=now + timedelta(hours=2))
    second_stream = Stream(uuid4(), now + timedelta(hours=4), StreamStatus.ACTIVE)
    markers = (
        Marker(
            uuid4(),
            first_stream.id,
            1_395_000,
            now + timedelta(minutes=23),
            now + timedelta(minutes=23),
            GameSource.TWITCH_CACHE,
            game_id=game.id,
        ),
        Marker(
            uuid4(),
            second_stream.id,
            90_015_000,
            now + timedelta(hours=29),
            now + timedelta(hours=29),
            GameSource.MANUAL,
            game_id=game.id,
            note="Momento longo",
        ),
        Marker(
            uuid4(),
            second_stream.id,
            90_020_000,
            now + timedelta(hours=29, seconds=5),
            now + timedelta(hours=29, seconds=5),
            GameSource.UNKNOWN,
        ),
    )
    with database.transaction() as session:
        GameRepository(session).add(game)
        streams = StreamRepository(session)
        streams.add(first_stream)
        streams.add(second_stream)
        marker_repository = MarkerRepository(session)
        for marker in markers:
            marker_repository.add(marker)
    return game, first_stream, second_stream


def test_view_model_builds_searchable_library_and_groups_detail_by_session(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 7, 31, 12, tzinfo=UTC)
    with Database(tmp_path / "ui.db") as database:
        upgrade_database(database)
        game, _, current_stream = _seed_database(database)
        current_game = Game(uuid4(), "Sort a Lot", now)
        with database.transaction() as session:
            GameRepository(session).add(current_game)
            session.add(SteamGameMapping(game_id=game.id, app_id=440))
        view_model = WebUiViewModel(
            database,
            runtime_state=lambda: UiRuntimeState(
                obs_status="connected",
                twitch_status="stale",
                current_stream_id=current_stream.id,
                current_duration_ms=90_030_000,
                current_game_id=current_game.id,
                can_capture=True,
            ),
            utc_clock=lambda: now,
        )

        snapshot = view_model.snapshot()
        detail = view_model.game_detail(str(game.id))
        unknown = view_model.game_detail("unknown")
        filtered = view_model.snapshot("polka")
        empty_game_search = view_model.snapshot("Sort a Lot")

    assert snapshot["connections"] == {
        "obs": "connected",
        "twitch": "stale",
        "steam": "disconnected",
    }
    assert snapshot["stream"]["duration_ms"] == 90_030_000
    assert snapshot["stream"]["game"]["name"] == "Sort a Lot"
    assert [moment["game_name"] for moment in snapshot["stream"]["moments"]] == [
        None,
        "Finding Polka",
    ]
    assert len(snapshot["library"]["games"]) == 2
    assert filtered["library"]["games"][0]["steam_app_id"] == detail["steam_app_id"] == 440
    assert empty_game_search["library"]["games"] == []
    assert empty_game_search["library"]["total_games"] == 0
    assert {"id": str(current_game.id), "name": current_game.name} in snapshot["game_options"]
    assert len(detail["sessions"]) == 2
    assert detail["sessions"][0]["id"] == str(current_stream.id)
    assert unknown["marker_count"] == 1
    assert [item["name"] for item in filtered["library"]["games"]] == ["Finding Polka"]


def test_live_groups_game_changes_and_exports_moments_in_order(tmp_path: Path) -> None:
    with Database(tmp_path / "lives.db") as database:
        upgrade_database(database)
        game, earlier_stream, live = _seed_database(database)
        last_moment = Marker(
            uuid4(),
            live.id,
            90_025_000,
            live.started_at + timedelta(milliseconds=90_025_000),
            live.started_at + timedelta(milliseconds=90_025_000),
            GameSource.MANUAL,
            game_id=game.id,
            note="Retorno\nao jogo",
        )
        with database.transaction() as session:
            MarkerRepository(session).add(last_moment)
            unlocked = last_moment.created_at - timedelta(seconds=2)
            detected = last_moment.created_at + timedelta(seconds=30)
            session.add(
                SteamAchievementEvent(
                    steam_id="76561190000000001",
                    app_id=440,
                    api_name="ACH_RETURN",
                    display_name="De volta ao jogo",
                    unlocked_at=unlocked,
                    detected_at=detected,
                    stream_id=live.id,
                    game_id=game.id,
                    marker_id=last_moment.id,
                    status="associated",
                )
            )
        view = WebUiViewModel(database)
        lives = view.snapshot()["library"]["lives"]
        assert [item["id"] for item in lives] == [str(live.id), str(earlier_stream.id)]
        details = view.live_detail(str(live.id))
        assert [group["game_name"] for group in details["groups"]] == [
            game.name,
            "Jogo desconhecido",
            game.name,
        ]
        all_moments = view.moments_text("live", str(live.id), None).splitlines()
        assert all_moments == [
            "25:00:15 -  - Finding Polka",
            "25:00:20 -  - Jogo desconhecido",
            "25:00:25 - De volta ao jogo - Finding Polka",
        ]
        ids = [str(last_moment.id), details["groups"][0]["moments"][0]["id"]]
        assert view.moments_text("live", str(live.id), ids).splitlines() == [
            all_moments[0],
            all_moments[-1],
        ]
        single = view.moments_text(
            "live", str(live.id), [str(last_moment.id)], "{data} às {hora} | {conquista}"
        ).splitlines()
        assert single == [
            f"{detected.astimezone():%d/%m/%Y} às "
            f"{unlocked.astimezone():%H:%M:%S} | De volta ao jogo"
        ]
        assert len(view.moments_text("game", str(game.id), None).splitlines()) == 3
        with pytest.raises(UiResourceNotFoundError):
            view.delete_markers({"ids": [ids[0], str(uuid4())]})
        assert view.live_detail(str(live.id))["marker_count"] == 3
        assert view.delete_markers({"ids": [*ids, ids[0]]}) == {"deleted": 2}
        assert view.live_detail(str(live.id))["marker_count"] == 1


def test_marker_edit_reclassifies_without_changing_session_and_delete_is_persisted(
    tmp_path: Path,
) -> None:
    with Database(tmp_path / "desktop-edit.db") as database:
        upgrade_database(database)
        game, _, stream = _seed_database(database)
        view_model = WebUiViewModel(database)
        marker = view_model.game_detail("unknown")["sessions"][0]["moments"][0]
        view_model.mutate_marker(
            "edit-marker", {"id": marker["id"], "game_id": str(game.id), "note": "Revisar"}
        )
        moments = view_model.game_detail(str(game.id))["sessions"][0]["moments"]
        edited = next(item for item in moments if item["id"] == marker["id"])
        assert edited["note"] == "Revisar"
        assert edited["stream_id"] == str(stream.id)
        assert edited["game_source"] == "manual"
        assert edited["obs_duration_ms"] == marker["obs_duration_ms"]
        view_model.mutate_marker("delete-marker", {"id": marker["id"]})
        detail = view_model.game_detail(str(game.id))
        assert detail["marker_count"] == 2
        for group in detail["sessions"]:
            for item in group["moments"]:
                view_model.mutate_marker("delete-marker", {"id": item["id"]})
        assert view_model.snapshot()["library"]["games"] == []


def test_private_host_requires_window_session_header(tmp_path: Path) -> None:
    with Database(tmp_path / "private.db") as database:
        upgrade_database(database)
        host = LocalUiHost(
            WebUiViewModel(database),
            private=True,
            steam_callback=lambda query: query == "state=test",
        )
        host.start()
        connection = HTTPConnection("127.0.0.1", urlparse(host.url).port, timeout=3)
        try:
            connection.request("GET", "/api/snapshot")
            response = connection.getresponse()
            assert response.status == 403
            response.read()
            connection.request("GET", "/auth/steam/callback?state=test")
            response = connection.getresponse()
            assert response.status == 200
            assert "Conta Steam confirmada" in response.read().decode("utf-8")
            connection.request(
                "GET", "/auth/steam/callback?state=test", headers={"Host": "untrusted.test"}
            )
            response = connection.getresponse()
            assert response.status == 403
            response.read()
            assert host.session_key
            connection.request(
                "GET", "/api/snapshot", headers={"X-StreamMark-Session": host.session_key}
            )
            response = connection.getresponse()
            assert response.status == 200
            response.read()
        finally:
            connection.close()
            host.stop()


def test_snapshot_bounds_recent_rows_and_preserves_the_entire_history(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    with Database(tmp_path / "large-history.db") as database:
        upgrade_database(database)
        stream = Stream(uuid4(), now, StreamStatus.ACTIVE)
        with database.transaction() as session:
            StreamRepository(session).add(stream)
            repository = MarkerRepository(session)
            for index in range(100):
                repository.add(
                    Marker(uuid4(), stream.id, index * 1000, now, now, GameSource.UNKNOWN)
                )
        view_model = WebUiViewModel(database)
        snapshot = view_model.snapshot()
        assert snapshot["stream"]["moment_count"] == 100
        assert len(snapshot["stream"]["moments"]) == 8
        assert snapshot["stream"]["moments"][0]["obs_duration_ms"] == 99000
        assert snapshot["library"]["games"][0]["marker_count"] == 100
        assert view_model.game_detail("unknown")["marker_count"] == 100


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (None, None),
        (
            {"steam": False, "twitch": False, "obs": False},
            ["Bem vindo!", ["steam", "twitch", "obs"], True],
        ),
        (
            {"steam": True, "twitch": True, "obs": False},
            ["É necessário atualizar as conexões do aplicativo", ["obs"], False],
        ),
    ],
)
def test_embedded_window_loads_private_assets_and_snapshot(
    tmp_path: Path,
    qapp: QApplication,
    status: dict[str, bool] | None,
    expected: list[object] | None,
) -> None:
    assert qapp is QApplication.instance()
    with Database(tmp_path / "window.db") as database:
        upgrade_database(database)

        def action(name: str, _: dict[str, object]) -> dict[str, object]:
            return status if status is not None and name == "setup-status" else {}

        host = LocalUiHost(
            WebUiViewModel(database), private=True, desktop_action=action if status else None
        )
        host.start()
        try:
            window = StreamMarkWindow(host.url, session_key=host.session_key)
            window.show_centered()
            assert not window.windowIcon().pixmap(32, 32).isNull()
            assert window.height() <= 720
            assert window.screen() == qapp.primaryScreen()
            page = window._browser.page()
            loop = QEventLoop()
            result: list[object] = []
            timer = QTimer()
            timer.setInterval(50)

            def check_view() -> None:
                if expected is None:
                    page.runJavaScript(
                        "document.getElementById('app-version')?.textContent", save_version
                    )
                else:
                    page.runJavaScript(
                        """(() => {
                            const setup = document.getElementById('connection-setup');
                            const help = document.getElementById('obs-setup-help');
                            if (!setup?.open || help.matches(':disabled')) return null;
                            const title = setup.querySelector('h2').textContent;
                            const visible = setup.querySelectorAll('fieldset:not([hidden])');
                            const fields = Array.from(visible, field => field.dataset.integration);
                            const subtitle = !setup.querySelector('header p').hidden;
                            const dialog = document.getElementById('obs-help-dialog');
                            if (!dialog.open) help.click();
                            if (!dialog.open) return null;
                            dialog.close();
                            return JSON.stringify([title, fields, subtitle]);
                        })()""",
                        save_setup,
                    )

            def save_version(value: object) -> None:
                if isinstance(value, str) and value.startswith("StreamMark "):
                    result.append(value)
                    loop.quit()

            def save_setup(value: object) -> None:
                if isinstance(value, str) and value.startswith("["):
                    result.append(json.loads(value))
                    loop.quit()

            timeout = QTimer()
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timer.timeout.connect(check_view)
            timer.start()
            timeout.start(7500)
            try:
                loop.exec()
                assert result
                if expected is not None:
                    assert result == [expected]
            finally:
                timer.stop()
                timeout.stop()
                window.close()
                window.deleteLater()
        finally:
            host.stop()


def test_loopback_server_serves_assets_api_and_rejects_unwired_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cover = "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/440/hash/header.jpg"

    def store_response(url: str, *, params: dict[str, int | str], timeout: float) -> httpx.Response:
        assert params == {"appids": 440, "filters": "basic"}
        return httpx.Response(
            200,
            json={"440": {"success": True, "data": {"header_image": cover}}},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr("streammark.integrations.steam.artwork.httpx.get", store_response)
    with Database(tmp_path / "server.db") as database:
        upgrade_database(database)
        server = StreamMarkWebServer(("127.0.0.1", 0), WebUiViewModel(database))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            html = response.read().decode()
            assert response.status == 200
            assert "<title>StreamMark</title>" in html
            assert 'href="/assets/streammark.svg"' in html
            assert "Finding Polka" not in html
            sections = ("Comportamento", "Steam", "Twitch", "OBS Studio")
            positions = [html.index(f"<legend>{section}</legend>") for section in sections]
            assert positions == sorted(positions)
            assert 'id="twitch-connect"' in html and 'id="manual-game"' not in html
            assert 'id="selection-actions" hidden' in html
            assert '<header class="event-list-header">' in html
            assert 'id="delete-dialog" aria-label="Confirmar exclusão"' in html
            assert 'id="delete-dialog-title"' not in html

            connection.request("GET", "/api/snapshot")
            response = connection.getresponse()
            payload = json.loads(response.read())
            assert response.status == 200
            assert payload["library"]["games"] == []

            connection.request("GET", "/api/steam-cover/440")
            response = connection.getresponse()
            assert response.status == 200
            assert json.loads(response.read()) == {"url": cover}

            connection.request(
                "POST",
                "/api/capture",
                headers={"X-StreamMark-Request": "capture"},
            )
            response = connection.getresponse()
            error = json.loads(response.read())
            assert response.status == 503
            assert "runtime" in error["error"]
        finally:
            store_cover_url.cache_clear()
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def test_server_refuses_non_loopback_binding(tmp_path: Path) -> None:
    with Database(tmp_path / "server.db") as database:
        upgrade_database(database)
        try:
            StreamMarkWebServer(("0.0.0.0", 0), WebUiViewModel(database))
        except ValueError as error:
            assert "loopback" in str(error)
        else:
            raise AssertionError("Non-loopback binding should be rejected")


def test_embedded_ui_host_uses_temporary_loopback_port_and_stops_cleanly(
    tmp_path: Path,
) -> None:
    with Database(tmp_path / "desktop.db") as database:
        upgrade_database(database)
        host = LocalUiHost(WebUiViewModel(database))

        assert host.url.startswith("http://127.0.0.1:")
        host.start()
        connection = HTTPConnection("127.0.0.1", int(host.url.split(":")[2].rstrip("/")))
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            assert response.status == 200
            response.read()
        finally:
            connection.close()
            host.stop()

        host.stop()
        assert not host.running
