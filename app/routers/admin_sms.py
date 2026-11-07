"""Admin view of the SMS channel: provider health and spend, and the message log."""

import base64
import binascii
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app import get_admin_user, get_db
from app.config import settings
from app.services.phone import mask_phone
from app.services.sms.send import (
    cap_reason,
    credits_status,
    month_usage,
    otp_cost,
    sent_today,
)
from prisma import Prisma

router = APIRouter(prefix="/admin/sms", tags=["Admin SMS"])


def _encode_cursor(created_at: datetime, row_id: str) -> str:
    raw = f"{created_at.isoformat()}|{row_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        stamp, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        created_at = datetime.fromisoformat(stamp)
    except (ValueError, binascii.Error):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cursor") from None
    return (created_at if created_at.tzinfo else created_at.replace(tzinfo=UTC)), row_id


@router.get("/status")
async def sms_status(_=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    credits = await credits_status()
    usage = await month_usage(db)
    return {
        "provider": credits.provider,
        "enabled": credits.enabled,
        "creditsAvailable": credits.credits_available,
        "sentThisMonth": usage.count,
        "spendThisMonthNpr": usage.spend_npr,
        "monthlyCapNpr": settings.sms_monthly_cap_npr,
        "dailyCapCount": settings.sms_daily_cap_count,
        "sentToday": await sent_today(db),
        "capReached": await cap_reason(db, otp_cost()) is not None,
    }


@router.get("/messages")
async def sms_messages(
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = None,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    where = {}
    if cursor:
        created_at, row_id = _decode_cursor(cursor)
        where = {
            "OR": [
                {"createdAt": {"lt": created_at}},
                {"createdAt": created_at, "id": {"lt": row_id}},
            ]
        }
    rows = await db.smsmessage.find_many(
        where=where,
        order=[{"createdAt": "desc"}, {"id": "desc"}],
        take=limit + 1,
    )
    page = rows[:limit]
    return {
        "items": [
            {
                "id": row.id,
                "phoneMasked": mask_phone(row.phoneE164),
                "purpose": row.purpose,
                "status": row.status,
                "providerCode": row.providerCode,
                "segments": row.segments,
                "costNpr": row.costNpr,
                "createdAt": row.createdAt,
            }
            for row in page
        ],
        "nextCursor": _encode_cursor(page[-1].createdAt, page[-1].id) if len(rows) > limit else None,
    }
