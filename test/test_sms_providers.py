import logging
from urllib.parse import parse_qs

import httpx
import pytest

from app.config import settings
from app.services.sms import get_provider
from app.services.sms.console import ConsoleSmsProvider
from app.services.sms.none import NoSmsProvider
from app.services.sms.sparrow import SparrowSmsProvider

TOKEN = "tok-secret-1234567890"
NATIONAL = "9841234567"


def sparrow(handler) -> SparrowSmsProvider:
    return SparrowSmsProvider(
        token=TOKEN,
        sender_id="PhysioGhar",
        base_url="https://api.sparrowsms.com/v2",
        timeout_seconds=10,
        transport=httpx.MockTransport(handler),
    )


def reply(status: int, body: dict):
    return lambda request: httpx.Response(status, json=body)


async def test_send_ok():
    provider = sparrow(
        reply(200, {"count": 1, "response_code": 200, "response": "1 mesages has been queued for delivery"})
    )
    result = await provider.send(NATIONAL, "hello")
    assert result.ok is True
    assert result.code == "200"
    assert result.unhealthy is False


async def test_send_encoding():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"count": 1, "response_code": 200, "response": "ok"})

    await sparrow(handler).send(NATIONAL, "123456 is your code.")

    (request,) = seen
    assert request.method == "POST"
    assert request.url.scheme == "https"
    assert request.url.host == "api.sparrowsms.com"
    assert request.url.path == "/v2/sms/"
    assert request.url.query == b""
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    form = parse_qs(request.content.decode())
    assert form == {
        "token": [TOKEN],
        "from": ["PhysioGhar"],
        "to": [NATIONAL],
        "text": ["123456 is your code."],
    }


@pytest.mark.parametrize("code", [1001, 1002, 1003, 1004, 1005, 1006, 1008, 1012, 1013])
async def test_send_misconfigured_or_out_of_credit_is_unhealthy(code):
    result = await sparrow(reply(403, {"response_code": code, "response": "nope"})).send(
        NATIONAL, "x"
    )
    assert result.ok is False
    assert result.code == str(code)
    assert result.message == "nope"
    assert result.unhealthy is True


@pytest.mark.parametrize("code", [1000, 1007, 1010, 1011])
async def test_send_bad_input_fails_without_unhealthy(code, caplog):
    caplog.set_level(logging.WARNING)
    result = await sparrow(reply(403, {"response_code": code, "response": "bad"})).send(
        NATIONAL, "x"
    )
    assert result.ok is False
    assert result.code == str(code)
    assert result.unhealthy is False
    assert f"response_code={code}" in caplog.text
    assert NATIONAL not in caplog.text
    assert "98****4567" in caplog.text


async def test_send_unknown_403_code_fails_without_unhealthy():
    result = await sparrow(reply(403, {"response_code": 1999, "response": "?"})).send(NATIONAL, "x")
    assert (result.ok, result.code, result.unhealthy) == (False, "1999", False)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>oops</html>"),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.Response(500, text="boom"),
        httpx.Response(502, json={"response_code": 200}),
        httpx.Response(403, text="forbidden"),
    ],
)
async def test_send_unusable_reply_is_network_failure(response):
    result = await sparrow(lambda request: response).send(NATIONAL, "x")
    assert result.ok is False
    assert result.code == "network"
    assert result.unhealthy is False


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ConnectError])
async def test_send_timeout_and_connection_error_are_network_and_not_retried(exc):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc("boom", request=request)

    result = await sparrow(handler).send(NATIONAL, "x")
    assert (result.ok, result.code, result.unhealthy) == (False, "network", False)
    assert calls == 1


async def test_credits_ok():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"credits_available": 120.5, "credits_consumed": 3, "response_code": 200}
        )

    assert await sparrow(handler).credits() == 120.5
    (request,) = seen
    assert request.method == "GET"
    assert request.url.scheme == "https"
    assert request.url.path == "/v2/credit/"
    assert request.url.params["token"] == TOKEN


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"response_code": 1002, "response": "invalid token"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"response_code": 200}),
        httpx.Response(200, json={"credits_available": "lots"}),
        httpx.Response(500, text="boom"),
    ],
)
async def test_credits_failure_is_none(response):
    assert await sparrow(lambda request: response).credits() is None


async def test_credits_network_error_is_none():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom", request=request)

    assert await sparrow(handler).credits() is None


async def test_token_never_reaches_the_logs(caplog):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/credit/"):
            return httpx.Response(403, json={"response_code": 1002, "response": "invalid token"})
        raise httpx.ReadTimeout("boom", request=request)

    provider = sparrow(handler)
    await provider.send(NATIONAL, "654321 is your code")
    await provider.credits()
    provider = sparrow(reply(403, {"response_code": 1007, "response": "bad"}))
    await provider.send(NATIONAL, "654321 is your code")

    assert caplog.records
    assert TOKEN not in caplog.text
    assert "654321" not in caplog.text
    assert NATIONAL not in caplog.text


async def test_none_provider_is_disabled():
    provider = NoSmsProvider()
    assert provider.enabled is False
    assert (await provider.send(NATIONAL, "x")).ok is False
    assert await provider.credits() is None


async def test_console_provider_logs_recipient_and_text(caplog):
    caplog.set_level(logging.INFO)
    provider = ConsoleSmsProvider()
    assert provider.enabled is True
    result = await provider.send(NATIONAL, "123456 is your PhysioGhar code.")
    assert result.ok is True
    assert NATIONAL in caplog.text
    assert "123456" in caplog.text
    assert await provider.credits() is None


@pytest.fixture
def fresh_factory():
    get_provider.cache_clear()
    yield
    get_provider.cache_clear()


def test_factory_none_by_default(monkeypatch, fresh_factory):
    monkeypatch.setattr(settings, "sms_provider", "none")
    assert isinstance(get_provider(), NoSmsProvider)


def test_factory_console(monkeypatch, fresh_factory):
    monkeypatch.setattr(settings, "sms_provider", "console")
    assert isinstance(get_provider(), ConsoleSmsProvider)


def test_factory_sparrow_and_caching(monkeypatch, fresh_factory):
    monkeypatch.setattr(settings, "sms_provider", "sparrow")
    monkeypatch.setattr(settings, "sparrow_token", TOKEN)
    monkeypatch.setattr(settings, "sms_sender_id", "PhysioGhar")
    provider = get_provider()
    assert isinstance(provider, SparrowSmsProvider)
    assert get_provider() is provider
    get_provider.cache_clear()
    assert get_provider() is not provider
