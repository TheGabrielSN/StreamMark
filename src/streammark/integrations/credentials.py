"""Secure Twitch token persistence through the operating-system Keyring."""

import json
from collections.abc import Callable
from typing import Protocol, cast

import keyring
from keyring.backend import KeyringBackend
from keyring.errors import KeyringError, PasswordDeleteError

from streammark.domain import SecureStorageUnavailableError, TwitchToken


class _CredentialBackend(Protocol):
    def is_secure(self) -> bool: ...

    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class _SystemKeyringBackend:
    def is_secure(self) -> bool:
        backend = keyring.get_keyring()
        priority = getattr(backend, "priority", 0)
        return isinstance(priority, int | float) and priority > 0

    def get_password(self, service: str, username: str) -> str | None:
        return keyring.get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        keyring.set_password(service, username, password)

    def delete_password(self, service: str, username: str) -> None:
        keyring.delete_password(service, username)


class TwitchTokenStore:
    """Store the rotating token pair as one protected Keyring secret."""

    _SERVICE = "StreamMark.Twitch"

    def __init__(
        self,
        client_id: str,
        *,
        backend: _CredentialBackend | None = None,
    ) -> None:
        self._username = f"oauth:{client_id}"
        self._backend = backend or _SystemKeyringBackend()

    def load(self) -> TwitchToken | None:
        """Load and validate the token pair without plaintext fallback."""
        self._require_secure_backend()
        try:
            serialized = self._backend.get_password(self._SERVICE, self._username)
        except KeyringError as error:
            raise SecureStorageUnavailableError("Unable to read Twitch credentials") from error
        if serialized is None:
            return None
        try:
            payload = json.loads(serialized)
            return TwitchToken(
                access_token=str(payload["access_token"]),
                refresh_token=str(payload["refresh_token"]),
                scopes=tuple(str(scope) for scope in payload.get("scopes", [])),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise SecureStorageUnavailableError("Stored Twitch credentials are invalid") from error

    def save(self, token: TwitchToken) -> None:
        """Replace access and refresh tokens together in secure storage."""
        self._require_secure_backend()
        serialized = json.dumps(
            {
                "access_token": token.access_token,
                "refresh_token": token.refresh_token,
                "scopes": list(token.scopes),
            },
            separators=(",", ":"),
        )
        try:
            self._backend.set_password(self._SERVICE, self._username, serialized)
        except KeyringError as error:
            raise SecureStorageUnavailableError("Unable to store Twitch credentials") from error

    def clear(self) -> None:
        """Remove Twitch credentials from Keyring when present."""
        self._require_secure_backend()
        try:
            self._backend.delete_password(self._SERVICE, self._username)
        except PasswordDeleteError:
            return
        except KeyringError as error:
            raise SecureStorageUnavailableError("Unable to delete Twitch credentials") from error

    def _require_secure_backend(self) -> None:
        if not self._backend.is_secure():
            raise SecureStorageUnavailableError("No secure Keyring backend is available")


class ObsPasswordStore:
    """Keep the OBS credential in the OS store, scoped to its endpoint."""

    def __init__(self, host: str, port: int) -> None:
        self._account = f"{host}:{port}"

    def load(self) -> str:
        return self._access(None)

    def save(self, password: str) -> None:
        self._access(password)

    def _access(self, password: str | None) -> str:
        backend = _SystemKeyringBackend()
        service = "StreamMark.OBS"
        try:
            if not backend.is_secure():
                raise SecureStorageUnavailableError("Cofre de credenciais indisponível.")
            if password is None:
                return backend.get_password(service, self._account) or ""
            if password:
                backend.set_password(service, self._account, password)
            elif backend.get_password(service, self._account) is not None:
                backend.delete_password(service, self._account)
        except KeyringError as error:
            raise SecureStorageUnavailableError(
                "Falha ao acessar o cofre de credenciais."
            ) from error
        return ""


class SteamKeyStore:
    """Store a personal Steam key in Windows Credential Manager by SteamID64."""

    _SERVICE = "StreamMark.Steam"

    def __init__(self, steam_id: str) -> None:
        self._steam_id = steam_id

    def load(self) -> str | None:
        return self._access()

    def save(self, key: str) -> None:
        self._access(key)

    def _access(self, key: str | None = None) -> str | None:
        try:
            from keyring.backends.Windows import WinVaultKeyring

            backend = cast(Callable[[], KeyringBackend], WinVaultKeyring)()
            if backend.priority <= 0:
                raise RuntimeError("Windows vault not available")
            if key is None:
                return backend.get_password(self._SERVICE, self._steam_id)
            if key:
                backend.set_password(self._SERVICE, self._steam_id, key)
            elif backend.get_password(self._SERVICE, self._steam_id) is not None:
                backend.delete_password(self._SERVICE, self._steam_id)
        except (ImportError, OSError, KeyringError, RuntimeError):
            raise SecureStorageUnavailableError(
                "Cofre de credenciais Steam indisponível."
            ) from None
        return None
