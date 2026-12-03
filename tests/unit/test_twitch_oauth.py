"""Tests for Twitch public-client Device Code OAuth."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from streammark.core.config import TwitchSettings
from streammark.domain import (
    DeviceTokenStatus,
    SecureStorageUnavailableError,
    TwitchAuthenticationRequiredError,
    TwitchToken,
    TwitchUnavailableError,
)
from streammark.integrations.twitch_oauth import TwitchAuthManager, TwitchOAuthClient


def _settings() -> TwitchSettings:
    return TwitchSettings(
        client_id="public-client",
        broadcaster_login="streamer",
        scopes=("user:read:email",),
    )


def test_device_flow_is_non_blocking_and_never_sends_client_secret() -> None:
    now = datetime(2026, 7, 29, 22, tzinfo=UTC)
    requests: list[httpx.Request] = []
    token_polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_polls
        requests.append(request)
        form = parse_qs(request.content.decode(), keep_blank_values=True)
        assert "client_secret" not in form
        if request.url.path == "/oauth2/device":
            assert form == {
                "client_id": ["public-client"],
                "scopes": ["user:read:email"],
            }
            return httpx.Response(
                200,
                json={
                    "device_code": "device",
                    "user_code": "ABCDEFGH",
                    "verification_uri": "https://www.twitch.tv/activate",
                    "expires_in": 1800,
                    "interval": 5,
                },
            )
        token_polls += 1
        if token_polls == 1:
            return httpx.Response(400, json={"message": "authorization_pending"})
        return httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": "refresh",
                "scope": ["user:read:email"],
                "expires_in": 14400,
                "token_type": "bearer",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    oauth = TwitchOAuthClient(_settings(), client=client, utc_clock=lambda: now)

    authorization = oauth.begin_device_authorization()
    pending = oauth.poll_device_token(authorization)
    granted = oauth.poll_device_token(authorization)

    assert authorization.expires_at == now + timedelta(minutes=30)
    assert authorization.interval_seconds == 5
    assert pending.status is DeviceTokenStatus.PENDING
    assert granted.status is DeviceTokenStatus.GRANTED
    assert granted.token == TwitchToken("access", "refresh", ("user:read:email",))
    assert len(requests) == 3


def test_refresh_and_validation_follow_public_client_contract() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/validate":
            assert request.headers["Authorization"] == "Bearer access-2"
            return httpx.Response(
                200,
                json={
                    "client_id": "public-client",
                    "login": "streamer",
                    "user_id": "42",
                    "scopes": None,
                    "expires_in": 14000,
                },
            )
        form = parse_qs(request.content.decode())
        assert form["grant_type"] == ["refresh_token"]
        assert form["refresh_token"] == ["refresh-1"]
        assert "client_secret" not in form
        return httpx.Response(
            200,
            json={
                "access_token": "access-2",
                "refresh_token": "refresh-2",
                "scope": [],
                "expires_in": 14400,
            },
        )

    oauth = TwitchOAuthClient(
        _settings(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    refreshed = oauth.refresh("refresh-1")
    validation = oauth.validate(refreshed.access_token)

    assert refreshed == TwitchToken("access-2", "refresh-2")
    assert validation.client_id == "public-client"
    assert validation.login == "streamer"
    assert validation.scopes == ()


class FakeTokenStore:
    def __init__(self, token: TwitchToken | None) -> None:
        self.token = token
        self.saved: list[TwitchToken] = []
        self.clear_calls = 0

    def load(self) -> TwitchToken | None:
        return self.token

    def save(self, token: TwitchToken) -> None:
        self.token = token
        self.saved.append(token)

    def clear(self) -> None:
        self.token = None
        self.clear_calls += 1


def test_auth_manager_validates_hourly_and_rotates_after_invalid_access_token() -> None:
    validations = 0
    refreshes = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal validations, refreshes
        if request.url.path == "/oauth2/validate":
            validations += 1
            if request.headers["Authorization"] == "Bearer expired":
                return httpx.Response(401, json={"message": "invalid access token"})
            return httpx.Response(
                200,
                json={
                    "client_id": "public-client",
                    "login": "streamer",
                    "user_id": "42",
                    "scopes": [],
                    "expires_in": 14000,
                },
            )
        refreshes += 1
        return httpx.Response(
            200,
            json={
                "access_token": "fresh",
                "refresh_token": "rotated",
                "scope": [],
                "expires_in": 14400,
            },
        )

    clock = 100.0
    store = FakeTokenStore(TwitchToken("expired", "refresh"))
    oauth = TwitchOAuthClient(
        _settings(),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    manager = TwitchAuthManager(
        _settings(),
        oauth,
        store,
        monotonic_clock=lambda: clock,
    )

    assert manager.access_token() == "fresh"
    assert manager.access_token() == "fresh"
    assert manager.login_for_token("fresh") == "streamer"
    assert manager.login_for_token("expired") is None
    assert validations == 2
    assert refreshes == 1
    assert store.saved == [TwitchToken("fresh", "rotated")]
    manager.logout()
    assert manager.login_for_token("fresh") is None


def test_auth_manager_requires_authorization_when_store_is_empty() -> None:
    store = FakeTokenStore(None)
    oauth = TwitchOAuthClient(
        _settings(),
        client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))),
    )
    manager = TwitchAuthManager(_settings(), oauth, store)

    with pytest.raises(TwitchAuthenticationRequiredError):
        manager.access_token()


def test_refresh_rejection_removes_invalid_credentials_for_next_startup() -> None:
    replies = iter(
        [
            {"message": "temporarily unavailable"},
            {"message": "Invalid refresh token"},
        ]
    )
    token = TwitchToken("expired", "old-refresh")
    store = FakeTokenStore(token)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/validate":
            return httpx.Response(401)
        return httpx.Response(400, json=next(replies))

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        oauth = TwitchOAuthClient(_settings(), client=http)
        manager = TwitchAuthManager(_settings(), oauth, store)
        with pytest.raises(TwitchUnavailableError, match="HTTP 400"):
            manager.access_token()
        assert store.token == token
        with pytest.raises(TwitchAuthenticationRequiredError):
            manager.access_token()
        with pytest.raises(TwitchAuthenticationRequiredError):
            manager.access_token()
        assert not TwitchAuthManager(_settings(), oauth, store).has_authorization()
    assert store.token is None
    assert store.clear_calls == 1


@pytest.mark.parametrize("validation_status", [401, 503])
def test_force_refresh_validates_new_token_without_rotating_twice(validation_status: int) -> None:
    store = FakeTokenStore(TwitchToken("expired", "old-refresh"))
    renewals = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal renewals
        if request.url.path == "/oauth2/token":
            renewals += 1
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "rotated"})
        assert request.headers["Authorization"] == "Bearer new"
        return httpx.Response(validation_status)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        oauth = TwitchOAuthClient(_settings(), client=http)
        manager = TwitchAuthManager(_settings(), oauth, store)
        if validation_status == 401:
            with pytest.raises(TwitchAuthenticationRequiredError):
                manager.force_refresh()
            assert not TwitchAuthManager(_settings(), oauth, store).has_authorization()
        else:
            with pytest.raises(TwitchUnavailableError):
                manager.force_refresh()
            assert store.token == TwitchToken("new", "rotated")
    assert renewals == 1


def test_rotated_refresh_token_survives_a_temporary_keyring_failure() -> None:
    class RecoveringStore(FakeTokenStore):
        fail_next = True

        def save(self, token: TwitchToken) -> None:
            if self.fail_next:
                self.fail_next = False
                raise SecureStorageUnavailableError("temporary")
            super().save(token)

    store = RecoveringStore(TwitchToken("expired", "single-use"))
    refresh_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.path == "/oauth2/validate":
            if request.headers["Authorization"] == "Bearer expired":
                return httpx.Response(401)
            return httpx.Response(
                200, json={"client_id": "public-client", "login": "streamer", "expires_in": 3600}
            )
        refresh_calls += 1
        return httpx.Response(200, json={"access_token": "new", "refresh_token": "rotated"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        oauth = TwitchOAuthClient(_settings(), client=http)
        manager = TwitchAuthManager(_settings(), oauth, store)
        with pytest.raises(SecureStorageUnavailableError):
            manager.access_token()
        assert manager.access_token() == "new"
        assert TwitchAuthManager(_settings(), oauth, store).access_token() == "new"
    assert refresh_calls == 1
    assert store.saved == [TwitchToken("new", "rotated")]


def test_recovers_if_another_instance_already_rotated_the_token() -> None:
    store = FakeTokenStore(TwitchToken("expired", "old-refresh"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            store.token = TwitchToken("new", "rotated")
            return httpx.Response(400, json={"message": "Invalid refresh token"})
        if request.headers["Authorization"] == "Bearer expired":
            return httpx.Response(401)
        return httpx.Response(
            200, json={"client_id": "public-client", "login": "streamer", "expires_in": 3600}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        manager = TwitchAuthManager(_settings(), TwitchOAuthClient(_settings(), client=http), store)
        assert manager.access_token() == "new"
    assert store.token == TwitchToken("new", "rotated")
