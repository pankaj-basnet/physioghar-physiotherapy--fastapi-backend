"""Therapists turn points into earnings at admin-set levels.

A therapist's referrals pay points. Once they hold enough for a level -- say
500 points for Rs 50 -- they can redeem it: the points leave the ledger and the
rupees land in their earnings as a `TherapistBonus` (type REDEMPTION), released
at once, withdrawn with the normal payout request.

Levels rather than a rate, so a bigger level can pay a better rate; both are
admin-editable in `points_config["therapistRedemptionLevels"]`.
"""
import logging
from datetime import datetime, timezone

from prisma import Prisma

from app.services.points import get_balance, get_config, mature_pending
from app.services.referrals import role_name

logger = logging.getLogger(__name__)

#: `TherapistBonus.type` of points redeemed into earnings.
TYPE_REDEMPTION = "REDEMPTION"


def redemption_levels(config: dict) -> list[dict]:
    """The configured levels, smallest first, ignoring malformed entries."""
    levels = []
    for raw in config.get("therapistRedemptionLevels") or []:
        try:
            points = int(raw["points"])
            rupees = int(raw["rupees"])
        except (KeyError, TypeError, ValueError):
            continue
        if points > 0 and rupees > 0:
            levels.append({"points": points, "rupees": rupees})
    return sorted(levels, key=lambda level: level["points"])


async def _lock_points(tx: Prisma, user_id: str) -> None:
    """Serialise redemptions per user so two at once cannot overspend."""
    await tx.query_raw(
        "SELECT pg_advisory_xact_lock(hashtext($1))::text AS locked", "points:" + user_id
    )


async def redeem_for_earnings(db: Prisma, user, points: int, *, idempotency_key: str | None = None):
    """Redeem one level. Returns `(result, error)`; result is
    `{points, rupees, balance, bonusId}`. A repeated idempotency key returns
    the first result instead of redeeming twice.
    """
    if role_name(getattr(user, "role", None)) != "THERAPIST":
        return None, "Only physiotherapists can redeem points for earnings"

    config = await get_config(db)
    level = next((lv for lv in redemption_levels(config) if lv["points"] == points), None)
    if level is None:
        return None, "Choose one of the redemption levels"

    therapist = await db.therapist.find_unique(where={"userId": user.id})
    if therapist is None:
        return None, "Complete your physiotherapist profile first"

    key = "redeem-earnings:{}:{}".format(user.id, idempotency_key) if idempotency_key else None
    if key:
        done = await db.therapistbonus.find_unique(where={"idempotencyKey": key})
        if done is not None:
            balance = (await get_balance(db, user.id))["balance"]
            return {"points": points, "rupees": int(done.amount), "balance": balance, "bonusId": done.id}, None

    await mature_pending(db, user.id)
    now = datetime.now(timezone.utc)
    async with db.tx() as tx:
        await _lock_points(tx, user.id)
        balance = (await get_balance(tx, user.id))["balance"]
        if balance < level["points"]:
            return None, "You need {} points for this; you have {}".format(level["points"], balance)
        bonus = await tx.therapistbonus.create(
            data={
                "therapistId": therapist.id,
                "amount": level["rupees"],
                "type": TYPE_REDEMPTION,
                "status": "ACTIVE",
                "reason": "{} points redeemed".format(level["points"]),
                # Released at once: the points were already earned and held.
                "releaseAt": now,
                "idempotencyKey": key or "redeem-earnings:{}:{}".format(user.id, now.isoformat()),
            }
        )
        await tx.pointtransaction.create(
            data={
                "userId": user.id,
                "delta": -level["points"],
                "type": "REDEMPTION",
                "status": "AVAILABLE",
                "reason": "Redeemed for Rs {} in earnings".format(level["rupees"]),
                "refType": "EARNINGS",
                "refId": bonus.id,
                "idempotencyKey": "redeem-earnings:{}".format(bonus.id),
            }
        )
    return {
        "points": level["points"],
        "rupees": level["rupees"],
        "balance": balance - level["points"],
        "bonusId": bonus.id,
    }, None
