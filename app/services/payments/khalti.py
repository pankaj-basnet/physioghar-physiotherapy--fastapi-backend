import logging
from decimal import Decimal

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
    GatewayRefund,
    GatewayVerification,
    PaymentGateway,
)
from .money import to_minor_units

logger = logging.getLogger(__name__)

_BASE_URLS = {
    "test": "https://dev.khalti.com/api/v2/",
    "live": "https://khalti.com/api/v2/",
}

# The refund API lives outside /v2 (docs.khalti.com/api/refund/).
_REFUND_URLS = {
    "test": "https://dev.khalti.com/api/merchant-transaction/{txn}/refund/",
    "live": "https://khalti.com/api/merchant-transaction/{txn}/refund/",
}

# Khalti lookup treats exactly these as conclusive failures. A refund (full
# or partial) is not a success either: the money is not available to book a
# visit, so it ends the checkout rather than promoting a hold.
_FAILED_STATUSES = {
    "Canceled", "Cancelled", "Expired", "Failed", "User canceled",
    "Refunded", "Partially Refunded",
}

_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


def _base_url(env: str) -> str:
    return _BASE_URLS.get(env, _BASE_URLS["test"])


def _json_body(resp, context: str) -> dict:
    """A 200 from Khalti can still carry an HTML error page or a JSON array."""
    try:
        body = resp.json()
    except ValueError:
        raise GatewayError(f"Khalti {context} returned unreadable JSON")
    if not isinstance(body, dict):
        raise GatewayError(f"Khalti {context} returned an unexpected response")
    return body


def _error_detail(resp) -> str:
    try:
        body = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("error_key") or f"HTTP {resp.status_code}")
    return f"HTTP {resp.status_code}"


