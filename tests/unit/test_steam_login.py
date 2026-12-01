"""Steam OpenID login without contacting Steam."""

from urllib.parse import parse_qs, urlencode, urlsplit

from streammark.integrations.steam.login import OPENID_NS, STEAM_OPENID, SteamLogin


def _callback(login: SteamLogin) -> dict[str, str]:
    url = urlsplit(login.begin("http://127.0.0.1:12345/"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == STEAM_OPENID
    return_to = parse_qs(url.query)["openid.return_to"][0]
    identity = "https://steamcommunity.com/openid/id/76561190000000001"
    return {
        "state": parse_qs(urlsplit(return_to).query)["state"][0],
        "openid.ns": OPENID_NS,
        "openid.mode": "id_res",
        "openid.op_endpoint": STEAM_OPENID,
        "openid.claimed_id": identity,
        "openid.identity": identity,
        "openid.return_to": return_to,
        "openid.signed": "op_endpoint,claimed_id,identity,return_to,response_nonce,assoc_handle",
        "openid.response_nonce": "test-nonce",
        "openid.assoc_handle": "test-handle",
        "openid.sig": "test-signature",
    }


def test_login_validates_with_steam_then_returns_identity_once() -> None:
    verified: list[dict[str, str]] = []

    def verify(form: dict[str, str]) -> bool:
        verified.append(form)
        return form["openid.mode"] == "check_authentication" and "state" not in form

    login = SteamLogin(verify=verify)
    callback = _callback(login)
    assert login.complete(urlencode(callback))
    assert login.status() == {"status": "connected", "steam_id": "76561190000000001"}
    assert not login.complete(urlencode(callback))
    assert len(verified) == 1


def test_login_rejects_wrong_state_unsigned_identity_and_provider_failure() -> None:
    login = SteamLogin(verify=lambda _: False)
    callback = _callback(login)
    assert not login.complete(urlencode({**callback, "state": "wrong"}))
    assert not login.complete(urlencode({**callback, "openid.signed": "return_to"}))
    assert login.status()["status"] == "pending"
    assert not login.complete(urlencode(callback))
    assert login.status() == {"status": "failed", "steam_id": None}


def test_login_expires_and_handles_cancel() -> None:
    now = [0.0]
    login = SteamLogin(verify=lambda _: True, clock=lambda: now[0])
    callback = _callback(login)
    assert not login.complete(urlencode({"state": callback["state"], "openid.mode": "cancel"}))
    assert login.status()["status"] == "cancelled"
    callback = _callback(login)
    now[0] = 301
    assert not login.complete(urlencode(callback))
    assert login.status()["status"] == "expired"


def test_verified_login_reports_local_storage_failure() -> None:
    login = SteamLogin(verify=lambda _: True, on_verified=lambda _: False)
    assert not login.complete(urlencode(_callback(login)))
    assert login.status() == {"status": "storage_failed", "steam_id": None}
