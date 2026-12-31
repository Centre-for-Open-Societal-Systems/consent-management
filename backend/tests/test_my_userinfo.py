""" /my/* resolves national ID from userinfo when the bearer token has none. """
import asyncio
import time

import httpx
import jwt
import pytest
from fastapi import HTTPException

from openg2p_consent_manager import auth
from openg2p_consent_manager.config import Settings

TOKEN = "esignet-access-token"
SUB = "pairwise-sub"
NID = "946053125409"
USERINFO_URL = "https://esignet.test/v1/esignet/oidc/userinfo"


class _Resp:
    def __init__(
        self,
        status=200,
        payload=None,
        jwt_body=None,
        content_type=None,
        text=None,
        json_error=False,
    ):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self._json_error = json_error
        if content_type is None:
            content_type = "application/jwt" if jwt_body is not None else "application/json"
        self.headers = {"content-type": content_type}
        if text is not None:
            self.text = text
        elif jwt_body is not None:
            self.text = jwt_body
        else:
            self.text = ""

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class _Client:
    def __init__(self, handler):
        self.handler = handler
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None):
        self.calls += 1
        return self.handler(url, headers)


def _install_client(monkeypatch, handler):
    client = _Client(handler)
    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **_: client)
    return client


def _ok_json(payload, expected_token=TOKEN):
    def handler(url, headers):
        assert url == USERINFO_URL
        assert headers["Authorization"] == f"Bearer {expected_token}"
        return _Resp(payload=payload)

    return handler


def _identity(token=TOKEN):
    return asyncio.run(auth.current_identity(authorization=f"Bearer {token}"))


@pytest.fixture(autouse=True)
def _isolate_userinfo_cache():
    auth._userinfo_cache.clear()
    yield
    auth._userinfo_cache.clear()


@pytest.fixture
def esignet_auth(monkeypatch):
    monkeypatch.setattr(auth._config, "auth_enabled", True)
    monkeypatch.setattr(auth._config, "auth_userinfo_url", USERINFO_URL)
    monkeypatch.setattr(auth._config, "subject_auth_subject_claim", "individual_id")
    monkeypatch.setattr(auth._config, "auth_userinfo_cache_seconds", 60)
    monkeypatch.setattr(auth._config, "auth_userinfo_cache_max_entries", 1024)
    monkeypatch.setattr(auth, "_verify_token", lambda token: {"sub": SUB})


def test_userinfo_json_sets_national_id_and_name(esignet_auth, monkeypatch):
    _install_client(
        monkeypatch,
        _ok_json({"sub": SUB, "individual_id": NID, "name": "Aster Dawit"}),
    )
    identity = _identity()
    subject = asyncio.run(auth.get_current_subject(identity))
    assert identity.subject_id_value == NID
    assert identity.name == "Aster Dawit"
    assert subject == {
        "subject_id_type": identity.subject_id_type,
        "subject_id_value": NID,
    }


@pytest.mark.parametrize("content_type", ["application/jwt", "Application/JWT"])
def test_userinfo_jwt_sets_national_id(esignet_auth, monkeypatch, content_type):
    body = jwt.encode({"sub": SUB, "individual_id": NID}, key="x" * 32, algorithm="HS256")

    def handler(url, headers):
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        return _Resp(jwt_body=body, content_type=content_type)

    _install_client(monkeypatch, handler)
    identity = _identity()
    assert identity.subject_id_value == NID


def test_keycloak_token_skips_userinfo(monkeypatch):
    monkeypatch.setattr(auth._config, "auth_enabled", True)
    monkeypatch.setattr(auth._config, "auth_userinfo_url", USERINFO_URL)
    monkeypatch.setattr(
        auth, "_verify_token", lambda token: {"sub": "kc", "preferred_username": "farmer1"}
    )
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **_: (_ for _ in ()).throw(AssertionError("no userinfo")),
    )
    identity = _identity("kc-token")
    assert identity.subject_id_value == "farmer1"


def test_token_with_subject_id_value_skips_userinfo(monkeypatch):
    monkeypatch.setattr(auth._config, "auth_enabled", True)
    monkeypatch.setattr(auth._config, "auth_userinfo_url", USERINFO_URL)
    monkeypatch.setattr(
        auth,
        "_verify_token",
        lambda token: {"sub": SUB, "subject_id_value": "already-on-token"},
    )
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **_: (_ for _ in ()).throw(AssertionError("no userinfo")),
    )
    identity = _identity()
    assert identity.subject_id_value == "already-on-token"


def test_userinfo_sub_mismatch_is_401(esignet_auth, monkeypatch):
    _install_client(
        monkeypatch, _ok_json({"sub": "other", "individual_id": NID})
    )
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 401


def test_userinfo_missing_sub_is_401(esignet_auth, monkeypatch):
    _install_client(monkeypatch, _ok_json({"individual_id": NID}))
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 401


