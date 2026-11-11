from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from prisma import Prisma

from app import get_admin_user, get_db
from app.models.payout import (
    AdminPayoutDetail,
    AdminQueue,
    AdminQueueCounts,
    AdminQueueItem,
    AdminTherapistBrief,
    MarkPaidRequest,
    RejectRequest,
    money,
)
from app.services import payout_admin
from app.services.notification_events import notify_payout_decided
from app.services.payout_accounts import mask_number

router = APIRouter(prefix="/admin/payout-requests", tags=["Admin Payouts"])


def _queue_item(request) -> AdminQueueItem:
    return AdminQueueItem(
        id=request.id,
        reference=request.reference,
        therapist=AdminTherapistBrief(
            id=request.therapist.id,
            name=request.therapist.user.name,
            email=request.therapist.user.email,
        ),
        amount=money(request.amount),
        status=request.status,
        accountType=request.accountType,
        accountLabel=request.accountLabel,
        maskedNumber=mask_number(request.accountType, request.accountNumber),
        requestedAt=request.requestedAt,
    )


async def _detail(db: Prisma, request) -> AdminPayoutDetail:
    return AdminPayoutDetail(**await payout_admin.admin_detail(db, request))


@router.get("", response_model=AdminQueue)
async def list_payout_requests(
    status_filter: Literal["ALL", "REQUESTED", "APPROVED", "PAID", "REJECTED"] = Query(
        "ALL", alias="status"
    ),
    search: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """The payout queue, newest first. Account numbers are masked here."""
    rows, counts, next_cursor = await payout_admin.list_queue(
        db, status_filter, search, limit, cursor
    )
    return AdminQueue(
        items=[_queue_item(r) for r in rows],
        counts=AdminQueueCounts(**counts),
        nextCursor=next_cursor,
    )


@router.get("/{request_id}", response_model=AdminPayoutDetail)
async def get_payout_request(
    request_id: str,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """One request with the full account number and the therapist's balance."""
    return await _detail(db, await payout_admin.get_request(db, request_id))


@router.post("/{request_id}/approve", response_model=AdminPayoutDetail)
async def approve_payout_request(
    request_id: str,
    background_tasks: BackgroundTasks,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    request = await payout_admin.approve(db, admin, request_id)
    background_tasks.add_task(notify_payout_decided, db, request, "APPROVED")
    return await _detail(db, request)


@router.post("/{request_id}/mark-paid", response_model=AdminPayoutDetail)
async def mark_payout_request_paid(
    request_id: str,
    background_tasks: BackgroundTasks,
    data: MarkPaidRequest | None = None,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    reference = data.paidReference if data else None
    request = await payout_admin.mark_paid(db, admin, request_id, reference)
    background_tasks.add_task(notify_payout_decided, db, request, "PAID")
    return await _detail(db, request)


@router.post("/{request_id}/reject", response_model=AdminPayoutDetail)
async def reject_payout_request(
    request_id: str,
    data: RejectRequest,
    background_tasks: BackgroundTasks,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    request = await payout_admin.reject(db, admin, request_id, data.reason)
    background_tasks.add_task(notify_payout_decided, db, request, "REJECTED")
    return await _detail(db, request)
