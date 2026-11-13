import logging
import traceback
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from jwt import PyJWTError
from prisma.errors import PrismaError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.logging_config import logger
from app.middleware import request_id_var


class RateLimitedError(HTTPException):
    """A 429 that says how many seconds until the caller may retry: as
    `resendAfter` in the error body and as a `Retry-After` header."""

    def __init__(self, resend_after: int, message: str) -> None:
        super().__init__(
            status_code=429,
            detail=message,
            headers={"Retry-After": str(resend_after)},
        )
        self.resend_after = resend_after


def _error_response(
    status: int,
    message: str,
    errors: list | None = None,
    detail: dict | None = None,
    exc: Exception | None = None,
    resend_after: int | None = None,
) -> JSONResponse:
    body: dict = {
        "success": False,
        "message": message,
        "requestId": request_id_var.get(""),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if errors:
        body["errors"] = errors
    if detail is not None:
        body["detail"] = detail
    headers = None
    if resend_after is not None:
        body["resendAfter"] = resend_after
        headers = {"Retry-After": str(resend_after)}
    return JSONResponse(status_code=status, content=body, headers=headers)


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict):
            # A structured detail (e.g. `unknownPlaceholders`) is part of the
            # endpoint's contract, so it travels intact next to the message.
            message = str(exc.detail.get("message", exc.detail))
            return _error_response(exc.status_code, message, detail=exc.detail)
        return _error_response(
            exc.status_code,
            str(exc.detail),
            resend_after=getattr(exc, "resend_after", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = []
        for err in exc.errors():
            loc = " → ".join(str(l) for l in err.get("loc", []))
            msg = err.get("msg", "Invalid value")
            errors.append({"field": loc, "message": msg})
        return _error_response(422, "Validation error", errors=errors)

    @app.exception_handler(PyJWTError)
    async def jwt_exception_handler(request: Request, exc: PyJWTError) -> JSONResponse:
        return _error_response(401, "Invalid or expired token")

    @app.exception_handler(PrismaError)
    async def prisma_exception_handler(request: Request, exc: PrismaError) -> JSONResponse:
        logger.error("database error", exc_info=exc, extra={"request_id": request_id_var.get("")})
        return _error_response(500, "A database error occurred")

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "unhandled exception",
            exc_info=exc,
            extra={"request_id": request_id_var.get("")},
        )
        return _error_response(500, "An internal server error occurred")
