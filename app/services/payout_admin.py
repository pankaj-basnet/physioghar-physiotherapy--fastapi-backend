"""The payout team's queue: list, detail and the three decisions.

A decision is a compare-and-set on the status the request is expected to have
(`update_many` filtered on it, then the changed-row count is checked), so two
admins acting on the same request cannot both win: the loser changes nothing and
gets a 409. Only the winner writes the audit entry.
"""

from datetime import UTC, datetime

from fastapi import HTTPException, status
from prisma import Prisma

from app.models.payout import payout_fields
from app.services.activity_log import log_admin_activity
from app.services.payouts import load_earnings

_WITH_THERAPIST = {"therapist": {"include": {"user": True}}}
_STATUSES = ("REQUESTED", "APPROVED", "PAID", "REJECTED")


def _search_where(search: str | None) -> dict:
    term = (search or "").strip()
    if not term:
        return {}
    match = {"contains": term, "mode": "insensitive"}
    return {
        "OR": [
            {"reference": match},
            {"therapist": {"is": {"name": match}}},
            {"therapist": {"is": {"user": {"is": {"name": match}}}}},
        ]
    }


async def list_queue(
    db: Prisma, status_filter: str, search: str | None, limit: int, cursor: str | None
):
    """One page of requests (newest first), the count per status, the next cursor."""
    base = _search_where(search)
    where = {**base, "status": status_filter} if status_filter != "ALL" else base
    options: dict = {}
    if cursor:
        options = {"cursor": {"id": cursor}, "skip": 1}
    rows = await db.payoutrequest.find_many(
        where=where,
        include=_WITH_THERAPIST,
        order=[{"requestedAt": "desc"}, {"id": "desc"}],
        take=limit + 1,
        **options,
    )
    counts = {"all": await db.payoutrequest.count(where=base)}
    for state in _STATUSES:
        counts[state.lower()] = await db.payoutrequest.count(
            where={**base, "status": state}
        )
    page = rows[:limit]
    return page, counts, (page[-1].id if len(rows) > limit else None)


async def _actors(db: Prisma, request) -> dict:
    ids = {request.approvedBy, request.paidBy, request.rejectedBy} - {None}
    users = await db.user.find_many(where={"id": {"in": list(ids)}}) if ids else []
    names = {u.id: u.name for u in users}

    def actor(admin_id):
        if not admin_id:
            return None
        return {"id": admin_id, "name": names.get(admin_id, "")}

    return {
        "approvedBy": actor(request.approvedBy),
        "paidBy": actor(request.paidBy),
        "rejectedBy": actor(request.rejectedBy),
    }


async def get_request(db: Prisma, request_id: str):
    request = await db.payoutrequest.find_unique(
        where={"id": request_id}, include=_WITH_THERAPIST
    )
    if not request:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return request


async def admin_detail(db: Prisma, request) -> dict:
    """`AdminPayoutDetail` fields: the request, the full account, who acted, the balance."""
    balance, _ = await load_earnings(db, request.therapistId)
    therapist = request.therapist
    return {
        **payout_fields(request),
        "account": {
            "type": request.accountType,
            "label": request.accountLabel,
            "number": request.accountNumber,
            "bankName": request.accountBankName,
        },
        "therapist": {
            "id": therapist.id,
            "name": therapist.user.name,
            "email": therapist.user.email,
            "phone": therapist.user.phone,
            "profileName": therapist.name,
        },
        **await _actors(db, request),
        "therapistBalance": {
            "available": float(balance.available),
            "totalEarned": float(balance.total_earned),
            "withdrawn": float(balance.withdrawn),
            "inProgress": float(balance.in_progress),
        },
    }


async def _decide(
    db: Prisma,
    admin,
    request_id: str,
    *,
    expected,
    changes: dict,
    conflict: str,
    action: str,
    metadata: dict,
):
    """Move a request out of the `expected` status(es); 409 when it is not in one.

    The change and its audit row commit together or not at all: a decision with
    no audit entry (or an audit entry for one that did not happen) cannot exist.
    """
    request = await get_request(db, request_id)
    async with db.tx() as tx:
        changed = await tx.payoutrequest.update_many(
            where={
                "id": request_id,
                "status": expected if isinstance(expected, str) else {"in": list(expected)},
            },
            data=changes,
        )
        if not changed:
            raise HTTPException(status.HTTP_409_CONFLICT, conflict)
        await log_admin_activity(
            tx,
            admin.id,
            action,
            "PayoutRequest",
            request_id,
            {"name": request.reference, "amount": float(request.amount), **metadata},
        )
    return await get_request(db, request_id)


async def approve(db: Prisma, admin, request_id: str):
    return await _decide(
        db,
        admin,
        request_id,
        expected="REQUESTED",
        changes={
            "status": "APPROVED",
            "approvedAt": datetime.now(UTC),
            "approvedBy": admin.id,
        },
        conflict="Payout is no longer requested",
        action="APPROVE_PAYOUT",
        metadata={},
    )


async def mark_paid(db: Prisma, admin, request_id: str, paid_reference: str | None):
    reference = (paid_reference or "").strip() or None
    return await _decide(
        db,
        admin,
        request_id,
        expected="APPROVED",
        changes={
            "status": "PAID",
            "paidAt": datetime.now(UTC),
            "paidBy": admin.id,
            "paidReference": reference,
        },
        conflict="Payout must be approved first",
        action="MARK_PAYOUT_PAID",
        metadata={"paidReference": reference},
    )


async def reject(db: Prisma, admin, request_id: str, reason: str):
    return await _decide(
        db,
        admin,
        request_id,
        expected=("REQUESTED", "APPROVED"),
        changes={
            "status": "REJECTED",
            "rejectedAt": datetime.now(UTC),
            "rejectedBy": admin.id,
            "rejectReason": reason,
        },
        conflict="Payout can no longer be rejected",
        action="REJECT_PAYOUT",
        metadata={"reason": reason},
    )
