"""The payment methods an admin offers patients, from one place.

The list lives in the `payment-methods` setting, which admins edit from the
admin settings screen (on/off and order). Credentials never live here: a
gateway can only take money once its keys are set in the server's
environment (`registry.is_payable_method`). A method is offered only when it
is both enabled here and payable.
"""

import json
import logging

from prisma import Prisma

from app.services.payments.gateway import normalize_method
from app.services.payments.registry import all_gateways
from app.services.settings import get_setting

logger = logging.getLogger(__name__)

PAYMENT_METHODS_KEY = "payment-methods"

# What a fresh database starts with. Icons may be a local brand asset path
# (served by the frontend from /public/payment-icons) or an emoji fallback.
PAYMENT_METHOD_CATALOG = [
    {"id": "esewa", "label": "eSewa", "icon": "/payment-icons/esewa.svg", "type": "nepal", "subtype": "Digital wallet"},
    {"id": "khalti", "label": "Khalti/IME Pay", "icon": "/payment-icons/khalti.svg", "type": "nepal", "subtype": "Digital wallet"},
    {"id": "cash", "label": "Cash", "icon": "\U0001f4b5", "type": "nepal", "subtype": "Pay on visit"},
    {"id": "card", "label": "Card", "icon": "/payment-icons/card.svg", "type": "international", "subtype": "Credit/Debit"},
    {"id": "paypal", "label": "PayPal", "icon": "/payment-icons/paypal.svg", "type": "international", "subtype": "Online wallet"},
    {"id": "googlepay", "label": "Google Pay", "icon": "/payment-icons/googlepay.svg", "type": "international", "subtype": "Mobile wallet"},
    {"id": "applepay", "label": "Apple Pay", "icon": "/payment-icons/applepay.svg", "type": "international", "subtype": "Mobile wallet"},
]

# IME Pay merged into Khalti, and ConnectIPS has no rail. Rows left over from
# before those changes are dropped.
RETIRED_METHOD_IDS = frozenset({"imepay", "connectips"})


def _row_id(row: dict) -> str:
    return str(row.get("id", "")).strip().lower()


def known_method_ids() -> set[str]:
    """Every id the platform knows, whether or not it can take money yet."""
    return {m["id"] for m in PAYMENT_METHOD_CATALOG} | set(all_gateways())


def merge_catalog(stored: list[dict]) -> list[dict]:
    """Bring a stored list up to date without touching what an admin set.

    Order, labels, icons and on/off stay as they are. New catalog methods are
    added at the end and retired ones removed.
    """
    kept = [m for m in stored if _row_id(m) not in RETIRED_METHOD_IDS]
    present = {_row_id(m) for m in kept}
    return kept + [m for m in PAYMENT_METHOD_CATALOG if m["id"] not in present]


def prepare_method_list(submitted: list[dict], stored: list[dict]) -> list[dict]:
    """Validate an admin's list and return it ready to store.

    Raises ValueError with a message the admin can act on. Removing a method
    is refused because the list is also what booking checks: an admin who
    wants a method gone turns it off.
    """
    known = known_method_ids()
    rows = [{**m, "id": _row_id(m)} for m in submitted]
    ids = [m["id"] for m in rows]

    unknown = sorted(set(ids) - known)
    if unknown:
        raise ValueError(f"Unknown payment method: {', '.join(unknown)}.")

    if len(ids) != len({normalize_method(i) for i in ids}):
        raise ValueError("Each payment method can appear only once.")

    missing = sorted(({_row_id(m) for m in stored} & known) - set(ids))
    if missing:
        raise ValueError(
            f"Turn {', '.join(missing)} off instead of removing it from the list."
        )
    return rows


async def load_payment_methods(db: Prisma) -> list[dict]:
    row = await get_setting(db, PAYMENT_METHODS_KEY)
    return json.loads(row.jsonValue) if row else []


async def is_method_enabled(db: Prisma, method: str) -> bool:
    """May a patient choose this method, as far as the admin's list goes?

    A method is allowed when the list has it switched on. With no list stored,
    or one that can't be read, booking behaves as before: whether the method
    can take money is still checked separately.
    """
    try:
        methods = await load_payment_methods(db)
        if not methods:
            return True
        wanted = normalize_method(method)
        for m in methods:
            if normalize_method(m.get("id", "")) == wanted:
                return bool(m.get("enabled", True))
        return False
    except Exception:
        logger.exception("Could not read the payment methods; allowing %s", method)
        return True
