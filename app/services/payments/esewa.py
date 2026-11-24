import base64
import hashlib
import hmac
import json
import logging

import httpx

from app import settings

from .gateway import (
    CANCELLED,
    COMPLETED,
    FAILED,
    PENDING,
    GatewayConfigError,
    GatewayError,
    GatewayInitiation,
    GatewayVerification,
    PaymentGateway,
)
from .money import amounts_equal, format_amount, to_decimal

logger = logging.getLogger(__name__)

SIGNED_FIELD_NAMES = "total_amount,transaction_uuid,product_code"

_ENDPOINTS = {
    "uat": {
        "form": "https://rc-epay.esewa.com.np/api/epay/main/v2/form",
        "status": "https://rc.esewa.com.np/api/epay/transaction/status/",
    },
    "prod": {
        "form": "https://epay.esewa.com.np/api/epay/main/v2/form",
        "status": "https://esewa.com.np/api/epay/transaction/status/",
    },
}

# Status-check answers that mean the money will never arrive.
_FAILED_STATUSES = {"NOT_FOUND", "CANCELED", "CANCELLED", "FULL_REFUND", "PARTIAL_REFUND"}
# The fields ePay v2 always signs. A callback that signs only a subset (or
# repeats a name) is not authentic even if its HMAC happens to verify.
_REQUIRED_SIGNED_FIELDS = {"total_amount", "transaction_uuid", "product_code", "status"}

_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


def _endpoints(env: str) -> dict:
    return _ENDPOINTS.get(env, _ENDPOINTS["uat"])


def _hmac_base64(message: str, secret: str) -> str:
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _build_signed_message(amount, txn_uuid: str, product_code: str) -> str:
    return (
        f"total_amount={amount},"
        f"transaction_uuid={txn_uuid},"
        f"product_code={product_code}"
    )


def _sign(amount, txn_uuid: str, product_code: str, secret: str) -> str:
    return _hmac_base64(_build_signed_message(amount, txn_uuid, product_code), secret)


def _verify_response_signature(data: dict, secret: str) -> bool:
    """Verify the HMAC signature eSewa puts on its success/status payload.

    eSewa signs every field listed in `signed_field_names`, concatenated in
    exactly that order as `field=value,field=value,...`, then base64-encodes
    the HMAC-SHA256 with the merchant secret.
    """
    supplied = data.get("signature") or ""
    field_names = [f.strip() for f in (data.get("signed_field_names") or "").split(",") if f.strip()]
    # The list comes from the callback, so a forged one could omit the amount
    # and uuid from the HMAC while still passing a naive check. Require the
    # canonical fields exactly once before trusting the digest at all.
    if not _REQUIRED_SIGNED_FIELDS.issubset(field_names):
        return False
    if len(field_names) != len(set(field_names)):
        return False
    message = ",".join(f"{name}={data.get(name, '')}" for name in field_names)
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    try:
        actual = base64.b64decode(supplied)
    except Exception:
        return False
    return hmac.compare_digest(actual, expected)


def _decode_callback_data(raw: str) -> dict:
    """eSewa returns `?data=<base64>` of a JSON object. Decode it leniently."""
    padded = raw + "=" * (-len(raw) % 4)
    try:
        decoded = base64.b64decode(padded)
    except Exception:
        raise GatewayError("Could not decode eSewa callback payload")
    try:
        data = json.loads(decoded)
    except Exception:
        raise GatewayError("eSewa callback payload is not valid JSON")
    if not isinstance(data, dict):
        raise GatewayError("eSewa callback payload is not an object")
    return data


def _config_error() -> GatewayConfigError:
    return GatewayConfigError(
        "eSewa is not configured — add ESEWA_SECRET_KEY to pvc-api/.env"
    )


