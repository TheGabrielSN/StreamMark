"""Typed non-sensitive application settings."""

import sys
from collections.abc import Mapping
from importlib import import_module
from string import Formatter
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_TXT_TEMPLATE = "{timestemp} - {conquista} - {nome}"
TXT_TEMPLATE_FIELDS = {"nome", "timestemp", "data", "hora", "conquista"}
DEFAULT_OVERLAY_TEMPLATE = "{nome} · Conquistas {obtidas}/{total}"
OVERLAY_TEMPLATE_FIELDS = {"nome", "obtidas", "total"}


def bundled_environment() -> Mapping[str, str]:
    """Read defaults compiled into an explicitly configured Windows build."""
    if not getattr(sys, "frozen", False):
        return {}
    name = "_streammark_build_environment"
    try:
        module = import_module(name)
    except ModuleNotFoundError as error:
        if error.name != name:
            raise
        return {}
    return cast(Mapping[str, str], module.VALUES)


class TwitchEnvironment(BaseSettings):
    """Public application identifier supplied by the environment or local .env."""

    model_config = SettingsConfigDict(
        env_prefix="STREAMMARK_TWITCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        str_strip_whitespace=True,
        env_ignore_empty=True,
    )

    client_id: str = ""


class ObsSettings(BaseModel):
    """OBS WebSocket connection and retry settings.

    The password is intentionally absent: composition must obtain it from the
    operating-system credential store and pass it directly to the adapter.
    """

    model_config = ConfigDict(frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=4455, ge=1, le=65535)
    timeout_seconds: float = Field(default=3.0, gt=0)
    initial_backoff_seconds: float = Field(default=1.0, gt=0)
    max_backoff_seconds: float = Field(default=30.0, gt=0)


class CaptureSettings(BaseModel):
    """Global hotkey, debounce, queue, and worker settings."""

    model_config = ConfigDict(frozen=True)

    hotkey: str = Field(default="<f9>", min_length=1)
    debounce_ms: int = Field(default=500, ge=0)
    queue_capacity: int = Field(default=32, ge=1)
    worker_poll_seconds: float = Field(default=0.05, gt=0, le=1)
    shutdown_timeout_seconds: float = Field(default=5.0, gt=0)


class TwitchSettings(BaseModel):
    """Non-sensitive Twitch API, cache, and public OAuth settings."""

    model_config = ConfigDict(frozen=True)

    client_id: str = Field(min_length=1)
    broadcaster_login: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    timeout_seconds: float = Field(default=5.0, gt=0)
    refresh_interval_seconds: float = Field(default=30.0, gt=0)
    stale_after_seconds: float = Field(default=60.0, gt=0)
    validation_interval_seconds: float = Field(default=3600.0, gt=0)
    cover_width: int = Field(default=285, ge=1)
    cover_height: int = Field(default=380, ge=1)
    max_cover_bytes: int = Field(default=5 * 1024 * 1024, ge=1)


class SteamSettings(BaseModel):
    """Local profile and language for Steam connection checks."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    steam_id: str = Field(default="", pattern=r"^(?:[1-9][0-9]{16}|)$")
    language: str = Field(default="brazilian", pattern=r"^(portuguese|brazilian|english)$")
    automatic_achievements: bool = True


class SteamEnvironment(BaseSettings):
    """Read a local Steam key for import into the OS credential store."""

    model_config = SettingsConfigDict(
        env_prefix="STREAMMARK_STEAM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )
    web_api_key: SecretStr | None = None


class DesktopSettings(BaseModel):
    """Preferences persisted locally without credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    obs_host: str = Field(default="127.0.0.1", min_length=1, max_length=255)
    obs_port: int = Field(default=4455, ge=1, le=65535)
    obs_uses_password: bool | None = None
    hotkey: str = Field(default="<f9>", min_length=1, max_length=100)
    twitch_client_id: str = Field(default="", max_length=100)
    twitch_login: str = Field(default="", max_length=100)
    close_to_tray: bool = True
    sound: bool = False
    steam: SteamSettings = Field(default_factory=SteamSettings)
    txt_template: str = Field(default=DEFAULT_TXT_TEMPLATE, min_length=1, max_length=500)
    steam_overlay_template: str = Field(
        default=DEFAULT_OVERLAY_TEMPLATE, min_length=1, max_length=500
    )

    @field_validator("steam_overlay_template")
    @classmethod
    def validate_steam_overlay_template(cls, value: str) -> str:
        if len(value.splitlines()) != 1 or any(
            name is not None and (name not in OVERLAY_TEMPLATE_FIELDS or spec or conversion)
            for _, name, spec, conversion in Formatter().parse(value)
        ):
            raise ValueError("Use uma linha com os campos {nome}, {obtidas} e {total}.")
        return value

    @field_validator("txt_template")
    @classmethod
    def validate_txt_template(cls, value: str) -> str:
        if any(
            name is not None and (name not in TXT_TEMPLATE_FIELDS or spec or conversion)
            for _, name, spec, conversion in Formatter().parse(value)
        ):
            raise ValueError("Campo desconhecido no padrão do TXT.")
        if len(value.splitlines()) != 1:
            raise ValueError("O padrão do TXT deve ter uma linha.")
        return value
