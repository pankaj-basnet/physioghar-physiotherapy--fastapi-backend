"""Stripe -- interface only, pending merchant eligibility.

Stripe requires a legal entity in a country Stripe supports, and Nepal is not
one. Until the business has such an entity (and a Stripe account under it),
this rail refuses every operation. When it does, the implementation is hosted
Checkout Sessions (no card data touches this server), the signed webhook at
POST /payments/webhooks/stripe as the source of truth, and the Refunds API --
see docs/payments.md, "Stripe".
"""

from app import settings

from .gateway import GatewayConfigError, PaymentGateway


class StripeGateway(PaymentGateway):
    name = "stripe"
    currencies = ("USD",)
    supports_refund = True
    supports_partial_refund = True
    supports_webhook = True

    def is_configured(self) -> bool:
        return False

    def mode(self) -> str:
        key = settings.stripe_secret_key or ""
        return "live" if key.startswith("sk_live_") else "test"

    def _refuse(self):
        raise GatewayConfigError(
            "Card payments are not available yet — Stripe needs a merchant "
            "entity in a Stripe-supported country."
        )

    async def initiate(self, db, payment, payload, *, request_ref=None):
        self._refuse()

    async def verify(self, db, payment, params, *, expected_ref=None):
        self._refuse()
