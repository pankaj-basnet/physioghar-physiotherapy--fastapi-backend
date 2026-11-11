"""The rewards patients spend points on, and the vouchers those become.

A voucher is claimed when it is attached to a booking or a package, and handed
back if that booking or package falls through, so a failed payment never costs
the patient a reward they paid points for.
"""

import json
import logging
import secrets
from datetime import datetime, timedelta, timezone

from prisma import Prisma

from app.services.points import get_balance, get_config, grant, mature_pending

logger = logging.getLogger(__name__)

CATALOG_KEY = "rewards_catalog"

ACTIVE = "ACTIVE"
USED = "USED"

SCOPE_SESSION = "SESSION"
SCOPE_PACKAGE = "PACKAGE"

AMOUNT = "AMOUNT"
PERCENT = "PERCENT"
FREE_SESSION = "FREE_SESSION"

WELCOME_REWARD_ID = "referral-welcome"
WELCOME_VALID_DAYS = 90
REVIEW_BONUS_POINTS = 50
MILESTONE_EVERY_SESSIONS = 10
MILESTONE_POINTS = 250

_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

DEFAULT_CATALOG = [
    {
        "id": "session-200",
        "title": "Rs 200 off a session",
        "subtitle": "Any home visit",
        "description": "Use on any single home visit, with any physiotherapist.",
        "category": "DISCOUNTS",
        "scope": SCOPE_SESSION,
        "kind": AMOUNT,
        "value": 200,
        "points": 300,
        "validDays": 30,
        "codePrefix": "PG200",
        "enabled": True,
    },
    {
        "id": "package-10",
        "title": "10% off any package",
        "subtitle": "Therapy packages",
        "description": "Use on any therapy package, such as Knee Replacement or Stroke & Neuro Recovery.",
        "category": "DISCOUNTS",
        "scope": SCOPE_PACKAGE,
        "kind": PERCENT,
        "value": 10,
        "points": 600,
        "validDays": 30,
        "codePrefix": "PG10",
        "enabled": True,
    },
    {
        "id": "shop-500",
        "title": "Rs 500 shop voucher",
        "subtitle": "Equipment & supplies",
        "description": "Use on equipment and supplies from the shop.",
        "category": "SHOP",
        "scope": "SHOP",
        "kind": AMOUNT,
        "value": 500,
        "points": 800,
        "validDays": 30,
        "codePrefix": "PGSHOP",
        # Shop checkout does not take payment yet, so a voucher for it could
        # never be spent. Enable it once the shop has a real checkout.
        "enabled": False,
    },
    {
        "id": "free-visit",
        "title": "1 free home visit",
        "subtitle": "Single session, any therapist",
        "description": "One home visit with any physiotherapist, fully covered.",
        "category": "SESSIONS",
        "scope": SCOPE_SESSION,
        "kind": FREE_SESSION,
        "value": 0,
        "points": 1200,
        "validDays": 30,
        "codePrefix": "PGFREE",
        "enabled": True,
    },
]


async def get_catalog(db: Prisma) -> list[dict]:
    row = await db.setting.find_unique(where={"key": CATALOG_KEY})
    if not row:
        return [dict(item) for item in DEFAULT_CATALOG]
    return json.loads(row.jsonValue)


async def save_catalog(db: Prisma, items: list[dict]) -> list[dict]:
    payload = json.dumps(items)
    await db.setting.upsert(
        where={"key": CATALOG_KEY},
        data={
            "create": {"key": CATALOG_KEY, "jsonValue": payload},
            "update": {"jsonValue": payload},
        },
    )
    return items


async def _create_voucher(db: Prisma, user_id: str, reward: dict, expires_at: datetime):
    """Create a voucher under a fresh code, retrying the rare collision."""
    last_error = None
    for _ in range(5):
        suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(5))
        try:
            return await db.rewardvoucher.create(
                data={
                    "userId": user_id,
                    "code": f"{reward.get('codePrefix', 'PG')}-{suffix}",
                    "rewardId": reward["id"],
                    "title": reward["title"],
                    "scope": reward["scope"],
                    "kind": reward["kind"],
                    "value": int(reward["value"]),
                    "pointsCost": int(reward.get("points", 0)),
                    "expiresAt": expires_at,
                }
            )
        except Exception as exc:
            if type(exc).__name__ != "UniqueViolationError":
                raise
            last_error = exc
    raise last_error


async def redeem_reward(db: Prisma, user_id: str, reward_id: str):
    """Swap points for a voucher. Returns (voucher, balance_after, error)."""
    catalog = await get_catalog(db)
    reward = next((r for r in catalog if r["id"] == reward_id and r.get("enabled", True)), None)
    if reward is None:
        return None, 0, "This reward is not available."

    await mature_pending(db, user_id)
    balance = (await get_balance(db, user_id))["balance"]
    cost = int(reward["points"])
    if balance < cost:
        return None, balance, f"You need {cost - balance:,} more points for this reward."

    expires_at = datetime.now(timezone.utc) + timedelta(days=int(reward.get("validDays", 30)))
    voucher = await _create_voucher(db, user_id, reward, expires_at)
    await grant(
        db,
        user_id,
        delta=-cost,
        type="REDEMPTION",
        status="AVAILABLE",
        reason=f"Redeemed · {reward['title']}",
        ref_type="VOUCHER",
        ref_id=voucher.id,
        idempotency_key=f"reward:{voucher.id}",
    )
    return voucher, balance - cost, None


