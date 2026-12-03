"""Compose desktop services and expose their local UI actions."""

import re
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from loguru import logger
from pynput import keyboard
from sqlalchemy.exc import SQLAlchemyError

from streammark.core.config import (
    CaptureSettings,
    DesktopSettings,
    ObsSettings,
    SteamEnvironment,
    SteamSettings,
    TwitchEnvironment,
    TwitchSettings,
    bundled_environment,
)
from streammark.database import Database
from streammark.database.models import SteamGameMapping
from streammark.domain import (
    CaptureRequest,
    CaptureResult,
    DeviceAuthorization,
    DeviceTokenStatus,
    GameContext,
    GameSource,
    ObsProtocolError,
    ObsStreamSnapshot,
    ObsUnavailableError,
    SecureStorageUnavailableError,
    SubmissionStatus,
    TwitchAuthenticationRequiredError,
    TwitchError,
)
from streammark.integrations.credentials import ObsPasswordStore, SteamKeyStore, TwitchTokenStore
from streammark.integrations.hotkeys import GlobalHotkeyListener, HotkeyRegistrationError
from streammark.integrations.obs import ObsConnectionManager
from streammark.integrations.steam import SteamClient, SteamError
from streammark.integrations.twitch import TwitchCoverCache, TwitchHelixClient
from streammark.integrations.twitch_oauth import TwitchAuthManager, TwitchOAuthClient
from streammark.repositories import GameRepository
from streammark.services.achievement_overlay import AchievementOverlay
from streammark.services.achievement_tracker import AchievementTracker
from streammark.services.capture import CaptureService
from streammark.services.capture_pipeline import CapturePipeline
from streammark.services.sessions import StreamSessionService
from streammark.services.twitch import TwitchGameSelectionProvider, TwitchMetadataService
from streammark.ui.viewmodels import JsonObject, UiRuntimeState


