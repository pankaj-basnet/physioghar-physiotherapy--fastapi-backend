"""Where a therapist is paid: the accounts she adds and how they are shown.

A payout account is an eSewa or Khalti wallet (a Nepali mobile number) or a bank
account. The full number is kept plain, because the payout team needs it to send
the money, and goes out only on the admin detail endpoint; everything the
therapist sees carries the mask. Validation errors never repeat the number.
"""

import re
from datetime import UTC, datetime

from fastapi import HTTPException, status
from prisma import Prisma
from prisma.errors import UniqueViolationError

ACCOUNT_TYPES = ("ESEWA", "KHALTI", "BANK")
WALLET_TYPES = ("ESEWA", "KHALTI")
MAX_ACTIVE_ACCOUNTS = 5
IN_FLIGHT = ["REQUESTED", "APPROVED"]

_WALLET_LABELS = {"ESEWA": "eSewa", "KHALTI": "Khalti"}
# `[0-9]`, not `\d`: that also matches Devanagari and other scripts' digits, which
# would store a second, different-looking spelling of the same account.
_MOBILE = re.compile(r"9[678][0-9]{8}")
_BANK_NUMBER = re.compile(r"[0-9]{6,25}")
_SEPARATORS = re.compile(r"[\s-]")
_BULLET = "\u2022"


def normalize_mobile(raw: str) -> str:
    """A Nepali mobile as its ten digits; ValueError for anything else.

    Spaces and dashes go, and so does a `+977`, `977` or `00977` country prefix
    (`977` only when it makes the number thirteen digits, so a ten-digit number
    that happens to start with those three digits is not cut).
    """
    text = _SEPARATORS.sub("", raw or "")
    if text.startswith("00977"):
        text = text[5:]
    elif text.startswith("+977"):
        text = text[4:]
    elif text.startswith("977") and len(text) == 13:
        text = text[3:]
    if not _MOBILE.fullmatch(text):
        raise ValueError("Enter a valid Nepali mobile number")
    return text


def normalize_bank_number(raw: str) -> str:
    text = _SEPARATORS.sub("", raw or "")
    if not _BANK_NUMBER.fullmatch(text):
        raise ValueError("A bank account number has 6 to 25 digits")
    return text


def normalize_account(
    type_: str, number: str, bank_name: str | None
) -> tuple[str, str | None]:
    """The number and bank name as they are stored; ValueError when invalid."""
    if type_ in WALLET_TYPES:
        return normalize_mobile(number), None
    if type_ == "BANK":
        name = (bank_name or "").strip()
        if not 2 <= len(name) <= 60:
            raise ValueError("Enter the bank name (2 to 60 characters)")
        return normalize_bank_number(number), name
    raise ValueError("Unknown account type")


def mask_number(type_: str, number: str) -> str:
    """`98•••••210` for a wallet, `••••3921` for a bank account."""
    if type_ in WALLET_TYPES:
        return f"{number[:2]}{_BULLET * 5}{number[-3:]}"
    return f"{_BULLET * 4}{number[-4:]}"


def account_label(type_: str, bank_name: str | None) -> str:
    return _WALLET_LABELS.get(type_) or bank_name or "Bank"


async def lock_therapist_payouts(tx: Prisma, therapist_id: str) -> None:
    """Hold this therapist's payout lock until the transaction ends.

    Everything that moves her balance or her accounts (a new request, a new
    account, a removal) takes it first, so two of them can never interleave: two
    simultaneous requests cannot overdraw, and an account cannot be removed in the
    instant a request starts to use it. The cast keeps the driver from having to
    read back a `void`.
    """
    await tx.query_raw(
        "SELECT pg_advisory_xact_lock(hashtext($1))::text AS locked", therapist_id
    )


async def list_accounts(db: Prisma, therapist_id: str):
    return await db.payoutaccount.find_many(
        where={"therapistId": therapist_id, "deletedAt": None},
        order={"createdAt": "asc"},
    )


async def create_account(
    db: Prisma,
    therapist_id: str,
    type_: str,
    number: str,
    bank_name: str | None,
):
    """Add an account (already normalised). 409 for a duplicate or a sixth."""
    async with db.tx() as tx:
        await lock_therapist_payouts(tx, therapist_id)
        duplicate = await tx.payoutaccount.find_first(
            where={
                "therapistId": therapist_id,
                "type": type_,
                "number": number,
                "deletedAt": None,
            }
        )
        if duplicate:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "This account is already in your list"
            )
        active = await tx.payoutaccount.count(
            where={"therapistId": therapist_id, "deletedAt": None}
        )
        if active >= MAX_ACTIVE_ACCOUNTS:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"You can keep at most {MAX_ACTIVE_ACCOUNTS} payout accounts",
            )
        try:
            return await tx.payoutaccount.create(
                data={
                    "therapistId": therapist_id,
                    "type": type_,
                    "number": number,
                    "bankName": bank_name,
                }
            )
        except UniqueViolationError:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "This account is already in your list"
            )


async def remove_account(db: Prisma, therapist_id: str, account_id: str) -> None:
    """Soft-delete one of the therapist's accounts unless a request is using it."""
    async with db.tx() as tx:
        await lock_therapist_payouts(tx, therapist_id)
        account = await tx.payoutaccount.find_first(
            where={"id": account_id, "therapistId": therapist_id, "deletedAt": None}
        )
        if not account:
            raise HTTPException(status.HTTP_404_NOT_FOUND)
        in_flight = await tx.payoutrequest.count(
            where={"accountId": account_id, "status": {"in": IN_FLIGHT}}
        )
        if in_flight:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A payout to this account is still in progress",
            )
        await tx.payoutaccount.update(
            where={"id": account_id}, data={"deletedAt": datetime.now(UTC)}
        )