async def list_vouchers(db: Prisma, user_id: str, scope: str | None = None) -> list:
    """The vouchers this patient can still use, soonest to expire first."""
    where: dict = {
        "userId": user_id,
        "status": ACTIVE,
        "expiresAt": {"gt": datetime.now(timezone.utc)},
    }
    if scope:
        where["scope"] = scope
    return await db.rewardvoucher.find_many(where=where, order={"expiresAt": "asc"})


async def find_usable_voucher(db: Prisma, user_id: str, code: str, scope: str):
    """This patient's unspent, unexpired voucher for this kind of purchase."""
    voucher = await db.rewardvoucher.find_unique(where={"code": code.strip().upper()})
    if voucher is None or voucher.userId != user_id:
        return None
    if voucher.status != ACTIVE or voucher.scope != scope:
        return None
    if voucher.expiresAt <= datetime.now(timezone.utc):
        return None
    return voucher


def voucher_discount(voucher, base: int | float) -> int:
    """Whole rupees off `base`. Never more than `base`."""
    if voucher.kind == FREE_SESSION:
        return int(round(base))
    if voucher.kind == PERCENT:
        return min(int(round(base * voucher.value / 100)), int(round(base)))
    return min(int(voucher.value), int(round(base)))


async def claim_voucher(db: Prisma, voucher_id: str, ref_type: str, ref_id: str) -> bool:
    """Spend a voucher. False if another request got there first."""
    changed = await db.rewardvoucher.update_many(
        where={"id": voucher_id, "status": ACTIVE},
        data={
            "status": USED,
            "usedAt": datetime.now(timezone.utc),
            "refType": ref_type,
            "refId": ref_id,
        },
    )
    return changed == 1


async def release_vouchers(db: Prisma, ref_type: str, ref_id: str) -> int:
    """Give back whatever was claimed for a booking that did not happen."""
    return await db.rewardvoucher.update_many(
        where={"status": USED, "refType": ref_type, "refId": ref_id},
        data={"status": ACTIVE, "usedAt": None, "refType": None, "refId": None},
    )


async def issue_welcome_voucher(db: Prisma, user_id: str) -> None:
    """The discount a referred patient gets on their first visit. Never raises:
    a voucher must not be able to fail a signup."""
    try:
        config = await get_config(db)
        value = int(config.get("refereeDiscountNpr", 0))
        if value <= 0:
            return
        existing = await db.rewardvoucher.find_first(
            where={"userId": user_id, "rewardId": WELCOME_REWARD_ID}
        )
        if existing:
            return
        reward = {
            "id": WELCOME_REWARD_ID,
            "title": f"Rs {value} off your first visit",
            "scope": SCOPE_SESSION,
            "kind": AMOUNT,
            "value": value,
            "points": 0,
            "codePrefix": "WELCOME",
        }
        expires_at = datetime.now(timezone.utc) + timedelta(days=WELCOME_VALID_DAYS)
        await _create_voucher(db, user_id, reward, expires_at)
    except Exception:
        logger.exception("Could not issue a welcome voucher to %s", user_id)


async def award_milestone(db: Prisma, patient_id: str) -> None:
    """Bonus points every tenth completed visit. Never raises."""
    try:
        completed = await db.session.count(
            where={"patientId": patient_id, "status": "COMPLETED"}
        )
        if completed <= 0 or completed % MILESTONE_EVERY_SESSIONS != 0:
            return
        await grant(
            db,
            patient_id,
            delta=MILESTONE_POINTS,
            type="PROMO_GRANT",
            status="AVAILABLE",
            reason=f"Milestone · {completed} sessions completed",
            ref_type="MILESTONE",
            ref_id=str(completed),
            idempotency_key=f"milestone:{patient_id}:{completed}",
        )
    except Exception:
        logger.exception("Could not award a milestone to %s", patient_id)


async def award_review_bonus(
    db: Prisma, patient_id: str, review_id: str, therapist_name: str
) -> None:
    """Points for reviewing a therapist. Never raises."""
    try:
        await grant(
            db,
            patient_id,
            delta=REVIEW_BONUS_POINTS,
            type="PROMO_GRANT",
            status="AVAILABLE",
            reason=f"Review bonus · Reviewed {therapist_name}",
            ref_type="REVIEW",
            ref_id=review_id,
            idempotency_key=f"review-bonus:{review_id}",
        )
    except Exception:
        logger.exception("Could not award a review bonus to %s", patient_id)
