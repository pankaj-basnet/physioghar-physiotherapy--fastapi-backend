"""Chat failures, shared by the REST routes and the WebSocket.

Each carries a stable machine ``code`` (clients switch on it) and a message
that is safe to show. The router maps them to an HTTP status; the socket sends
them as an ``error`` frame.
"""


class ChatError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class BadRequest(ChatError):
    pass


class Forbidden(ChatError):
    status_code = 403
    code = "forbidden"


class NotFound(ChatError):
    """Also what a non-member gets, so ids of other people's chats leak nothing."""

    status_code = 404
    code = "not_found"


class PayloadTooLarge(ChatError):
    status_code = 413
    code = "too_large"


class RateLimited(ChatError):
    status_code = 429
    code = "rate_limited"


class ChatUnavailable(ChatError):
    """CHAT_ENCRYPTION_KEYS is missing: chat is switched off, the rest of the API runs."""

    status_code = 503
    code = "chat_unavailable"