class EsewaGateway(PaymentGateway):
    """eSewa ePay v2. Signed form POST; browser redirect back with a signed
    `data` payload; server-side status API. No webhook and no refund API --
    refunds are made in the eSewa merchant panel and recorded by an admin."""

    name = "esewa"
    currencies = ("NPR",)

    def is_configured(self) -> bool:
        return bool(settings.esewa_secret_key)

    def mode(self) -> str:
        return "live" if settings.esewa_env == "prod" else "test"

    async def initiate(
        self, db, payment, payload: dict, *, request_ref: str | None = None
    ) -> GatewayInitiation:
        secret = settings.esewa_secret_key
        if not secret:
            raise _config_error()

        # The stored amount is already whole rupees (money.gateway_total), so
        # this is exactly what verify() later compares against.
        amount = format_amount(payment.amount)
        # One transaction_uuid per attempt: eSewa refuses a reused one.
        txn_uuid = request_ref or payment.id
        endpoints = _endpoints(settings.esewa_env)

        signature = _sign(amount, txn_uuid, settings.esewa_product_code, secret)

        form_fields = {
            "amount": amount,
            # eSewa rebuilds the signed message from the *posted* fields named
            # in `signed_field_names`, and that list starts with total_amount.
            # It was signed but never sent, so eSewa had nothing to rebuild
            # from and answered ES104 "Invalid payload signature" to every
            # single checkout — the integration had never completed a payment.
            #
            # total_amount = amount + tax + service charge + delivery charge.
            # The three extras are zero here, so it equals amount; it is still
            # computed rather than aliased, because the day one of them stops
            # being zero the signature has to follow.
            "total_amount": amount,
            "tax_amount": "0",
            "product_service_charge": "0",
            "product_delivery_charge": "0",
            "product_code": settings.esewa_product_code,
            "transaction_uuid": txn_uuid,
            "signed_field_names": SIGNED_FIELD_NAMES,
            "signature": signature,
            "success_url": settings.esewa_success_url,
            "failure_url": settings.esewa_failure_url,
        }
        return GatewayInitiation(
            type="form", url=endpoints["form"], form_fields=form_fields,
            provider_ref=txn_uuid,
        )

    def callback_reference(self, params: dict) -> str | None:
        raw = params.get("data")
        if not raw:
            return None
        try:
            data = _decode_callback_data(raw)
        except GatewayError:
            return None
        ref = data.get("transaction_uuid")
        return ref if isinstance(ref, str) and ref else None

    def callback_is_authentic(self, params: dict) -> bool:
        secret = settings.esewa_secret_key
        raw = params.get("data")
        if not secret or not raw:
            return False
        try:
            data = _decode_callback_data(raw)
        except GatewayError:
            return False
        return _verify_response_signature(data, secret)

    async def verify(
        self, db, payment, params: dict, *, expected_ref: str | None = None
    ) -> GatewayVerification:
        secret = settings.esewa_secret_key
        if not secret:
            raise _config_error()

        raw = params.get("data")
        if not raw:
            return GatewayVerification(FAILED, detail="Missing eSewa callback data")

        data = _decode_callback_data(raw)

        if not _verify_response_signature(data, secret):
            return GatewayVerification(FAILED, detail="eSewa callback signature invalid")

        if data.get("product_code") != settings.esewa_product_code:
            return GatewayVerification(FAILED, detail="eSewa product code mismatch")

        status = str(data.get("status") or "").upper()
        if status != "COMPLETE":
            # An explicit refusal ends the checkout. An unknown/transient
            # answer must stay PENDING so reconciliation asks eSewa again;
            # treating it as CANCELLED used to hide money that arrived later.
            if status in _FAILED_STATUSES:
                return GatewayVerification(CANCELLED, detail=f"eSewa status: {status}")
            return GatewayVerification(PENDING, detail=f"eSewa status: {status or 'unknown'}")

        # Replay protection: the transaction_uuid we signed must be this
        # payment's (this attempt's) -- a signed callback for some other,
        # cheaper payment cannot settle this one.
        expected = expected_ref or payment.id
        if data.get("transaction_uuid") != expected:
            return GatewayVerification(FAILED, detail="eSewa transaction_uuid mismatch")

        # Amount tamper detection against the stored booking.
        try:
            returned_amount = to_decimal(data.get("total_amount"))
        except ValueError:
            return GatewayVerification(FAILED, detail="eSewa total_amount invalid")
        if not amounts_equal(returned_amount, payment.amount):
            return GatewayVerification(FAILED, detail="eSewa amount mismatch")

        # The signed redirect is not enough on its own: confirm with eSewa's
        # status API, server to server. A definite "not complete" fails the
        # payment; a network hiccup leaves it PENDING for reconciliation
        # rather than settling on the browser's word.
        status_result = await self._status_check(payment, expected)
        if status_result.status != COMPLETED:
            return status_result

        return GatewayVerification(
            COMPLETED,
            ref=data.get("transaction_code") or status_result.ref or None,
            amount=returned_amount,
        )

    async def lookup(self, db, payment, attempt) -> GatewayVerification:
        if not settings.esewa_secret_key:
            raise _config_error()
        ref = getattr(attempt, "requestRef", None) or payment.id
        return await self._status_check(payment, ref)

    async def _status_check(self, payment, txn_uuid: str) -> GatewayVerification:
        endpoints = _endpoints(settings.esewa_env)
        params = {
            "product_code": settings.esewa_product_code,
            "total_amount": format_amount(payment.amount),
            "transaction_uuid": txn_uuid,
        }
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.get(endpoints["status"], params=params)
        except httpx.HTTPError as exc:
            logger.warning("eSewa status check unavailable: %s", type(exc).__name__)
            return GatewayVerification(PENDING, detail="eSewa status check unavailable")

        if resp.status_code != 200:
            logger.warning("eSewa status check HTTP %s", resp.status_code)
            return GatewayVerification(PENDING, detail=f"eSewa status HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            return GatewayVerification(PENDING, detail="eSewa status response unreadable")
        if not isinstance(body, dict):
            return GatewayVerification(PENDING, detail="eSewa status response unexpected")

        # The status endpoint is queried by uuid, but a proxy/cached response
        # could still describe a different transaction. Bind whatever identity
        # fields it returns to what we asked for before acting on it.
        returned_uuid = body.get("transaction_uuid")
        if returned_uuid is not None and str(returned_uuid) != txn_uuid:
            return GatewayVerification(PENDING, detail="eSewa status uuid mismatch")
        code = body.get("product_code")
        if code is not None and str(code) != settings.esewa_product_code:
            return GatewayVerification(PENDING, detail="eSewa status product code mismatch")
        amount = body.get("total_amount")
        if amount is not None:
            try:
                if not amounts_equal(to_decimal(amount), payment.amount):
                    return GatewayVerification(PENDING, detail="eSewa status amount mismatch")
            except ValueError:
                return GatewayVerification(PENDING, detail="eSewa status amount invalid")

        status = str(body.get("status") or "").upper()
        if status == "COMPLETE":
            return GatewayVerification(COMPLETED, ref=body.get("ref_id") or None)
        if status in _FAILED_STATUSES:
            # Keep the provider's own word in the audit trail: a refund is not
            # the same story as a plain cancellation.
            return GatewayVerification(CANCELLED, detail=f"eSewa status: {status}")
        return GatewayVerification(PENDING, detail=f"eSewa status: {status or 'unknown'}")