class KhaltiGateway(PaymentGateway):
    """Khalti KPG-2 web checkout. Initiate returns a hosted payment_url; the
    browser comes back with `pidx`; the lookup API is the source of truth.
    No webhook. Refunds (full and partial) through the merchant refund API."""

    name = "khalti"
    currencies = ("NPR",)
    # KPG-2 rejects amounts under Rs 10 (1000 paisa).
    min_amount = Decimal("10")
    supports_refund = True
    supports_partial_refund = True

    def is_configured(self) -> bool:
        return bool(settings.khalti_secret_key)

    def mode(self) -> str:
        return "live" if settings.khalti_env == "live" else "test"

    def _auth_headers(self) -> dict:
        key = settings.khalti_secret_key
        if not key:
            raise GatewayConfigError(
                "Khalti is not configured — add KHALTI_SECRET_KEY to pvc-api/.env"
            )
        return {"Authorization": f"Key {key}"}

    async def initiate(
        self, db, payment, payload: dict, *, request_ref: str | None = None
    ) -> GatewayInitiation:
        headers = self._auth_headers()
        customer = payload.get("customer") or {}

        body = {
            "return_url": settings.khalti_return_url,
            "website_url": settings.app_public_url,
            "amount": to_minor_units(payment.amount, "NPR"),  # NPR -> paisa
            # Stays "pymt-{payment id}" for every attempt: the web callback
            # route reads the payment id out of it. The pidx tells attempts apart.
            "purchase_order_id": f"pymt-{payment.id}",
            "purchase_order_name": payload.get("description") or "Home physio session",
            "customer_info": {
                "name": customer.get("name") or "Patient",
                "email": customer.get("email") or "",
                "phone": customer.get("phone") or "",
            },
        }

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(
                    _base_url(settings.khalti_env) + "epayment/initiate/",
                    json=body,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise GatewayError(f"Khalti initiate network error: {type(exc).__name__}")

        if resp.status_code not in (200, 201):
            raise GatewayError(
                f"Khalti initiate failed ({resp.status_code}): {_error_detail(resp)}"
            )

        data = _json_body(resp, "initiate")
        pidx = data.get("pidx")
        if not pidx:
            raise GatewayError("Khalti initiate returned no pidx")

        # Persist pidx so a later lookup/status refresh can resolve this payment.
        await db.payment.update(
            where={"id": payment.id}, data={"transactionRef": pidx}
        )

        return GatewayInitiation(
            type="redirect",
            url=data.get("payment_url"),
            expires_at=None,
            provider_ref=pidx,
        )

    def callback_reference(self, params: dict) -> str | None:
        pidx = params.get("pidx")
        return pidx if isinstance(pidx, str) and pidx else None

    async def verify(
        self, db, payment, params: dict, *, expected_ref: str | None = None
    ) -> GatewayVerification:
        headers = self._auth_headers()
        # The pidx this payment was issued: the attempt's, or (legacy rows)
        # the one stored in transactionRef at initiate-time.
        stored_pidx = expected_ref or payment.transactionRef or ""
        callback_pidx = params.get("pidx") or ""
        # The callback must not be able to settle this payment with a *different*
        # pidx (e.g. a cheap payment the same user already completed).
        if callback_pidx and stored_pidx and callback_pidx != stored_pidx:
            return GatewayVerification(
                FAILED, detail="Khalti pidx does not match this payment"
            )
        pidx = callback_pidx or stored_pidx
        if not pidx:
            return GatewayVerification(FAILED, detail="Missing Khalti pidx")
        return await self._lookup(payment, pidx, headers)

    async def lookup(self, db, payment, attempt) -> GatewayVerification:
        headers = self._auth_headers()
        pidx = getattr(attempt, "providerRef", None) or payment.transactionRef
        if not pidx:
            return GatewayVerification(PENDING, detail="No Khalti pidx recorded")
        return await self._lookup(payment, pidx, headers)

    async def _lookup(self, payment, pidx: str, headers: dict) -> GatewayVerification:
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(
                    _base_url(settings.khalti_env) + "epayment/lookup/",
                    json={"pidx": pidx},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise GatewayError(f"Khalti lookup network error: {type(exc).__name__}")

        if resp.status_code != 200:
            raise GatewayError(
                f"Khalti lookup failed ({resp.status_code}): {_error_detail(resp)}"
            )

        data = _json_body(resp, "lookup")
        status = data.get("status", "")

        # The lookup is bound to a pidx we requested; if Khalti also names the
        # order, it must be ours. A mismatched order id is never spent on this
        # payment, even when the amount happens to agree.
        order_id = data.get("purchase_order_id")
        if order_id is not None and str(order_id) != f"pymt-{payment.id}":
            return GatewayVerification(FAILED, detail="Khalti order id does not match this payment")

        if status == "Completed":
            # Only "Completed" means the money arrived. Bind the settled amount
            # to this payment (Khalti reports paisa). Exact paisa equality:
            # int(Decimal(...)) used to silently truncate a fractional amount
            # and accept it as the whole-rupee charge.
            total_amount = data.get("total_amount")
            if total_amount is None:
                return GatewayVerification(
                    FAILED, detail="Khalti did not return a settled amount"
                )
            try:
                paid = Decimal(str(total_amount))
                expected = Decimal(to_minor_units(payment.amount, "NPR"))
            except Exception:
                return GatewayVerification(FAILED, detail="Khalti returned an invalid amount")
            if paid != expected:
                return GatewayVerification(
                    FAILED, detail="Khalti amount does not match the payment amount"
                )
            return GatewayVerification(
                COMPLETED,
                ref=data.get("transaction_id") or None,
                amount=paid / 100,
                detail=f"Khalti status: {status}",
            )
        if status in _FAILED_STATUSES:
            return GatewayVerification(CANCELLED, detail=f"Khalti status: {status}")
        return GatewayVerification(PENDING, detail=f"Khalti status: {status}")

    async def refund(
        self, payment, amount: Decimal, *, reason: str | None = None
    ) -> GatewayRefund:
        headers = self._auth_headers()
        txn = getattr(payment, "providerTxnId", None)
        if not txn:
            return GatewayRefund(FAILED, detail="Payment has no Khalti transaction id")
        url = _REFUND_URLS.get(settings.khalti_env, _REFUND_URLS["test"]).format(txn=txn)
        full = to_minor_units(amount) == to_minor_units(payment.amount)
        # A full refund takes no body; a partial one takes the paisa amount.
        body = None if full else {"amount": to_minor_units(amount)}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                resp = await client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            # The request may or may not have reached Khalti: stay PROCESSING
            # and let an admin check before retrying, never assume either way.
            return GatewayRefund(
                PENDING, detail=f"Khalti refund network error: {type(exc).__name__}"
            )
        if resp.status_code == 200:
            return GatewayRefund(COMPLETED, provider_refund_id=txn,
                                 detail=_error_detail(resp))
        return GatewayRefund(FAILED, detail=f"Khalti refund failed: {_error_detail(resp)}")
