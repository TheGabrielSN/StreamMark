"""Verify Steam OpenID assertions returned to the desktop loopback server."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlencode

import httpx

STEAM_OPENID = "https://steamcommunity.com/openid/login"
OPENID_NS = "http://specs.openid.net/auth/2.0"
CALLBACK_PATH = "/auth/steam/callback"
_LIFETIME = 300
_REQUIRED_SIGNATURE_FIELDS = {
    "op_endpoint",
    "claimed_id",
    "identity",
    "return_to",
    "response_nonce",
    "assoc_handle",
}


@dataclass(slots=True)
class _Attempt:
    state: str
    return_to: str
    deadline: float
    status: str = "pending"
    steam_id: str | None = None


class SteamLogin:
    """Manage one expiring, single-use browser login attempt."""

    def __init__(
        self,
        *,
        verify: Callable[[dict[str, str]], bool] | None = None,
        on_verified: Callable[[str], bool] | None = None,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._verify = verify or _verify_with_steam
        self._on_verified = on_verified
        self._clock = clock
        self._lock = Lock()
        self._attempt: _Attempt | None = None

    def begin(self, origin: str) -> str:
        state = token_urlsafe(32)
        return_to = f"{origin.rstrip('/')}{CALLBACK_PATH}?{urlencode({'state': state})}"
        with self._lock:
            self._attempt = _Attempt(state, return_to, self._clock() + _LIFETIME)
        return f"{STEAM_OPENID}?{
            urlencode(
                {
                    'openid.ns': OPENID_NS,
                    'openid.mode': 'checkid_setup',
                    'openid.return_to': return_to,
                    'openid.realm': origin,
                    'openid.identity': f'{OPENID_NS}/identifier_select',
                    'openid.claimed_id': f'{OPENID_NS}/identifier_select',
                }
            )
        }"

    def status(self) -> dict[str, str | None]:
        with self._lock:
            attempt = self._attempt
            if attempt is None:
                return {"status": "idle"}
            if attempt.status in {"pending", "verifying"} and self._clock() >= attempt.deadline:
                attempt.status = "expired"
            return {"status": attempt.status, "steam_id": attempt.steam_id}

    def complete(self, query: str) -> bool:
        try:
            parsed = parse_qs(query, keep_blank_values=True, max_num_fields=32)
        except ValueError:
            return False
        if any(len(values) != 1 for values in parsed.values()):
            return False
        fields = {key: values[0] for key, values in parsed.items()}
        with self._lock:
            attempt = self._attempt
            if (
                attempt is None
                or attempt.status != "pending"
                or self._clock() >= attempt.deadline
                or fields.get("state") != attempt.state
            ):
                return False
            if fields.get("openid.mode") == "cancel":
                attempt.status = "cancelled"
                return False
            steam_id = _asserted_steam_id(fields, attempt.return_to)
            if steam_id is None:
                return False
            attempt.status = "verifying"

        form = {key: value for key, value in fields.items() if key.startswith("openid.")}
        form["openid.mode"] = "check_authentication"
        connected = self._verify(form)
        with self._lock:
            if self._attempt is not attempt or attempt.status != "verifying":
                return False
            if self._clock() >= attempt.deadline:
                attempt.status = "expired"
                return False
            if connected and self._on_verified is not None and not self._on_verified(steam_id):
                attempt.status = "storage_failed"
                return False
            attempt.status = "connected" if connected else "failed"
            attempt.steam_id = steam_id if connected else None
        return connected


def _asserted_steam_id(fields: dict[str, str], return_to: str) -> str | None:
    claimed_id = fields.get("openid.claimed_id", "")
    match = re.fullmatch(r"https?://steamcommunity\.com/openid/id/([1-9][0-9]{16})", claimed_id)
    signed = set(fields.get("openid.signed", "").split(","))
    if (
        match is None
        or fields.get("openid.identity") != claimed_id
        or fields.get("openid.ns") != OPENID_NS
        or fields.get("openid.mode") != "id_res"
        or fields.get("openid.op_endpoint") != STEAM_OPENID
        or fields.get("openid.return_to") != return_to
        or not _REQUIRED_SIGNATURE_FIELDS.issubset(signed)
        or not all(fields.get(f"openid.{key}") for key in signed)
        or not fields.get("openid.sig")
    ):
        return None
    return match[1]


def _verify_with_steam(form: dict[str, str]) -> bool:
    try:
        response = httpx.post(STEAM_OPENID, data=form, timeout=5.0, follow_redirects=False)
    except httpx.HTTPError:
        return False
    return response.status_code == 200 and "is_valid:true" in response.text.splitlines()
