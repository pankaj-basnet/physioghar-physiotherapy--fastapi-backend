"""Money arithmetic for payments. Decimal only -- never float.

Rules (see docs/payments.md):
- Amounts are stored with 2 decimal places in the invoice currency.
- NPR gateway charges are whole rupees: eSewa and Khalti both settle in
  rupees/paisa, and the platform fee is already whole rupees. A total is
  rounded half-up to the rupee *before* the payment row is written, so what
  is stored is exactly what the gateway is asked to charge.
- There is no silent currency conversion. A provider that cannot charge the
  invoice currency is refused, not converted.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

TWO_PLACES = Decimal("0.01")
WHOLE = Decimal("1")

# ISO 4217 currencies without a minor unit that a provider might see.
_ZERO_DECIMAL = {"JPY", "KRW", "VND"}


def to_decimal(value) -> Decimal:
    """Exact Decimal for anything the DB, a request or a provider hands us.

    Floats go through `str()` so 1575.0 becomes Decimal("1575.0"), not the
    binary expansion. Provider strings may carry thousands separators
    ("1,575.0" from eSewa). Raises ValueError on garbage.
    """
    if isinstance(value, Decimal):
        return value
    if value is None or isinstance(value, bool):
        raise ValueError(f"not an amount: {value!r}")
    text = str(value).replace(",", "").strip()
    try:
        result = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"not an amount: {value!r}")
    if not result.is_finite():
        raise ValueError(f"not an amount: {value!r}")
    return result


def quantize(value, currency: str = "NPR") -> Decimal:
    """Round to the currency's minor unit, half-up."""
    places = WHOLE if (currency or "NPR").upper() in _ZERO_DECIMAL else TWO_PLACES
    return to_decimal(value).quantize(places, rounding=ROUND_HALF_UP)


def gateway_total(value, currency: str = "NPR") -> Decimal:
    """The amount a booking charges: whole rupees for NPR, else minor units."""
    if (currency or "NPR").upper() == "NPR":
        return to_decimal(value).quantize(WHOLE, rounding=ROUND_HALF_UP)
    return quantize(value, currency)


def to_minor_units(value, currency: str = "NPR") -> int:
    """Paisa for NPR, cents for USD. Refuses fractions of a minor unit."""
    amount = to_decimal(value)
    if (currency or "NPR").upper() in _ZERO_DECIMAL:
        minor = amount
    else:
        minor = amount * 100
    if minor != minor.to_integral_value():
        raise ValueError(f"{amount} has more precision than {currency} allows")
    return int(minor)


def format_amount(value) -> str:
    """How a gateway expects an amount in a form field: "1575" or "1575.50"."""
    amount = quantize(value)
    if amount == amount.to_integral_value():
        return str(int(amount))
    return f"{amount:.2f}"


def amounts_equal(a, b) -> bool:
    try:
        return quantize(a) == quantize(b)
    except ValueError:
        return False