class DesktopRuntime:
    """Own the capture pipeline, background integrations and saved preferences."""

    def __init__(self, database: Database, settings_path: Path, cache_path: Path) -> None:
        self._database = database
        self._path = settings_path
        self.settings = DesktopSettings()
        self._notice: JsonObject | None = None
        try:
            self.settings = DesktopSettings.model_validate_json(settings_path.read_text("utf-8"))
        except FileNotFoundError:
            logger.debug("Desktop settings not created yet")
        except (OSError, ValueError) as error:
            logger.warning("Desktop settings could not be loaded ({})", type(error).__name__)
            self._notice = {"id": monotonic(), "status": "settings_error"}
        self.saved_settings = self.settings
        if getattr(sys, "frozen", False):
            # Pydantic Settings accepts _env_file even though its generated signature omits it.
            twitch_environment = TwitchEnvironment(  # type: ignore[call-arg]
                _env_file=Path(sys.executable).with_name(".env")
            )
        else:
            twitch_environment = TwitchEnvironment()
        self._twitch_client_id = (
            twitch_environment.client_id
            or self.settings.twitch_client_id
            or bundled_environment().get("STREAMMARK_TWITCH_CLIENT_ID", "")
        )
        self._cache_path = cache_path
        self._resources = ExitStack()
        self._sessions = StreamSessionService(database)
        self._stop = Event()
        self._actions = Lock()
        self._obs_operations = Lock()
        self._overlay = AchievementOverlay(
            settings_path.parent / "overlay" / "conquistas-steam.txt",
            lambda: self.saved_settings.steam_overlay_template,
        )
        self._achievements = AchievementTracker(
            database,
            lambda steam_id: SteamKeyStore(steam_id).load(),
            self._set_achievement_notice,
            recovery_account=self._steam_recovery_account,
            overlay=self._overlay,
        )
        self._sample: ObsStreamSnapshot | None = None
        self._obs_state = "disconnected"
        self._hotkey_registered = False
        self._authorization: DeviceAuthorization | None = None
        self._next_poll = 0.0
        self._poll_interval = 0
        self._oauth: TwitchOAuthClient | None = None
        self._auth: TwitchAuthManager | None = None
        self._metadata: TwitchMetadataService | None = None
        self._selection = TwitchGameSelectionProvider(
            TwitchSettings(
                client_id=self._twitch_client_id or "unconfigured",
                broadcaster_login="unconfigured",
            )
        )
        password = ""
        try:
            password = ObsPasswordStore(self.settings.obs_host, self.settings.obs_port).load()
        except SecureStorageUnavailableError:
            logger.warning("OBS credential store unavailable")
        self._obs = ObsConnectionManager(
            ObsSettings(host=self.settings.obs_host, port=self.settings.obs_port), password
        )
        self._obs_endpoint = (self.settings.obs_host, self.settings.obs_port)
        capture_settings = CaptureSettings(hotkey=self.settings.hotkey)
        self._capture = CaptureService(self._obs, self._sessions, game_provider=self._selection)
        self._pipeline = CapturePipeline(
            self,
            capture_settings,
            self._on_result,
        )
        self._hotkey = GlobalHotkeyListener(
            capture_settings,
            self._pipeline.submit,
            lambda submission: self._on_submission(submission.status),
        )

    @property
    def notice(self) -> JsonObject | None:
        return self._notice

    def start(self) -> None:
        self._resources.callback(lambda: self._obs.close())
        self._pipeline.start()
        self._resources.callback(self._pipeline.stop)
        try:
            self._hotkey.start()
        except HotkeyRegistrationError:
            self._notice = {"id": monotonic(), "status": "hotkey_error"}
        else:
            self._hotkey_registered = True
            self._resources.callback(self._hotkey.stop)
        self._start_twitch()
        self._achievements.start()
        self._resources.callback(self._achievements.stop)
        worker = Thread(target=self._monitor, name="streammark-obs-monitor")
        worker.start()
        self._resources.callback(self._stop_monitor, worker)

    def stop(self) -> None:
        self._resources.close()

    def _start_twitch(self) -> None:
        if not self._twitch_client_id:
            return
        settings = TwitchSettings(
            client_id=self._twitch_client_id, broadcaster_login="unconfigured"
        )
        self._oauth = TwitchOAuthClient(settings)
        self._auth = TwitchAuthManager(settings, self._oauth, TwitchTokenStore(settings.client_id))
        helix = TwitchHelixClient(settings, login_for_token=self._auth.login_for_token)
        covers = TwitchCoverCache(settings, self._cache_path)
        self._resources.callback(self._oauth.close)
        self._resources.callback(helix.close)
        self._resources.callback(covers.close)
        metadata = TwitchMetadataService(
            settings, self._auth, helix, covers, self._database, self._sessions, self._selection
        )
        metadata.start()
        self._metadata = metadata
        self._resources.callback(metadata.stop)

    def _monitor(self) -> None:
        while not self._stop.is_set():
            try:
                with self._obs_operations:
                    sample = self._obs.get_stream_status()
                    observation = self._sessions.observe(sample)
                    self._sample = sample
                steam = self.saved_settings.steam
                if steam.automatic_achievements and steam.steam_id:
                    metadata = self._selection.snapshot()
                    game = metadata.game_context
                    self._achievements.observe(
                        sample,
                        observation.stream.id if observation.stream else None,
                        game,
                        steam.steam_id,
                        steam.language,
                        reliable_game=game.source is GameSource.MANUAL
                        or (not metadata.is_stale and metadata.last_error_type is None),
                    )
                else:
                    self._achievements.observe(
                        None, None, GameContext(None, GameSource.UNKNOWN), "", ""
                    )
            except (ObsUnavailableError, ObsProtocolError):
                self._sample = None
                self._achievements.observe(
                    None, None, GameContext(None, GameSource.UNKNOWN), "", ""
                )
            except (SQLAlchemyError, LookupError) as error:
                logger.error("OBS session update failed ({})", type(error).__name__)
            self._obs_state = self._obs.state.value
            self._stop.wait(2)

    def _stop_monitor(self, worker: Thread) -> None:
        self._stop.set()
        worker.join()

    def _on_result(self, result: CaptureResult) -> None:
        self._notice = {"id": monotonic(), "status": result.status.value}

    def _set_achievement_notice(self) -> None:
        self._notice = {"id": monotonic(), "status": "steam_achievement_saved"}

    def _steam_recovery_account(self) -> str | None:
        steam = self.saved_settings.steam
        return (steam.steam_id or None) if steam.automatic_achievements else None

    def _on_submission(self, status: SubmissionStatus) -> None:
        if status is not SubmissionStatus.QUEUED:
            self._notice = {"id": monotonic(), "status": status.value}

    def capture(self, request: CaptureRequest) -> CaptureResult:
        with self._obs_operations:
            return self._capture.capture(request)

    def submit_capture(self) -> JsonObject:
        submission = self._pipeline.submit()
        self._on_submission(submission.status)
        return {"status": submission.status.value}

    def state(self) -> UiRuntimeState:
        sample = self._sample
        metadata = self._selection.snapshot()
        session = self._sessions.current_stream
        active = bool(sample and sample.output_active and not sample.output_reconnecting)
        twitch = "disconnected"
        if metadata.updated_at is not None:
            twitch = "stale" if metadata.is_stale or metadata.last_error_type else "connected"
        if metadata.last_error_type == "TwitchAuthenticationRequiredError":
            twitch = "auth_required"
        elif metadata.last_error_type == "SecureStorageUnavailableError":
            twitch = "keyring_unavailable"
        return UiRuntimeState(
            obs_status=self._obs_state,
            twitch_status=twitch,
            steam_status="connected" if self.saved_settings.steam.steam_id else "disconnected",
            steam_automatic=self.saved_settings.steam.automatic_achievements,
            steam_account_id=self.saved_settings.steam.steam_id,
            current_stream_id=session.id if session and active else None,
            current_duration_ms=sample.output_duration_ms if sample and active else 0,
            hotkey=self.settings.hotkey.replace("<", "").replace(">", "").upper(),
            can_capture=active and self._pipeline.running,
            current_game_id=metadata.game_context.game_id,
            notification=self._notice,
            hotkey_registered=self._hotkey_registered,
        )

    def action(self, action: str, payload: JsonObject) -> JsonObject:
        handlers: dict[str, Callable[[JsonObject], JsonObject]] = {
            "preferences": lambda _: self.saved_settings.model_dump(
                exclude={"twitch_client_id", "twitch_login", "steam", "obs_uses_password"}
            ),
            "steam-overlay-path": lambda _: {"path": str(self._overlay.path.absolute())},
            "setup-status": lambda _: self._setup_status(),
            "setup-obs": self._connect_obs,
            "save-preferences": self._save_settings,
            "test-obs": self._test_obs,
            "steam-account": lambda _: {"connected": bool(self.saved_settings.steam.steam_id)},
            "steam-automatic": self._set_automatic_achievements,
            "steam-automatic-status": lambda _: {
                "enabled": self.saved_settings.steam.automatic_achievements,
            },
            "steam-link-game": self._link_steam_game,
            "twitch-start": lambda _: self._begin_auth(),
            "twitch-poll": lambda _: self._poll_auth(),
            "twitch-logout": lambda _: self._logout(),
            "twitch-account": lambda _: {
                "connected": self._auth is not None and self._auth.has_authorization(),
            },
        }
        handler = handlers.get(action)
        if handler is None:
            raise LookupError("Ação indisponível.")
        with self._actions:
            return handler(payload)

    def _setup_status(self) -> JsonObject:
        settings = self.saved_settings
        steam_id = settings.steam.steam_id
        steam_key = None
        try:
            steam_key = SteamKeyStore(steam_id).load() if steam_id else None
        except SecureStorageUnavailableError:
            logger.warning("Steam credential store unavailable during setup")
        obs = settings.obs_uses_password is False
        try:
            password = ObsPasswordStore(settings.obs_host, settings.obs_port).load()
            if settings.obs_uses_password is not False:
                obs = bool(password)
            if settings.obs_uses_password is None:
                active_endpoint = (settings.obs_host, settings.obs_port) == self._obs_endpoint
                obs = obs or (active_endpoint and self._sample is not None)
                if obs:
                    try:
                        self._write_settings(
                            settings.model_copy(update={"obs_uses_password": bool(password)})
                        )
                    except OSError as error:
                        logger.warning(
                            "OBS setup status could not be saved ({})", type(error).__name__
                        )
        except SecureStorageUnavailableError:
            logger.warning("OBS credential store unavailable during setup")

        twitch = False
        if self._auth is not None:
            try:
                twitch = self._auth.has_authorization()
                if twitch:
                    self._auth.access_token()
            except TwitchAuthenticationRequiredError:
                twitch = False
            except TwitchError as error:
                logger.debug("Twitch setup check deferred ({})", type(error).__name__)
        return {
            "steam": bool(steam_key),
            "steam_needs_key": bool(steam_id and not steam_key),
            "twitch": twitch,
            "obs": obs,
        }

    def _save_settings(self, payload: JsonObject) -> JsonObject:
        password = payload.pop("password", None)
        settings = DesktopSettings.model_validate(
            {
                **self.saved_settings.model_dump(),
                **payload,
                "twitch_client_id": self.saved_settings.twitch_client_id,
                "twitch_login": self.saved_settings.twitch_login,
                "steam": self.saved_settings.steam,
            }
        )
        try:
            if not keyboard.HotKey.parse(settings.hotkey):
                raise ValueError
        except ValueError:
            raise ValueError("Atalho inválido. Exemplo: <ctrl>+<f9>.") from None
        if password is not None:
            if not isinstance(password, str):
                raise ValueError("Senha inválida.")
            ObsPasswordStore(settings.obs_host, settings.obs_port).save(password)
            if password:
                settings = settings.model_copy(update={"obs_uses_password": True})
        if password is None and (settings.obs_host, settings.obs_port) != (
            self.saved_settings.obs_host,
            self.saved_settings.obs_port,
        ):
            settings = settings.model_copy(update={"obs_uses_password": None})
        self._write_settings(settings)
        restart_required = (
            password is not None
            or settings.hotkey != self.settings.hotkey
            or (settings.obs_host, settings.obs_port) != self._obs_endpoint
        )
        return {"restart_required": restart_required}

    def _write_settings(self, settings: DesktopSettings) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as output:
                temporary = Path(output.name)
                output.write(settings.model_dump_json(indent=2))
            temporary.replace(self._path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.saved_settings = settings

    def connect_steam(self, steam_id: str) -> bool:
        """Persist the account verified by OpenID and provision its Windows vault entry."""
        settings = SteamSettings.model_validate(
            {**self.saved_settings.steam.model_dump(), "steam_id": steam_id}
        )
        try:
            if getattr(sys, "frozen", False):
                environment = SteamEnvironment(  # type: ignore[call-arg]
                    _env_file=Path(sys.executable).with_name(".env")
                )
            else:
                environment = SteamEnvironment()
            key = (
                environment.web_api_key.get_secret_value()
                if environment.web_api_key is not None
                else bundled_environment().get("STREAMMARK_STEAM_WEB_API_KEY", "")
            ).strip()
            with self._actions:
                if key:
                    if not re.fullmatch(r"[0-9a-fA-F]{32}", key):
                        logger.warning("Steam key rejected: invalid format")
                        return False
                    SteamKeyStore(steam_id).save(key)
                self._write_settings(self.saved_settings.model_copy(update={"steam": settings}))
                self._achievements.suspend()
        except (OSError, ValueError, SecureStorageUnavailableError) as error:
            logger.warning("Failed to save Steam account ({})", type(error).__name__)
            return False
        return True

    def _set_automatic_achievements(self, payload: JsonObject) -> JsonObject:
        enabled = payload.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("Preferência Steam inválida.")
        steam = self.saved_settings.steam
        self._write_settings(
            self.saved_settings.model_copy(
                update={"steam": steam.model_copy(update={"automatic_achievements": enabled})}
            )
        )
        if not enabled:
            self._achievements.suspend()
        return {"enabled": enabled}

    def _detect_steam_app(self) -> JsonObject:
        steam = self.saved_settings.steam
        if not steam.steam_id:
            return {"error": "Conecte a sua conta Steam em Configurações."}
        try:
            key = SteamKeyStore(steam.steam_id).load()
            if not key:
                return {"error": "Chave Steam ausente no cofre. Conecte a conta novamente."}
            with httpx.Client() as http:
                profile = SteamClient(http, key).profile(steam.steam_id)
        except SteamError as error:
            return {"error": str(error)}
        app_id = profile.gameid or ""
        if not re.fullmatch(r"[1-9][0-9]{0,9}", app_id) or int(app_id) >= 2**32:
            return {"error": "Nenhum jogo visível na Steam. Confira a atividade e a privacidade."}
        return {"app_id": int(app_id), "name": profile.gameextrainfo}

    def _link_steam_game(self, payload: JsonObject) -> JsonObject:
        game_id = UUID(str(payload.get("game_id")))
        detected = self._detect_steam_app()
        if "error" in detected:
            return detected
        app_id = detected["app_id"]
        with self._database.transaction() as session:
            if GameRepository(session).get(game_id) is None:
                raise LookupError("Jogo não encontrado.")
            mapping = session.get(SteamGameMapping, game_id)
            if mapping is not None:
                mapping.app_id = app_id
            else:
                session.add(SteamGameMapping(game_id=game_id, app_id=app_id))
        self._achievements.suspend()
        return detected

    def _test_obs(self, payload: JsonObject) -> JsonObject:
        return self._probe_obs(payload, apply=False)

    def _connect_obs(self, payload: JsonObject) -> JsonObject:
        return self._probe_obs(payload, apply=True)

    def _probe_obs(self, payload: JsonObject, *, apply: bool) -> JsonObject:
        settings = ObsSettings.model_validate(
            {"host": payload.get("obs_host"), "port": payload.get("obs_port")}
        )
        password = payload.get("password")
        if password is None:
            password = ObsPasswordStore(settings.host, settings.port).load()
        if not isinstance(password, str):
            raise ValueError("Senha inválida.")
        obs = ObsConnectionManager(settings, password)
        try:
            sample = obs.get_stream_status()
            if apply:
                if "password" in payload:
                    ObsPasswordStore(settings.host, settings.port).save(password)
                self._write_settings(
                    self.saved_settings.model_copy(
                        update={
                            "obs_host": settings.host,
                            "obs_port": settings.port,
                            "obs_uses_password": bool(password),
                        }
                    )
                )
                with self._obs_operations:
                    self._obs.close()
                    self._obs = obs
                    self._obs_endpoint = (settings.host, settings.port)
                    self._capture = CaptureService(
                        obs, self._sessions, game_provider=self._selection
                    )
                    self._sample = None
        finally:
            if self._obs is not obs:
                obs.close()
        return {"active": sample.output_active}

    def _begin_auth(self) -> JsonObject:
        if self._oauth is None:
            return {"configured": False}
        authorization = self._oauth.begin_device_authorization()
        url = urlsplit(authorization.verification_uri)
        if (url.scheme, url.netloc, url.path) != ("https", "www.twitch.tv", "/activate"):
            raise ValueError("Endereço de autorização Twitch inválido.")
        self._authorization = authorization
        self._poll_interval = authorization.interval_seconds
        self._next_poll = monotonic() + self._poll_interval
        return {
            "configured": True,
            "code": authorization.user_code,
            "url": authorization.verification_uri,
            "interval": self._poll_interval,
        }

    def _poll_auth(self) -> JsonObject:
        if self._authorization is None or self._oauth is None or self._auth is None:
            return {"status": "expired"}
        if monotonic() < self._next_poll:
            return {"status": "pending", "interval": self._poll_interval}
        result = self._oauth.poll_device_token(self._authorization)
        if result.status is DeviceTokenStatus.SLOW_DOWN:
            self._poll_interval += 5
        self._next_poll = monotonic() + self._poll_interval
        if result.token is not None:
            if self._metadata is not None:
                self._metadata.stop()
            try:
                self._auth.install_token(result.token)
                self._selection.clear_cache()
            finally:
                if self._metadata is not None:
                    self._metadata.start()
        if result.status not in {DeviceTokenStatus.PENDING, DeviceTokenStatus.SLOW_DOWN}:
            self._authorization = None
        return {"status": result.status.value, "interval": self._poll_interval}

    def _logout(self) -> JsonObject:
        self._authorization = None
        if self._metadata is not None:
            self._metadata.stop()
        if self._auth is not None:
            try:
                self._auth.logout()
            finally:
                self._selection.clear_cache()
                if self._metadata is not None:
                    self._metadata.start()
        return {}
