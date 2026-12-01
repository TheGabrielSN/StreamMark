"""Tests for Twitch Helix parsing and the local cover cache."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from streammark.core.config import TwitchSettings
from streammark.domain import (
    TwitchGame,
    TwitchRateLimitedError,
    TwitchUnauthorizedError,
    TwitchUnavailableError,
)
from streammark.integrations.twitch import TwitchCoverCache, TwitchHelixClient


def _settings() -> TwitchSettings:
    return TwitchSettings(client_id="client", broadcaster_login="streamer")


def test_helix_reads_live_stream_and_category_with_required_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer access"
        assert request.headers["Client-Id"] == "client"
        if request.url.path.endswith("/streams"):
            assert request.url.params["user_login"] == "streamer"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "live-1",
                            "user_id": "user-1",
                            "user_login": "streamer",
                            "game_id": "123",
                            "title": "Live",
                            "started_at": "2026-07-30T01:00:00Z",
                        }
                    ]
                },
            )
        assert request.url.params["id"] == "123"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "123",
                        "name": "Finding Polka",
                        "box_art_url": "https://static-cdn.test/{width}x{height}.jpg",
                    }
                ]
            },
        )

    helix = TwitchHelixClient(
        _settings(), client=httpx.Client(transport=httpx.MockTransport(handler))
    )

    stream = helix.get_stream("access")
    assert stream is not None
    assert stream.id == "live-1"
    assert stream.started_at == datetime(2026, 7, 30, 1, tzinfo=UTC)
    game = helix.get_game(stream.game_id, "access")
    assert game is not None
    assert game.name == "Finding Polka"


def test_helix_handles_offline_unauthorized_and_rate_limit() -> None:
    statuses = iter((200, 401, 429))

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        if status == 200:
            return httpx.Response(200, json={"data": []})
        return httpx.Response(status, headers={"Ratelimit-Reset": "1785376800"})

    helix = TwitchHelixClient(
        _settings(), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert helix.get_stream("access") is None
    with pytest.raises(TwitchUnauthorizedError):
        helix.get_stream("access")
    with pytest.raises(TwitchRateLimitedError) as raised:
        helix.get_stream("access")
    assert raised.value.reset_at == datetime.fromtimestamp(1785376800, tz=UTC)


def test_cover_cache_substitutes_size_and_writes_atomically(tmp_path: Path) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=b"image", headers={"content-type": "image/jpeg"})

    cache = TwitchCoverCache(
        _settings(),
        tmp_path,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    game = TwitchGame("123", "Finding Polka", "https://cdn.test/{width}x{height}.jpg")

    path = cache.download(game)

    assert path == tmp_path / "123.img"
    assert path.read_bytes() == b"image"
    assert requested_urls == ["https://cdn.test/285x380.jpg"]
    assert not (tmp_path / "123.tmp").exists()


def test_cover_cache_rejects_non_image_response(tmp_path: Path) -> None:
    cache = TwitchCoverCache(
        _settings(),
        tmp_path,
        client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, content=b"html", headers={"content-type": "text/html"}
                )
            )
        ),
    )

    with pytest.raises(TwitchUnavailableError, match="not an image"):
        cache.download(TwitchGame("123", "Game", "https://cdn.test/cover"))
