"""Typed Steam Web API responses and sanitized failures."""

from typing import cast

import httpx
from pydantic import BaseModel, Field, ValidationError


class SteamError(RuntimeError):
    """Failure with a stable diagnostic safe to show in the desktop UI."""

    def __init__(self, code: str, message: str, *, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        self.operation: str | None = None
        self.app_id: int | None = None
        self.http_status: int | None = None
        self.transport_error: str | None = None


class SteamProfile(BaseModel):
    steamid: str
    personaname: str
    gameid: str | None = None
    gameextrainfo: str | None = None


class SteamAchievement(BaseModel):
    apiname: str = Field(min_length=1)
    name: str | None = None
    achieved: int = Field(strict=True, ge=0, le=1)
    unlocktime: int | None = Field(default=None, strict=True, ge=0)


class SteamAchievementDefinition(BaseModel):
    name: str = Field(min_length=1)
    display_name: str | None = Field(default=None, alias="displayName")
    description: str | None = None
    icon: str | None = None
    icongray: str | None = None
    hidden: int = Field(default=0, ge=0, le=1)


class _Profiles(BaseModel):
    players: list[SteamProfile]


class _PlayerStats(BaseModel):
    success: bool = Field(strict=True)
    steam_id: str = Field(alias="steamID")
    achievements: list[SteamAchievement]


class _GameStats(BaseModel):
    achievements: list[SteamAchievementDefinition]


def _invalid_response(operation: str | None = None, app_id: int | None = None) -> SteamError:
    failure = SteamError(
        "invalid_response", "A Steam retornou uma resposta inválida ou incompleta."
    )
    failure.operation = operation
    failure.app_id = app_id
    if operation is not None:
        failure.http_status = 200
    return failure


class SteamClient:
    """Reuse a caller-owned HTTP client for requests to the public Steam API."""

    def __init__(self, client: httpx.Client, key: str) -> None:
        self._client = client
        self._key = key

    def profile(self, steam_id: str) -> SteamProfile:
        data = self._get("ISteamUser/GetPlayerSummaries/v2", {"steamids": steam_id}, profile=True)
        try:
            profiles = _Profiles.model_validate(data.get("response"))
        except ValidationError:
            raise _invalid_response("GetPlayerSummaries") from None
        for player in profiles.players:
            if player.steamid == steam_id:
                return player
        failure = SteamError(
            "profile_unavailable", "Perfil Steam inacessível ou SteamID64 inexistente."
        )
        failure.operation = "GetPlayerSummaries"
        failure.http_status = 200
        raise failure

    def achievements(self, steam_id: str, app_id: int, language: str) -> list[SteamAchievement]:
        data = self._get(
            "ISteamUserStats/GetPlayerAchievements/v1",
            {"steamid": steam_id, "appid": app_id, "l": language},
        )
        stats = data.get("playerstats")
        if isinstance(stats, dict) and stats.get("success") is False:
            try:
                _raise_stats_error(stats.get("error"))
            except SteamError as error:
                error.operation = "GetPlayerAchievements"
                error.app_id = app_id
                error.http_status = 200
                raise
        try:
            result = _PlayerStats.model_validate(stats)
        except ValidationError:
            raise _invalid_response("GetPlayerAchievements", app_id) from None
        if result.steam_id != steam_id:
            raise _invalid_response("GetPlayerAchievements", app_id)
        return result.achievements

    def schema(self, app_id: int, language: str) -> list[SteamAchievementDefinition]:
        definitions = self._schema(app_id, language)
        if language == "english" or all(item.display_name for item in definitions):
            return definitions
        try:
            english = {item.name: item for item in self._schema(app_id, "english")}
        except SteamError:
            return definitions
        return [
            item.model_copy(update={"display_name": english[item.name].display_name})
            if not item.display_name and item.name in english
            else item
            for item in definitions
        ]

    def _schema(self, app_id: int, language: str) -> list[SteamAchievementDefinition]:
        data = self._get("ISteamUserStats/GetSchemaForGame/v2", {"appid": app_id, "l": language})
        game = data.get("game")
        if game == {}:
            raise _unsupported_game()
        if not isinstance(game, dict):
            raise _invalid_response()
        try:
            return _GameStats.model_validate(game.get("availableGameStats")).achievements
        except ValidationError:
            raise _invalid_response() from None

    def _get(
        self, path: str, params: dict[str, str | int], *, profile: bool = False
    ) -> dict[str, object]:
        operation = path.split("/")[1]
        app_id = params.get("appid")
        try:
            response = self._client.get(
                f"https://api.steampowered.com/{path}/",
                params=params,
                headers={"x-webapi-key": self._key},
                follow_redirects=False,
                timeout=5.0,
            )
        except httpx.HTTPError as error:
            failure = SteamError(
                "unavailable", "Não foi possível alcançar a Steam. Tente novamente."
            )
            failure.operation = operation
            failure.app_id = app_id if isinstance(app_id, int) else None
            failure.transport_error = type(error).__name__
            raise failure from None
        try:
            return self._read_response(response, profile=profile)
        except SteamError as error:
            error.operation = operation
            error.app_id = app_id if isinstance(app_id, int) else None
            error.http_status = response.status_code
            raise

    @staticmethod
    def _read_response(response: httpx.Response, *, profile: bool) -> dict[str, object]:
        status = response.status_code
        if status == 401 or (status == 403 and profile):
            raise SteamError("invalid_credentials", "A Steam recusou a chave Web API pessoal.")
        if status == 429 or status >= 500:
            retry_after = response.headers.get("Retry-After", "")
            raise SteamError(
                "unavailable",
                "A Steam está temporariamente indisponível. Tente mais tarde.",
                retry_after_seconds=int(retry_after)
                if retry_after.isascii() and retry_after.isdigit()
                else None,
            )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if status == 403:
            raise SteamError(
                "data_unavailable", "A Steam recusou o acesso. Confira a privacidade dos jogos."
            )
        if status == 400 and isinstance(payload, dict):
            stats = payload.get("playerstats")
            if isinstance(stats, dict) and stats.get("success") is False:
                _raise_stats_error(stats.get("error"))
        if status == 404 and not profile:
            raise _unsupported_game()
        if status != 200 or not isinstance(payload, dict):
            raise _invalid_response()
        return cast(dict[str, object], payload)


def _unsupported_game() -> SteamError:
    return SteamError("unsupported_game", "Jogo não encontrado ou sem suporte a conquistas.")


def _raise_stats_error(raw: object) -> None:
    message = raw.strip().casefold() if isinstance(raw, str) else ""
    if "private" in message or "not owned" in message:
        raise SteamError(
            "data_unavailable", "Conquistas inacessíveis. Confira a privacidade e a biblioteca."
        )
    if message in {"requested app has no stats", "invalid appid", "app not found"}:
        raise _unsupported_game()
    raise _invalid_response()
