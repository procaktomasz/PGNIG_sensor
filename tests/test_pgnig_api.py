"""Testy klienta API (logowanie)."""
import logging
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

from custom_components.pgnig_sensor.api import APIError, AuthFailed, CannotConnect, PGNiGApi


class FakeResponse:
    def __init__(self, status=200, json_data=None, text="", headers=None, json_error=None):
        self.status = status
        self._json = json_data
        self._text = text
        self.headers = headers or {}
        self._json_error = json_error

    async def json(self):
        if self._json_error:
            raise self._json_error
        return self._json

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeSession:
    """Sesja zwracająca kolejno przygotowane odpowiedzi (lub rzucająca wyjątek)."""

    def __init__(self, responses=None, error=None):
        self._responses = list(responses or [])
        self._error = error
        self.closed = False
        self.calls = []

    def _next(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))
        if self._error:
            raise self._error
        nxt = self._responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    def get(self, *args, **kwargs):
        return self._next("GET", *args, **kwargs)

    def post(self, *args, **kwargs):
        return self._next("POST", *args, **kwargs)

    async def close(self):
        self.closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()
        return False


@pytest.fixture
async def api():
    # aiohttp.CookieJar wymaga działającej pętli zdarzeń
    return PGNiGApi(MagicMock(), "user@example.com", "pw", device_id="dev1")


async def test_login_step1_network_error_is_cannot_connect(api):
    session = FakeSession(error=aiohttp.ClientConnectionError("down"))
    with patch.object(api, "_new_session", return_value=session):
        with pytest.raises(CannotConnect):
            await api.login_step1()
    assert session.closed


async def test_login_step1_bad_credentials_is_auth_failed(api):
    session = FakeSession(responses=[
        FakeResponse(text='<form action="https://oid.example/login?a=1&amp;b=2">'),
        FakeResponse(status=200, text='<p class="instruction">Błędne dane</p>'),
    ])
    with patch.object(api, "_new_session", return_value=session):
        with pytest.raises(AuthFailed, match="Błędne dane"):
            await api.login_step1()
    assert session.closed


async def test_login_step1_sms_required(api):
    session = FakeSession(responses=[
        FakeResponse(text='<form action="https://oid.example/login">'),
        FakeResponse(status=200, text='<form id="kc-sms-code-login-form" action="https://oid.example/sms">'),
    ])
    with patch.object(api, "_new_session", return_value=session):
        assert await api.login_step1() == {"status": "sms_required"}
    assert api.sms_action_url == "https://oid.example/sms"


async def test_login_step2_network_error_is_cannot_connect(api):
    api.sms_action_url = "https://oid.example/sms"
    session = FakeSession(error=aiohttp.ClientConnectionError("down"))
    with patch.object(api, "_new_session", return_value=session):
        with pytest.raises(CannotConnect):
            await api.login_step2("123456")


async def test_process_redirect_does_not_log_tokens(api, caplog):
    api.code_verifier = "verifier"
    session = FakeSession(responses=[
        FakeResponse(json_data={"id_token": "SECRET_ID", "access_token": "SECRET_ACCESS", "refresh_token": "SECRET_REFRESH"}),
        FakeResponse(json_data={"Token": "SECRET_TOKEN", "AutomaticLoginToken": "SECRET_AUTO"}),
    ])
    with caplog.at_level(logging.DEBUG):
        result = await api._process_redirect(session, "mbok://pgnigapp.pl/oid-login?code=SECRET_CODE&state=s")

    assert result == {"status": "success", "authtoken": "SECRET_TOKEN", "automatic_token": "SECRET_AUTO"}
    assert "SECRET" not in caplog.text


async def test_refresh_automatic_token_uses_v2_and_persists_tokens(caplog):
    updated = []
    api = PGNiGApi(
        MagicMock(),
        "user@example.com",
        "pw",
        authtoken="OLD_TOKEN",
        device_id="dev1",
        automatic_token="OLD_AUTO",
        on_token_update=lambda auth, auto: updated.append((auth, auto)),
    )
    session = FakeSession(responses=[
        FakeResponse(
            status=200,
            json_data={"Token": "SECRET_NEW_TOKEN", "AutomaticLoginToken": "SECRET_ROTATED_AUTO", "Code": 0},
        )
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        with caplog.at_level(logging.DEBUG):
            ok = await api.refresh_automatic_token()

    assert ok is True
    assert api.authtoken == "SECRET_NEW_TOKEN"
    assert api.automatic_token == "SECRET_ROTATED_AUTO"
    assert updated == [("SECRET_NEW_TOKEN", "SECRET_ROTATED_AUTO")]
    assert "SECRET" not in caplog.text

    method, args, kwargs = session.calls[0]
    assert method == "POST"
    assert args[0] == "https://mbok.myorlen.pl/auth/login-automatic-token-v2?api-version=3.0"
    assert kwargs["allow_redirects"] is False
    assert kwargs["json"] == {"AutomaticToken": "OLD_AUTO", "DeviceId": "dev1"}


async def test_refresh_automatic_token_redirect_returns_false():
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="OLD", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[
        FakeResponse(status=302, headers={"Location": "https://ebok.myorlen.pl/auth/login-automatic-token-v2"})
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        assert await api.refresh_automatic_token() is False
    assert api.authtoken == "OLD"
    assert api.automatic_token == "AUTO"


@pytest.mark.parametrize("payload", [
    {"Code": 0},
    {"Code": 1009, "Token": "SHOULD_IGNORE", "Message": "Invalid automatic token."},
])
async def test_refresh_automatic_token_invalid_json_payload_returns_false(payload):
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="OLD", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[FakeResponse(status=200, json_data=payload)])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        assert await api.refresh_automatic_token() is False
    assert api.authtoken == "OLD"


async def test_request_retries_after_successful_v2_refresh():
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="EXPIRED", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[
        FakeResponse(status=401),
        FakeResponse(status=200, json_data={"Token": "FRESH_TOKEN", "Code": 0}),
        FakeResponse(status=200, json_data={"Value": 42.0}),
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        data = await api.get_balance()

    assert data == {"Value": 42.0}
    assert api.authtoken == "FRESH_TOKEN"
    assert session.calls[2][2]["headers"]["AuthToken"] == "FRESH_TOKEN"


async def test_request_401_with_503_refresh_raises_api_error_not_auth_failed():
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="EXPIRED", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[
        FakeResponse(status=401),
        FakeResponse(status=503),
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        with pytest.raises(APIError):
            await api.get_balance()


async def test_request_401_with_network_error_on_refresh_raises_cannot_connect():
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="EXPIRED", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[
        FakeResponse(status=401),
        aiohttp.ClientConnectionError("temporary network failure"),
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        with pytest.raises(CannotConnect):
            await api.get_balance()


async def test_request_401_with_401_refresh_raises_auth_failed():
    api = PGNiGApi(MagicMock(), "user@example.com", "pw", authtoken="EXPIRED", device_id="dev1", automatic_token="AUTO")
    session = FakeSession(responses=[
        FakeResponse(status=401),
        FakeResponse(status=401, text='{"Code": 1009, "Message": "Invalid automatic token."}'),
    ])
    with patch("custom_components.pgnig_sensor.api.async_get_clientsession", return_value=session):
        with pytest.raises(AuthFailed):
            await api.get_balance()