@pytest.mark.parametrize("individual_id", [None, "", "   "])
def test_missing_or_blank_individual_id_is_401(esignet_auth, monkeypatch, individual_id):
    payload = {"sub": SUB, "name": "Aster Dawit"}
    if individual_id is not None:
        payload["individual_id"] = individual_id
    _install_client(monkeypatch, _ok_json(payload))
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 401


@pytest.mark.parametrize("status", [401, 403])
def test_userinfo_rejected_token_is_401(esignet_auth, monkeypatch, status):
    def handler(url, headers):
        return _Resp(status=status, payload={"error": "nope"}, text="secret-upstream-body")

    _install_client(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 401
    assert "secret-upstream-body" not in str(exc.value.detail)


def test_userinfo_upstream_500_is_502_without_leaking_body(esignet_auth, monkeypatch):
    def handler(url, headers):
        return _Resp(
            status=500,
            payload={"error": "secret-upstream-boom"},
            text="secret-upstream-boom",
        )

    _install_client(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 502
    assert "secret-upstream-boom" not in str(exc.value.detail)


def test_userinfo_connect_error_is_503_without_leaking_exception(esignet_auth, monkeypatch):
    def handler(url, headers):
        raise httpx.ConnectError("connection refused to secret-host")

    _install_client(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 503
    detail = str(exc.value.detail)
    assert "secret-host" not in detail
    assert "connection refused" not in detail


def test_userinfo_invalid_json_is_502(esignet_auth, monkeypatch):
    def handler(url, headers):
        return _Resp(text="not-json", json_error=True)

    _install_client(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 502


def test_userinfo_invalid_jwt_is_502(esignet_auth, monkeypatch):
    def handler(url, headers):
        return _Resp(jwt_body="not-a-jwt", content_type="application/jwt")

    _install_client(monkeypatch, handler)
    with pytest.raises(HTTPException) as exc:
        _identity()
    assert exc.value.status_code == 502


def test_userinfo_cache_hit_avoids_second_http_call(esignet_auth, monkeypatch):
    client = _install_client(
        monkeypatch, _ok_json({"sub": SUB, "individual_id": NID, "name": "Aster Dawit"})
    )
    first = _identity()
    second = _identity()
    assert first.subject_id_value == NID
    assert second.subject_id_value == NID
    assert client.calls == 1


def test_userinfo_cache_seconds_zero_disables_cache(esignet_auth, monkeypatch):
    monkeypatch.setattr(auth._config, "auth_userinfo_cache_seconds", 0)
    client = _install_client(
        monkeypatch, _ok_json({"sub": SUB, "individual_id": NID})
    )
    _identity()
    _identity()
    assert client.calls == 2


def test_userinfo_cache_ttl_capped_by_token_exp(esignet_auth, monkeypatch):
    monkeypatch.setattr(
        auth, "_verify_token", lambda token: {"sub": SUB, "exp": time.time()}
    )
    client = _install_client(
        monkeypatch, _ok_json({"sub": SUB, "individual_id": NID})
    )
    _identity()
    _identity()
    assert client.calls == 2
    assert auth._userinfo_cache == {}


def test_userinfo_cache_evicts_oldest_when_over_max_entries(esignet_auth, monkeypatch):
    monkeypatch.setattr(auth._config, "auth_userinfo_cache_max_entries", 1)
    tokens = {
        "tok-a": {"sub": "sub-a", "individual_id": "id-a"},
        "tok-b": {"sub": "sub-b", "individual_id": "id-b"},
    }
    monkeypatch.setattr(auth, "_verify_token", lambda token: {"sub": tokens[token]["sub"]})

    def handler(url, headers):
        token = headers["Authorization"][len("Bearer ") :]
        info = tokens[token]
        return _Resp(payload={"sub": info["sub"], "individual_id": info["individual_id"]})

    client = _install_client(monkeypatch, handler)
    assert _identity("tok-a").subject_id_value == "id-a"
    assert _identity("tok-b").subject_id_value == "id-b"
    assert _identity("tok-a").subject_id_value == "id-a"
    assert client.calls == 3


def test_auth_userinfo_url_must_be_https():
    with pytest.raises(ValueError):
        Settings(auth_userinfo_url="http://esignet.test/userinfo")
    assert Settings(auth_userinfo_url="").auth_userinfo_url == ""
    assert (
        Settings(auth_userinfo_url="https://esignet.test/userinfo").auth_userinfo_url
        == "https://esignet.test/userinfo"
    )


def test_empty_auth_userinfo_url_falls_back_to_sub(monkeypatch):
    monkeypatch.setattr(auth._config, "auth_enabled", True)
    monkeypatch.setattr(auth._config, "auth_userinfo_url", "")
    monkeypatch.setattr(auth, "_verify_token", lambda token: {"sub": SUB})
    monkeypatch.setattr(
        auth.httpx,
        "AsyncClient",
        lambda **_: (_ for _ in ()).throw(AssertionError("no userinfo")),
    )
    identity = _identity()
    assert identity.subject_id_value == SUB
