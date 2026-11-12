"""Verification of the access tokens this API issues."""

import jwt

from app.config import settings


def decode_access_token(token: str, *, verify_exp: bool = True) -> dict:
    """Return the claims of a valid token, or raise ``jwt.PyJWTError``."""
    return jwt.decode(
        token,
        settings.secret_key,
        algorithms=[settings.algorithm],
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        # Clock drift between API instances must not reject a just-issued token.
        options={"verify_exp": verify_exp, "verify_iat": False},
    )
