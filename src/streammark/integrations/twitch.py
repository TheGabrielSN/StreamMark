"""Twitch Helix client and local cover-image cache."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx

from streammark.core.config import TwitchSettings
from streammark.domain import (
    TwitchAuthenticationRequiredError,
    TwitchGame,
    TwitchRateLimitedError,
    TwitchStream,
    TwitchUnauthorizedError,
    TwitchUnavailableError,
)


class TwitchHelixClient:
    """Read current stream and game metadata from Twitch Helix."""

    _BASE_URL = "https://api.twitch.tv/helix"

    def __init__(
        self,
        settings: TwitchSettings,
        *,
        client: httpx.Client | None = None,
        login_for_token: Callable[[str], str | None] | None = None,
    ) -> None:
        self._settings = settings
        self._client = client or httpx.Client(timeout=settings.timeout_seconds)
        self._owns_client = client is None
        self._login_for_token = login_for_token

    def get_stream(self, access_token: str) -> TwitchStream | None:
        """Return the configured broadcaster's current stream, if live."""
        login = (
            self._login_for_token(access_token)
            if self._login_for_token is not None
            else self._settings.broadcaster_login
        )
        if not login:
            raise TwitchAuthenticationRequiredError("No validated Twitch account")
        payload = self._get(
            "/streams",
            access_token=access_token,
            params={"user_login": login},
        )
        data = _data_list(payload)
        if not data:
            return None
        item = _object(data[0], "stream")
        try:
            return TwitchStream(
                id=str(item["id"]),
                user_id=str(item["user_id"]),
                user_login=str(item["user_login"]),
                game_id=str(item.get("game_id", "")),
                title=str(item.get("title", "")),
                started_at=_parse_utc_datetime(item["started_at"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TwitchUnavailableError("Invalid Twitch stream response") from error

    def get_game(self, game_id: str, access_token: str) -> TwitchGame | None:
        """Return one Twitch category by ID."""
        if not game_id:
            return None
        payload = self._get(
            "/games",
            access_token=access_token,
            params={"id": game_id},
        )
        data = _data_list(payload)
        if not data:
            return None
        item = _object(data[0], "game")
        try:
            return TwitchGame(
                id=str(item["id"]),
                name=str(item["name"]),
                box_art_url=str(item.get("box_art_url", "")),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TwitchUnavailableError("Invalid Twitch game response") from error

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _get(
        self,
        path: str,
        *,
        access_token: str,
        params: dict[str, str],
    ) -> dict[str, object]:
        try:
            response = self._client.get(
                f"{self._BASE_URL}{path}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Client-Id": self._settings.client_id,
                },
                params=params,
            )
        except httpx.RequestError as error:
            raise TwitchUnavailableError("Twitch Helix is unavailable") from error
        if response.status_code == 401:
            raise TwitchUnauthorizedError("Twitch rejected the access token")
        if response.status_code == 429:
            raise TwitchRateLimitedError(_rate_limit_reset(response))
        if response.status_code != 200:
            raise TwitchUnavailableError(f"Twitch Helix returned HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as error:
            raise TwitchUnavailableError("Twitch Helix returned invalid JSON") from error
        if not isinstance(payload, dict):
            raise TwitchUnavailableError("Twitch Helix returned a non-object response")
        return cast(dict[str, object], payload)


class TwitchCoverCache:
    """Download validated Twitch box art to the user's cache directory."""

    def __init__(
        self,
        settings: TwitchSettings,
        cache_dir: Path,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._cache_dir = cache_dir
        self._client = client or httpx.Client(timeout=settings.timeout_seconds)
        self._owns_client = client is None

    def download(self, game: TwitchGame) -> Path | None:
        """Cache a cover atomically, or return ``None`` when no URL exists."""
        if not game.box_art_url:
            return None
        if not game.id.isdigit():
            raise TwitchUnavailableError("Invalid Twitch game identifier for cover cache")
        url = game.box_art_url.replace("{width}", str(self._settings.cover_width)).replace(
            "{height}", str(self._settings.cover_height)
        )
        if not url.startswith("https://"):
            raise TwitchUnavailableError("Twitch cover URL must use HTTPS")
        content = bytearray()
        try:
            with self._client.stream("GET", url) as response:
                if response.status_code != 200:
                    raise TwitchUnavailableError(
                        f"Twitch cover returned HTTP {response.status_code}"
                    )
                if not response.headers.get("content-type", "").casefold().startswith("image/"):
                    raise TwitchUnavailableError("Twitch cover response is not an image")
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(content) + len(chunk) > self._settings.max_cover_bytes:
                        raise TwitchUnavailableError(
                            "Twitch cover exceeds the configured size limit"
                        )
                    content.extend(chunk)
        except httpx.RequestError as error:
            raise TwitchUnavailableError("Unable to download Twitch cover") from error

        self._cache_dir.mkdir(parents=True, exist_ok=True)
        destination = self.path_for(game.id)
        temporary = destination.with_suffix(".tmp")
        try:
            temporary.write_bytes(content)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return destination

    def path_for(self, twitch_game_id: str) -> Path:
        """Return the deterministic local path for one Twitch cover."""
        return self._cache_dir / f"{twitch_game_id}.img"

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def _data_list(payload: dict[str, object]) -> list[object]:
    data = payload.get("data")
    if not isinstance(data, list):
        raise TwitchUnavailableError("Twitch response is missing its data list")
    return data


def _object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TwitchUnavailableError(f"Invalid Twitch {label} object")
    return cast(dict[str, object], value)


def _parse_utc_datetime(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("Twitch datetime must be a string")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _rate_limit_reset(response: httpx.Response) -> datetime | None:
    raw_value = response.headers.get("Ratelimit-Reset")
    if raw_value is None:
        return None
    try:
        return datetime.fromtimestamp(int(raw_value), tz=UTC)
    except (ValueError, OSError):
        return None
