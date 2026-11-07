"""Rate-limit rules for the phone OTP endpoints."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.rate_limit import SlidingWindowCounter, build_config
from app.rate_limit.config import DEFAULT_ENDPOINT_RULES
from app.rate_limit.middleware import RateLimitMiddleware
from app.rate_limit.storage import MemoryStorage

BASE = "/api/v1/auth/phone"
SEND_PATHS = [f"{BASE}/login/send-otp", f"{BASE}/forgot-password"]
OTHER_PATHS = [
    f"{BASE}/send-otp",
    f"{BASE}/verify-otp",
    f"{BASE}/login",
    f"{BASE}/reset-password",
]


@pytest.mark.parametrize("path", SEND_PATHS + OTHER_PATHS)
def test_every_phone_endpoint_has_its_own_rule(path):
    assert path in DEFAULT_ENDPOINT_RULES


@pytest.mark.parametrize("path", SEND_PATHS)
def test_unauthenticated_code_requests_are_tighter_than_the_email_ones(path):
    rule = DEFAULT_ENDPOINT_RULES[path]
    email_rule = DEFAULT_ENDPOINT_RULES["/api/v1/auth/send-login-otp"]

    assert rule.window == 60
    assert rule.limit < email_rule.limit


def _client(path: str) -> TestClient:
    config = build_config(storage_backend="memory")
    app = FastAPI()
    app.add_middleware(
        RateLimitMiddleware,
        config=config,
        limiter=SlidingWindowCounter(MemoryStorage(), config),
    )

    @app.post(path)
    async def handler():
        return {}

    return TestClient(app)


def test_a_blocked_request_says_how_long_to_wait_in_resend_after():
    path = SEND_PATHS[0]
    client = _client(path)
    limit = DEFAULT_ENDPOINT_RULES[path].limit

    statuses = [client.post(path).status_code for _ in range(limit)]
    blocked = client.post(path)

    assert statuses == [200] * limit
    assert blocked.status_code == 429
    assert blocked.json()["resendAfter"] == blocked.json()["retry_after"] > 0
    assert blocked.headers["Retry-After"] == str(blocked.json()["resendAfter"])
