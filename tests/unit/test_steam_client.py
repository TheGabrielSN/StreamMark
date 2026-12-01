"""Steam contract tests using synthetic responses and no network."""

from collections.abc import Callable

import httpx
import pytest

from streammark.integrations.steam import SteamClient, SteamError

STEAM_ID = "76561190000000001"
TEST_HEADER = "synthetic-test-value"


def test_successful_empty_achievements_are_distinct_from_an_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.steampowered.com"
        assert request.headers["x-webapi-key"] == TEST_HEADER
        assert "key" not in request.url.params
        assert request.url.params["steamid"] == STEAM_ID
        assert request.url.params["appid"] == "440"
        assert request.url.params["l"] == "brazilian"
        return httpx.Response(
            200, json={"playerstats": {"steamID": STEAM_ID, "success": True, "achievements": []}}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        assert SteamClient(http, TEST_HEADER).achievements(STEAM_ID, 440, "brazilian") == []


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (lambda: httpx.Response(403), "invalid_credentials"),
        (lambda: httpx.Response(200, json={"response": {"players": []}}), "profile_unavailable"),
        (lambda: httpx.Response(503), "unavailable"),
        (lambda: httpx.Response(429), "unavailable"),
        (lambda: httpx.Response(200, content=b"<html>"), "invalid_response"),
    ],
)
def test_profile_diagnostics(response: Callable[[], httpx.Response], code: str) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: response())) as http:
        with pytest.raises(SteamError) as error:
            SteamClient(http, TEST_HEADER).profile(STEAM_ID)
    assert error.value.code == code
    assert error.value.operation == "GetPlayerSummaries"
    assert error.value.http_status == response().status_code


@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (403, {}, "data_unavailable"),
        (
            400,
            {"playerstats": {"success": False, "error": "Requested app has no stats"}},
            "unsupported_game",
        ),
        (200, {"playerstats": {"success": True, "steamID": STEAM_ID}}, "invalid_response"),
    ],
)
def test_achievement_errors_never_look_like_empty_results(
    status: int, payload: dict[str, object], code: str
) -> None:
    mock = httpx.MockTransport(lambda _: httpx.Response(status, json=payload))
    with httpx.Client(transport=mock) as http:
        with pytest.raises(SteamError) as error:
            SteamClient(http, TEST_HEADER).achievements(STEAM_ID, 440, "english")
    assert error.value.code == code
    assert error.value.operation == "GetPlayerAchievements"
    assert error.value.app_id == 440
    assert error.value.http_status == status


def test_timeout_discards_the_transport_error_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(TEST_HEADER, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(SteamError) as error:
            SteamClient(http, TEST_HEADER).profile(STEAM_ID)
    assert error.value.code == "unavailable"
    assert error.value.transport_error == "ReadTimeout"
    assert error.value.operation == "GetPlayerSummaries"
    assert error.value.http_status is None
    assert TEST_HEADER not in str(error.value)
    assert error.value.__suppress_context__


def test_reads_profile_presence_and_achievement_catalog() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ISteamUser/GetPlayerSummaries/v2/":
            return httpx.Response(
                200,
                json={
                    "response": {
                        "players": [
                            {"steamid": STEAM_ID, "personaname": "Pessoa teste", "gameid": "440"}
                        ]
                    }
                },
            )
        assert request.url.path == "/ISteamUserStats/GetSchemaForGame/v2/"
        return httpx.Response(
            200,
            json={
                "game": {
                    "availableGameStats": {
                        "achievements": [
                            {"name": "SYNTHETIC_ACHIEVEMENT", "displayName": "Exemplo", "hidden": 1}
                        ]
                    }
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        steam = SteamClient(http, TEST_HEADER)
        assert steam.profile(STEAM_ID).gameid == "440"
        assert steam.schema(440, "brazilian")[0].name == "SYNTHETIC_ACHIEVEMENT"
