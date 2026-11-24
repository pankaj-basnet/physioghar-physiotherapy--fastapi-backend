from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

# Canonical payment lifecycle statuses (stored in Payment.status). The allowed
# transitions between them live in state.py.
PENDING = "PENDING"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
REFUND_PENDING = "REFUND_PENDING"
PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
REFUNDED = "REFUNDED"

# Payment methods that go through a live gateway. A method is only payable if
# it is in this tuple (and configured), or is cash -- see registry.py. Every
# other method is refused: "card" used to fall through to the manual path and
# a booking was marked paid with no money taken.
# NOTE: connectips is method-gated for Phase 2 -- until the NCHL rail is
# implemented it must NOT be in this tuple.
GATEWAY_METHODS = ("esewa", "khalti", "fonepay", "stripe")

# Rationalised variants of a few "national" methods that share a gateway rail.
# Khalti/IME are merged (Khalti by IME), so both route to the khalti gateway.
_METHOD_ALIASES = {
    "imepay": "khalti",
}


def is_gateway_method(method: str) -> bool:
    return normalize_method(method) in GATEWAY_METHODS


def normalize_method(method: str) -> str:
    """Lowercase, alias-ised method key used to look up a gateway."""
    m = (method or "").strip().lower()
    return _METHOD_ALIASES.get(m, m)


class GatewayError(Exception):
    """A gateway responded with an error we did not expect."""


class GatewayConfigError(Exception):
    """The gateway is not configured (missing env vars / credentials)."""

    def __init__(self, message: str):
        super().__init__(message)


class GatewayUnsupported(Exception):
    """The gateway has no API for this operation (e.g. eSewa refunds)."""


@dataclass
class GatewayInitiation:
    """What the client needs to start a payment on the gateway's page.

    type:
      - "redirect"  -> client navigates to `url` (hosted checkout)
      - "form"      -> client auto-submits an HTML form to `url` with `form_fields`
      - "manual"    -> no outbound payment (cash / off-gateway); booking is final
    provider_ref: the gateway's handle for this attempt (Khalti pidx), stored on
      the PaymentAttempt so a later lookup can find it. Never sent to the client.
    """

    type: str
    url: str | None = None
    form_fields: dict[str, Any] | None = field(default_factory=dict)
    expires_at: datetime | None = None
    provider_ref: str | None = None


@dataclass
class GatewayVerification:
    """Result of a server-side verification call against the gateway.

    `ref` is the provider's settled transaction id; it becomes
    Payment.providerTxnId (unique per provider) on COMPLETED.
    """

    status: str
    ref: str | None = None
    detail: str | None = None
    amount: Decimal | None = None


@dataclass
class GatewayRefund:
    """Result of a provider refund call."""

    status: str  # COMPLETED | FAILED | PENDING (unknown outcome, retry by admin)
    provider_refund_id: str | None = None
    detail: str | None = None


class PaymentGateway:
    """Common interface every rail implements. `db` is passed in so a gateway
    can persist its own references (e.g. Khalti's pidx in transactionRef).

    Capabilities are declared, not assumed: a rail without a refund API sets
    `supports_refund = False` and refunds through it are executed by hand.
    """

    name: str = "manual"
    currencies: tuple[str, ...] = ("NPR",)
    min_amount: Decimal = Decimal("0")
    supports_refund: bool = False
    supports_partial_refund: bool = False
    supports_webhook: bool = False

    def is_configured(self) -> bool:
        return True

    def mode(self) -> str:
        """"test" or "live", for the admin gateway status page."""
        return "live"

    async def initiate(
        self, db, payment, payload: dict, *, request_ref: str | None = None
    ) -> GatewayInitiation:
        raise NotImplementedError

    async def verify(
        self, db, payment, params: dict, *, expected_ref: str | None = None
    ) -> GatewayVerification:
        raise NotImplementedError

    def callback_reference(self, params: dict) -> str | None:
        """The attempt reference a callback claims to be about (eSewa
        transaction_uuid, Khalti pidx), read *without* trusting it. The
        service matches it to a stored attempt before anything is verified."""
        return None

    def callback_is_authentic(self, params: dict) -> bool:
        """Cheap local authenticity check (signature) before any provider call.
        Rails whose callback carries no signature return True and rely on
        the provider lookup in `verify`."""
        return True

    async def lookup(self, db, payment, attempt) -> GatewayVerification:
        """Server-to-server status check with no callback (reconciliation)."""
        raise GatewayUnsupported(f"{self.name} has no status lookup")

    async def refund(
        self, payment, amount: Decimal, *, reason: str | None = None
    ) -> GatewayRefund:
        raise GatewayUnsupported(f"{self.name} has no refund API")
