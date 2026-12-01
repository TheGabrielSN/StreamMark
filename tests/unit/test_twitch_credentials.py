"""Tests for protected Twitch token persistence."""

import json

import pytest

from streammark.domain import SecureStorageUnavailableError, TwitchToken
from streammark.integrations.credentials import TwitchTokenStore


class FakeCredentialBackend:
    def __init__(self, *, secure: bool = True) -> None:
        self.secure = secure
        self.value: str | None = None

    def is_secure(self) -> bool:
        return self.secure

    def get_password(self, service: str, username: str) -> str | None:
        assert service == "StreamMark.Twitch"
        assert username == "oauth:client-id"
        return self.value

    def set_password(self, service: str, username: str, password: str) -> None:
        assert service == "StreamMark.Twitch"
        assert username == "oauth:client-id"
        self.value = password

    def delete_password(self, service: str, username: str) -> None:
        assert service == "StreamMark.Twitch"
        assert username == "oauth:client-id"
        self.value = None


def test_token_pair_round_trips_as_one_keyring_secret() -> None:
    backend = FakeCredentialBackend()
    store = TwitchTokenStore("client-id", backend=backend)
    token = TwitchToken("access", "refresh", ("scope:a",))

    assert store.load() is None
    store.save(token)

    assert store.load() == token
    assert backend.value is not None
    payload = json.loads(backend.value)
    assert payload == {
        "access_token": "access",
        "refresh_token": "refresh",
        "scopes": ["scope:a"],
    }

    store.clear()
    assert store.load() is None


def test_token_store_refuses_insecure_or_corrupt_storage() -> None:
    insecure = TwitchTokenStore("client-id", backend=FakeCredentialBackend(secure=False))
    with pytest.raises(SecureStorageUnavailableError, match="secure Keyring"):
        insecure.save(TwitchToken("access", "refresh"))

    backend = FakeCredentialBackend()
    backend.value = "not-json"
    corrupt = TwitchTokenStore("client-id", backend=backend)
    with pytest.raises(SecureStorageUnavailableError, match="invalid"):
        corrupt.load()
