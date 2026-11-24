"""Persisted inbox for gateway callbacks and webhooks.

Every callback is written here *before* it is acted on. A replay (same
provider + event id) is recognised and not processed twice; a callback whose
processing crashed stays RECEIVED/FAILED and reconciliation picks it up again.
Payloads are stored with secrets redacted.
"""

import base64
import hashlib
import json
import logging
from datetime import datetime, timezone

from prisma import Json, Prisma

logger = logging.getLogger(__name__)

RECEIVED = "RECEIVED"
PROCESSED = "PROCESSED"
IGNORED = "IGNORED"
FAILED = "FAILED"

MAX_ATTEMPTS = 5

# Never persisted or logged, whatever a provider or client puts in a payload.
_REDACT = {"signature", "token", "secret", "password", "card", "card_number", "cvv", "cvc"}


def _redact_encoded_json(value: str) -> str:
    """eSewa puts its whole signed response in a base64 JSON `data` field.
    Redacting only the outer keys left the signature inside that blob in the
    database, so decode it, clean it and put the safe copy back."""
    if not isinstance(value, str) or not value:
        return value
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
        decoded = json.loads(raw)
    except Exception:
        # Cannot prove the blob has no signature: store no part of it.
        return "[redacted]"
    if not isinstance(decoded, dict):
        return "[redacted]"
    try:
        safe = json.dumps(redact(decoded), separators=(",", ":"))
    except Exception:
        return "[redacted]"
    return base64.b64encode(safe.encode()).decode()


def redact(payload: dict) -> dict:
    clean = {}
    for key, value in (payload or {}).items():
        if str(key).lower() in _REDACT:
            clean[key] = "[redacted]"
        elif isinstance(value, dict):
            clean[key] = redact(value)
        elif str(key).lower() == "data" and isinstance(value, str):
            clean[key] = _redact_encoded_json(value)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            clean[key] = value if not isinstance(value, str) else value[:2000]
        else:
            clean[key] = str(value)[:2000]
    return clean


def payload_digest(payload: dict) -> str:
    """Stable id for a callback with no provider event id. The *raw* payload
    is hashed (signature included), so the same callback replayed is the
    same event and a different one is not."""
    canonical = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def record_event(
    db: Prisma,
    *,
    provider: str,
    event_type: str,
    payload: dict,
    payment_id: str | None = None,
    event_id: str | None = None,
    signature_valid: bool | None = None,
):
    """Insert the event, or return the existing one. Returns `(event, is_new)`."""
    event_id = event_id or payload_digest(payload)
    existing = await db.paymentevent.find_unique(
        where={"provider_eventId": {"provider": provider, "eventId": event_id}}
    )
    if existing:
        return existing, False
    try:
        event = await db.paymentevent.create(
            data={
                "provider": provider,
                "eventId": event_id,
                "eventType": event_type,
                "paymentId": payment_id,
                "payload": Json(redact(payload)),
                "signatureValid": signature_valid,
            }
        )
    except Exception as exc:
        # Lost a race with an identical concurrent callback: it is a replay.
        if type(exc).__name__ == "UniqueViolationError":
            existing = await db.paymentevent.find_unique(
                where={"provider_eventId": {"provider": provider, "eventId": event_id}}
            )
            if existing:
                return existing, False
        raise
    return event, True


async def finish_event(db: Prisma, event, status: str, error: str | None = None) -> None:
    """Never raises: the payment change it records has already happened."""
    if event is None:
        return
    try:
        await db.paymentevent.update(
            where={"id": event.id},
            data={
                "processingStatus": status,
                "attempts": {"increment": 1},
                "lastError": (error or "")[:500] or None,
                "processedAt": datetime.now(timezone.utc) if status != FAILED else None,
            },
        )
    except Exception:
        logger.exception("Could not update payment event %s", getattr(event, "id", "?"))
