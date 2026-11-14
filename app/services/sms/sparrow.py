"""Sparrow SMS adapter, built from the vendor docs (docs.sparrowsms.com, API 2.0).

Sparrow answers a send with a count and no message id, and documents no
delivery report: a 200 means queued, not delivered. Nothing is retried, since a
timeout may still have sent the message.
"""

import logging

import httpx

from app.services.phone import mask_phone
from app.services.sms.base import SendResult, SmsProvider

logger = logging.getLogger(__name__)

# httpx logs every request URL at INFO, and the credit check carries the token
# in its query string.
logging.getLogger("httpx").setLevel(logging.WARNING)

# 1001 server IP not whitelisted, 1002 invalid token, 1003/1004 account
# inactive, 1005/1006 account expired, 1008 invalid sender, 1012/1013 no or
# too few credits: nothing a retry can fix, so the provider counts as unhealthy.
_UNHEALTHY_CODES = frozenset({1001, 1002, 1003, 1004, 1005, 1006, 1008, 1012, 1013})

NETWORK = "network"


class SparrowSmsProvider(SmsProvider):
    name = "sparrow"

    def __init__(
        self,
        *,
        token: str,
        sender_id: str,
        base_url: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._token = token
        self._sender_id = sender_id
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=self._timeout, transport=self._transport)

    async def send(self, to_national: str, text: str) -> SendResult:
        form = {
            "token": self._token,
            "from": self._sender_id,
            "to": to_national,
            "text": text,
        }
        masked = mask_phone(to_national)
        try:
            async with self._client() as client:
                response = await client.post(f"{self._base_url}/sms/", data=form)
        except httpx.HTTPError as exc:
            logger.warning("Sparrow send to %s failed: %s", masked, type(exc).__name__)
            return SendResult(ok=False, code=NETWORK, message=type(exc).__name__)

        body = _json_object(response)
        if body is None or response.status_code >= 500:
            logger.warning(
                "Sparrow send to %s: unusable reply (HTTP %s)", masked, response.status_code
            )
            return SendResult(
                ok=False, code=NETWORK, message=f"HTTP {response.status_code}"
            )

        code = body.get("response_code")
        message = _text(body.get("response"))
        if response.status_code == 200 and code == 200:
            return SendResult(ok=True, code="200", message=message)

        if code in _UNHEALTHY_CODES:
            return SendResult(ok=False, code=str(code), message=message, unhealthy=True)
        logger.warning(
            "Sparrow send to %s rejected: response_code=%s response=%s", masked, code, message
        )
        return SendResult(
            ok=False,
            code=str(code) if code is not None else f"http_{response.status_code}",
            message=message,
        )

    async def credits(self) -> float | None:
        try:
            async with self._client() as client:
                response = await client.get(
                    f"{self._base_url}/credit/", params={"token": self._token}
                )
        except httpx.HTTPError as exc:
            logger.warning("Sparrow credit check failed: %s", type(exc).__name__)
            return None
        body = _json_object(response) or {}
        available = body.get("credits_available")
        if (
            response.status_code == 200
            and isinstance(available, (int, float))
            and not isinstance(available, bool)
        ):
            return float(available)
        logger.warning(
            "Sparrow credit check failed: HTTP %s response_code=%s",
            response.status_code,
            body.get("response_code"),
        )
        return None


def _json_object(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None
