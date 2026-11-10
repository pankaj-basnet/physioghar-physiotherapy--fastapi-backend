"""Access-token verification, and the rate limiter's use of it."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt
import pytest

from app.config import settings
from app.rate_limit.dependencies import _resolve_identifier
from app.rate_limit.middleware import RateLimitMiddleware
from app.services.auth import create_access_token
from app.tokens import decode_access_token

CLIENT_IP = "203.0.113.7"


def _token(key: str | None = None, algorithm: str | None = None, **overrides) -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "sub": "user-1",
        "exp": now + timedelta(minutes=5),
        "iat": now,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        **overrides,
    }
    return jwt.encode(
        claims,
        key if key is not None else settings.secret_key,
        algorithm=algorithm or settings.algorithm,
    )


def _forged() -> str:
    return _token(key="an-attacker-chosen-secret-0123456789abcdef")


def _expired() -> str:
    return _token(exp=datetime.now(timezone.utc) - timedelta(minutes=1))


class TestDecodeAccessToken:
    def test_accepts_a_token_the_api_issued(self):
        claims = decode_access_token(create_access_token("user-1", "PATIENT", 3))

        assert claims["sub"] == "user-1"
        assert claims["role"] == "patient"
        assert claims["ver"] == 3

    @pytest.mark.parametrize(
        "make_token",
        [
            _forged,
            _expired,
            lambda: _token(aud="another-service"),
            lambda: _token(iss="another-issuer"),
            lambda: _token(key="", algorithm="none"),
            lambda: "not-a-token",
        ],
        ids=["forged", "expired", "audience", "issuer", "alg-none", "garbage"],
    )
    def test_rejects_an_invalid_token(self, make_token):
        with pytest.raises(jwt.PyJWTError):
            decode_access_token(make_token())

    def test_expiry_can_be_ignored_but_the_signature_cannot(self):
        assert decode_access_token(_expired(), verify_exp=False)["sub"] == "user-1"

        with pytest.raises(jwt.PyJWTError):
            decode_access_token(_forged(), verify_exp=False)

    def test_a_small_clock_drift_does_not_reject_a_new_token(self):
        issued_ahead = datetime.now(timezone.utc) + timedelta(seconds=30)

        assert decode_access_token(_token(iat=issued_ahead))["sub"] == "user-1"


def _request(token: str) -> SimpleNamespace:
    return SimpleNamespace(
        headers={"authorization": f"Bearer {token}"},
        client=SimpleNamespace(host=CLIENT_IP),
    )


def _from_dependency(token: str) -> str:
    return _resolve_identifier(_request(token), "user")


def _from_middleware(token: str) -> str:
    middleware = MagicMock()
    middleware._config.trust_x_forwarded_for = False
    middleware._get_client_ip.return_value = CLIENT_IP
    return RateLimitMiddleware._resolve_identifier(middleware, _request(token))


@pytest.mark.parametrize(
    "resolve", [_from_dependency, _from_middleware], ids=["dependency", "middleware"]
)
class TestRateLimitIdentifier:
    def test_a_valid_token_is_limited_per_user(self, resolve):
        assert resolve(_token()) == "user:user-1"

    def test_a_forged_token_cannot_claim_another_users_bucket(self, resolve):
        assert resolve(_forged()) == f"ip:{CLIENT_IP}"

    def test_an_expired_token_falls_back_to_the_ip(self, resolve):
        assert resolve(_expired()) == f"ip:{CLIENT_IP}"
