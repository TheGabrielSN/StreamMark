"""Public-client Twitch Device Code OAuth and token lifecycle."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import RLock
from time import monotonic
from typing import Protocol, cast

import httpx

from streammark.core.config import TwitchSettings
from streammark.domain import (
    DeviceAuthorization,
    DeviceTokenResult,
    DeviceTokenStatus,
    TokenValidation,
    TwitchAuthenticationRequiredError,
    TwitchToken,
    TwitchUnauthorizedError,
    TwitchUnavailableError,
)


class TwitchTokenStorage(Protocol):
    """Minimal secure token-storage contract used by the auth manager."""

    def load(self) -> TwitchToken | None: ...

    def save(self, token: TwitchToken) -> None: ...

    def clear(self) -> None: ...


class TwitchOAuthClient:
    """Perform individual, non-blocking OAuth requests for a public client."""

    _DEVICE_URL = "https://id.twitch.tv/oauth2/device"
    _TOKEN_URL = "https://id.twitch.tv/oauth2/token"
    _VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"

    def __init__(
        self,
        settings: TwitchSettings,
        *,
        client: httpx.Client | None = None,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._client = client or httpx.Client(timeout=settings.timeout_seconds)
        self._owns_client = client is None
        self._utc_clock = utc_clock

    def begin_device_authorization(self) -> DeviceAuthorization:
        """Start Device Code Grant and return the data shown by the UI."""
        response = self._post(
            self._DEVICE_URL,
            data={
                "client_id": self._settings.client_id,
                "scopes": " ".join(self._settings.scopes),
            },
        )
        if response.status_code != 200:
            status = response.status_code
            if status in {400, 401, 403}:
                raise TwitchUnauthorizedError(
                    f"A Twitch recusou o início da autorização (HTTP {status}). "
                    "Confira se o Client ID pertence a um aplicativo público."
                )
            raise TwitchUnavailableError(
                f"A Twitch não iniciou a autorização (HTTP {status}). Tente novamente."
            )
        payload = _json_object(response)
        try:
            expires_in = int(str(payload["expires_in"]))
            return DeviceAuthorization(
                device_code=str(payload["device_code"]),
                user_code=str(payload["user_code"]),
                verification_uri=str(payload["verification_uri"]),
                expires_at=self._utc_clock() + timedelta(seconds=expires_in),
                interval_seconds=int(str(payload["interval"])),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TwitchUnavailableError(
                "A Twitch retornou uma resposta de ativação inválida."
            ) from error

    def poll_device_token(self, authorization: DeviceAuthorization) -> DeviceTokenResult:
        """Perform one token poll; the caller schedules the next attempt."""
        if self._utc_clock() >= authorization.expires_at:
            return DeviceTokenResult(DeviceTokenStatus.EXPIRED)
        response = self._post(
            self._TOKEN_URL,
            data={
                "client_id": self._settings.client_id,
                "scopes": " ".join(self._settings.scopes),
                "device_code": authorization.device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
        )
        payload = _json_object(response)
        if response.status_code == 200:
            return DeviceTokenResult(DeviceTokenStatus.GRANTED, _parse_token(payload))
        message = str(payload.get("message", "")).casefold()
        if response.status_code == 400 and message == "authorization_pending":
            return DeviceTokenResult(DeviceTokenStatus.PENDING)
        if response.status_code == 400 and message == "slow_down":
            return DeviceTokenResult(DeviceTokenStatus.SLOW_DOWN)
        if "denied" in message or "access_denied" in message:
            return DeviceTokenResult(DeviceTokenStatus.DENIED)
        if "expired" in message or "invalid device code" in message:
            return DeviceTokenResult(DeviceTokenStatus.EXPIRED)
        raise TwitchUnavailableError(
            f"A Twitch não concluiu a autorização (HTTP {response.status_code}). "
            "Clique em Conectar com a Twitch para tentar novamente."
        )

    def refresh(self, refresh_token: str) -> TwitchToken:
        """Rotate a public-client refresh token without using a client secret."""
        response = self._post(
            self._TOKEN_URL,
            data={
                "client_id": self._settings.client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        )
        if response.status_code == 401:
            raise TwitchUnauthorizedError("Twitch rejected the refresh credentials")
        if response.status_code == 400:
            message = str(_json_object(response).get("message", "")).strip().casefold()
            if message in {"invalid refresh token", "refresh token expired", "invalid grant"}:
                raise TwitchUnauthorizedError("Twitch refresh token is invalid")
        if response.status_code != 200:
            raise TwitchUnavailableError(
                f"Não foi possível renovar a sessão Twitch (HTTP {response.status_code})."
            )
        return _parse_token(_json_object(response))

    def validate(self, access_token: str) -> TokenValidation:
        """Validate an access token as required for persistent OAuth sessions."""
        try:
            response = self._client.get(
                self._VALIDATE_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.RequestError as error:
            raise TwitchUnavailableError("Falha de conexão ao validar a conta Twitch.") from error
        if response.status_code == 401:
            raise TwitchUnauthorizedError("A Twitch rejeitou o token. Autorize a conta novamente.")
        if response.status_code != 200:
            raise TwitchUnavailableError(
                f"A Twitch não conseguiu validar a conta (HTTP {response.status_code})."
            )
        payload = _json_object(response)
        try:
            return TokenValidation(
                client_id=str(payload["client_id"]),
                login=_optional_string(payload.get("login")),
                user_id=_optional_string(payload.get("user_id")),
                scopes=_parse_scopes(payload.get("scopes")),
                expires_in=int(str(payload["expires_in"])),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TwitchUnavailableError("A Twitch retornou dados de conta inválidos.") from error

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _post(self, url: str, *, data: dict[str, str]) -> httpx.Response:
        try:
            return self._client.post(url, data=data)
        except httpx.RequestError as error:
            raise TwitchUnavailableError(
                "Falha de conexão com o serviço de autorização da Twitch."
            ) from error


class TwitchAuthManager:
    """Serialize validation and refresh of the rotating token pair."""

    def __init__(
        self,
        settings: TwitchSettings,
        oauth_client: TwitchOAuthClient,
        token_store: TwitchTokenStorage,
        *,
        monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        self._settings = settings
        self._oauth_client = oauth_client
        self._token_store = token_store
        self._monotonic_clock = monotonic_clock
        self._token: TwitchToken | None = None
        self._last_validated_at: float | None = None
        self._login: str | None = None
        self._rejected_refresh_token: str | None = None
        self._pending_persistence = False
        self._lock = RLock()

    def install_token(self, token: TwitchToken) -> None:
        """Validate and persist the account granted by Device Code Flow."""
        with self._lock:
            validation = self._oauth_client.validate(token.access_token)
            if validation.client_id != self._settings.client_id or not validation.login:
                raise TwitchAuthenticationRequiredError("Twitch account could not be validated")
            self._token_store.save(token)
            self._token = token
            self._rejected_refresh_token = None
            self._pending_persistence = False
            self._last_validated_at = self._monotonic_clock()
            self._login = validation.login

    def access_token(self) -> str:
        """Return a validated token, refreshing reactively when invalid."""
        with self._lock:
            token = self._load_token()
            now = self._monotonic_clock()
            if (
                self._last_validated_at is not None
                and now - self._last_validated_at < self._settings.validation_interval_seconds
            ):
                return token.access_token
            try:
                validation = self._oauth_client.validate(token.access_token)
            except TwitchUnauthorizedError:
                return self._reconnect(token)
            self._accept_validation(token, validation)
            return token.access_token

    def login_for_token(self, access_token: str) -> str | None:
        with self._lock:
            if self._token is not None and self._token.access_token == access_token:
                return self._login
            return None

    def force_refresh(self) -> str:
        """Rotate the token after Helix returns HTTP 401."""
        with self._lock:
            return self._reconnect(self._load_token())

    def _reconnect(self, token: TwitchToken) -> str:
        renewed = self._refresh(token)
        try:
            validation = self._oauth_client.validate(renewed.access_token)
        except TwitchUnauthorizedError as error:
            raise self._reject_authorization(renewed) from error
        self._accept_validation(renewed, validation)
        return renewed.access_token

    def _accept_validation(self, token: TwitchToken, validation: TokenValidation) -> None:
        if validation.client_id != self._settings.client_id or not validation.login:
            raise self._reject_authorization(token)
        self._last_validated_at = self._monotonic_clock()
        self._login = validation.login

    def _reject_authorization(self, token: TwitchToken) -> TwitchAuthenticationRequiredError:
        self._last_validated_at = None
        self._login = None
        self._rejected_refresh_token = token.refresh_token
        saved = self._token_store.load()
        if saved is None or saved.refresh_token == token.refresh_token:
            self.logout()
        return TwitchAuthenticationRequiredError("Twitch authorization must be renewed")

    def has_authorization(self) -> bool:
        """Check for a usable saved authorization without calling Twitch."""
        with self._lock:
            try:
                self._load_token()
            except TwitchAuthenticationRequiredError:
                return False
            return True

    def logout(self) -> None:
        """Clear both memory and secure storage."""
        with self._lock:
            self._token_store.clear()
            self._token = None
            self._rejected_refresh_token = None
            self._pending_persistence = False
            self._last_validated_at = None
            self._login = None

    def _load_token(self) -> TwitchToken:
        if self._token is None or self._rejected_refresh_token is not None:
            self._token = self._token_store.load()
        if self._token is None:
            raise TwitchAuthenticationRequiredError("Twitch authorization is required")
        if self._token.refresh_token == self._rejected_refresh_token:
            self.logout()
            raise TwitchAuthenticationRequiredError("Twitch authorization must be renewed")
        self._rejected_refresh_token = None
        self._persist_rotated_token()
        return self._token

    def _refresh(self, token: TwitchToken) -> TwitchToken:
        try:
            refreshed = self._oauth_client.refresh(token.refresh_token)
        except TwitchUnauthorizedError as error:
            self._last_validated_at = None
            self._login = None
            self._rejected_refresh_token = token.refresh_token
            latest = self._token_store.load()
            if latest is not None and latest.refresh_token != token.refresh_token:
                self._token = latest
                self._rejected_refresh_token = None
                return latest
            self.logout()
            raise TwitchAuthenticationRequiredError(
                "Twitch authorization must be renewed"
            ) from error
        self._token = refreshed
        self._last_validated_at = None
        self._login = None
        self._pending_persistence = True
        self._persist_rotated_token()
        return refreshed

    def _persist_rotated_token(self) -> None:
        # Public-client refresh tokens are single-use. Keep the new token in memory
        # if Keyring temporarily fails so the next attempt can save it.
        if self._pending_persistence and self._token is not None:
            self._token_store.save(self._token)
            self._pending_persistence = False


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        payload = response.json()
    except ValueError as error:
        raise TwitchUnavailableError("Twitch returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise TwitchUnavailableError("Twitch returned a non-object response")
    return cast(dict[str, object], payload)


def _parse_token(payload: dict[str, object]) -> TwitchToken:
    try:
        return TwitchToken(
            access_token=str(payload["access_token"]),
            refresh_token=str(payload["refresh_token"]),
            scopes=_parse_scopes(payload.get("scope")),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise TwitchUnavailableError("Invalid Twitch token response") from error


def _parse_scopes(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return tuple(value.split())
    if isinstance(value, list):
        return tuple(str(scope) for scope in value)
    raise ValueError("Invalid scope list")


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)
