"""Verify the desktop runtime without loading real credentials or a keyboard hook."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import ModuleType
from uuid import uuid4

import pytest

from streammark.core.config import TwitchEnvironment
from streammark.database import Database
from streammark.database.migrate import upgrade_database
from streammark.database.models import SteamGameMapping
from streammark.domain import (
    CaptureRequest,
    CaptureResult,
    CaptureStatus,
    Game,
    ObsConnectionState,
    ObsStreamSnapshot,
    ObsUnavailableError,
    TwitchAuthenticationRequiredError,
    TwitchUnavailableError,
)
from streammark.integrations.credentials import ObsPasswordStore, SteamKeyStore
from streammark.integrations.hotkeys import GlobalHotkeyListener
from streammark.repositories import GameRepository, MarkerRepository
from streammark.ui.desktop_runtime import DesktopRuntime


@pytest.fixture(autouse=True)
def isolate_local_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("STREAMMARK_TWITCH_CLIENT_ID", raising=False)
    monkeypatch.delenv("STREAMMARK_STEAM_WEB_API_KEY", raising=False)


def test_steam_preferences_keep_the_key_out_of_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: "")
    stored: list[str] = []
    key = "a" * 32
    monkeypatch.setattr(SteamKeyStore, "save", lambda self, key: stored.append(key))
    (tmp_path / ".env").write_text(f"STREAMMARK_STEAM_WEB_API_KEY={key}\n", encoding="utf-8")
    settings_path = tmp_path / "settings.json"
    with Database(tmp_path / "desktop.db") as database:
        runtime = DesktopRuntime(database, settings_path, tmp_path)
        assert runtime.action("steam-automatic-status", {}) == {"enabled": True}
        assert runtime.action("steam-automatic", {"enabled": False}) == {"enabled": False}
        assert runtime.connect_steam("76561190000000001")
        assert stored == [key]
        assert runtime.action("steam-account", {}) == {"connected": True}
        assert runtime.state().steam_status == "connected"
        assert key not in settings_path.read_text("utf-8")
        general = runtime.action("preferences", {})
        runtime.action("save-preferences", general)
        assert runtime.action("steam-automatic-status", {}) == {"enabled": False}
        assert DesktopRuntime(database, settings_path, tmp_path).action("steam-account", {}) == {
            "connected": True
        }


def test_twitch_client_id_reads_dotenv_with_process_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".env").write_text("STREAMMARK_TWITCH_CLIENT_ID=test-client\n", encoding="utf-8")
    assert TwitchEnvironment().client_id == "test-client"
    monkeypatch.setenv("STREAMMARK_TWITCH_CLIENT_ID", "override")
    assert TwitchEnvironment().client_id == "override"


def test_link_steam_game_saves_detected_app_without_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: "")
    with Database(tmp_path / "desktop.db") as database:
        upgrade_database(database)
        game = Game(uuid4(), "Jogo da live", datetime.now(UTC))
        with database.transaction() as session:
            GameRepository(session).add(game)
        runtime = DesktopRuntime(database, tmp_path / "settings.json", tmp_path)
        payload = {"game_id": str(game.id)}
        assert "error" in runtime.action("steam-link-game", payload)
        monkeypatch.setattr(runtime, "_detect_steam_app", lambda: {"app_id": 440, "name": "Jogo"})
        assert runtime.action("steam-link-game", payload)["app_id"] == 440
        with database.new_session() as session:
            mapping = session.get(SteamGameMapping, game.id)
            assert mapping is not None and mapping.app_id == 440


def test_frozen_build_uses_bundled_credentials_with_sidecar_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "StreamMark.exe"))
    module = ModuleType("_streammark_build_environment")
    module.VALUES = {
        "STREAMMARK_TWITCH_CLIENT_ID": "bundled-id",
        "STREAMMARK_STEAM_WEB_API_KEY": "a" * 32,
    }
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: "")
    saved_keys: list[str] = []
    monkeypatch.setattr(SteamKeyStore, "save", lambda self, key: saved_keys.append(key))

    settings = tmp_path / "settings.json"
    with Database(tmp_path / "desktop.db") as database:
        runtime = DesktopRuntime(database, settings, tmp_path)
        assert runtime._twitch_client_id == "bundled-id"
        assert runtime.connect_steam("76561190000000001")
        assert saved_keys == ["a" * 32]
        (tmp_path / ".env").write_text(
            f"STREAMMARK_TWITCH_CLIENT_ID=local-id\nSTREAMMARK_STEAM_WEB_API_KEY={'b' * 32}\n",
            encoding="utf-8",
        )
        runtime = DesktopRuntime(database, settings, tmp_path)
        assert runtime._twitch_client_id == "local-id"
        assert runtime.connect_steam("76561190000000001")
        assert saved_keys == ["a" * 32, "b" * 32]


def test_onboarding_tracks_missing_connections_and_applies_verified_obs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault: dict[str, str] = {}
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: vault.get(self._account, ""))
    monkeypatch.setattr(
        ObsPasswordStore, "save", lambda self, password: vault.update({self._account: password})
    )

    class FakeObs:
        state = ObsConnectionState.CONNECTED

        def __init__(self, settings: object, password: str) -> None:
            self.password = password

        def get_stream_status(self) -> ObsStreamSnapshot:
            if self.password != "test-obs":
                raise ObsUnavailableError("Test credential rejected")
            return ObsStreamSnapshot(False, 0, "00:00:00.000", False, datetime.now(UTC))

        def close(self) -> None:
            pass

    class FakeTwitch:
        error = TwitchUnavailableError

        def has_authorization(self) -> bool:
            return True

        def access_token(self) -> str:
            raise self.error("Simulated startup check")

    monkeypatch.setattr("streammark.ui.desktop_runtime.ObsConnectionManager", FakeObs)
    settings_path = tmp_path / "settings.json"
    with Database(tmp_path / "desktop.db") as database:
        upgrade_database(database)
        runtime = DesktopRuntime(database, settings_path, tmp_path)
        assert runtime.action("setup-status", {}) == {
            "obs": False,
            "steam": False,
            "steam_needs_key": False,
            "twitch": False,
        }
        obs = {"obs_host": "127.0.0.1", "obs_port": 4456, "password": "wrong"}
        with pytest.raises(ObsUnavailableError):
            runtime.action("setup-obs", obs)
        assert not settings_path.exists()
        assert vault == {}
        assert runtime.action("setup-obs", {**obs, "password": "test-obs"}) == {"active": False}
        assert (
            runtime.capture(CaptureRequest(datetime.now(UTC), 0)).status
            == CaptureStatus.NOT_STREAMING
        )
        assert "test-obs" not in settings_path.read_text("utf-8")
        twitch = FakeTwitch()
        restarted = DesktopRuntime(database, settings_path, tmp_path)
        monkeypatch.setattr(restarted, "_auth", twitch)
        status = restarted.action("setup-status", {})
        assert status == {"obs": True, "steam": False, "steam_needs_key": False, "twitch": True}
        vault.clear()
        twitch.error = TwitchAuthenticationRequiredError
        status = restarted.action("setup-status", {})
        assert status == {"obs": False, "steam": False, "steam_needs_key": False, "twitch": False}


def test_desktop_capture_notifies_after_commit_and_saves_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: "")
    monkeypatch.setattr(GlobalHotkeyListener, "start", lambda self: None)
    committed = Event()
    persisted = []

    class FakeObs:
        state = ObsConnectionState.CONNECTED

        def __init__(self, *args: object) -> None:
            pass

        def get_stream_status(self) -> ObsStreamSnapshot:
            return ObsStreamSnapshot(True, 45000, "00:00:45.000", False, datetime.now(UTC))

        def close(self) -> None:
            pass

    monkeypatch.setattr("streammark.ui.desktop_runtime.ObsConnectionManager", FakeObs)

    with Database(tmp_path / "desktop.db") as database:
        upgrade_database(database)
        settings_path = tmp_path / "settings.json"
        on_result = DesktopRuntime._on_result

        def check_commit(runtime: DesktopRuntime, result: CaptureResult) -> None:
            if result.marker_id is not None:
                with database.new_session() as session:
                    persisted.append(MarkerRepository(session).get(result.marker_id))
            on_result(runtime, result)
            committed.set()

        monkeypatch.setattr(DesktopRuntime, "_on_result", check_commit)
        runtime = DesktopRuntime(database, settings_path, tmp_path)
        try:
            runtime.start()
            assert runtime.submit_capture()["status"] == "queued"
            assert committed.wait(3)
            assert len(persisted) == 1
            marker = persisted[0]
            assert marker is not None and marker.game_id is None
            assert runtime.notice is not None and runtime.notice["status"] == "saved"
            assert not runtime.action("save-preferences", {"sound": True})["restart_required"]
            assert runtime.action("save-preferences", {"hotkey": "<ctrl>+<f9>"})["restart_required"]
            assert runtime.action("preferences", {})["sound"] is True
            template = "{data} {hora} - {conquista}"
            with pytest.raises(ValueError):
                runtime.action("save-preferences", {"txt_template": "{nome.__class__}"})
            runtime.action("save-preferences", {"txt_template": template})
            assert (
                DesktopRuntime(database, settings_path, tmp_path).saved_settings.txt_template
                == template
            )
            assert "<ctrl>+<f9>" in settings_path.read_text("utf-8")
            assert "password" not in json.loads(settings_path.read_text("utf-8"))
        finally:
            runtime.stop()


def test_corrupted_settings_keep_desktop_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ObsPasswordStore, "load", lambda self: "")
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{broken", encoding="utf-8")
    with Database(tmp_path / "desktop.db") as database:
        runtime = DesktopRuntime(database, settings_path, tmp_path)
        assert runtime.settings.obs_port == 4455
        assert runtime.notice is not None and runtime.notice["status"] == "settings_error"
        assert settings_path.read_text("utf-8") == "{broken"
