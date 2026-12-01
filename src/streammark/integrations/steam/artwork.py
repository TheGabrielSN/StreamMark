"""Resolve public cover art for a Steam Store AppID."""

from functools import lru_cache
from urllib.parse import urlsplit

import httpx


@lru_cache(maxsize=256)
def store_cover_url(app_id: int) -> str | None:
    """Resolve the current store header, including assets stored under hashed paths."""
    response = httpx.get(
        "https://store.steampowered.com/api/appdetails",
        params={"appids": app_id, "filters": "basic"},
        timeout=4.0,
    )
    response.raise_for_status()
    entry = response.json().get(str(app_id), {})
    url = (entry.get("data") or {}).get("header_image")
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url)
    if (
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.hostname.endswith(".steamstatic.com")
    ):
        return url
    return None
