import logging
from calendar import monthrange
from datetime import datetime, timezone

from prisma import Prisma

from app.clock import nepal_now
from app.services.points import get_config, grant

logger = logging.getLogger(__name__)


async def get_therapist_credit_summary(
    db: Prisma,
    therapist_user_id: str,
) -> dict:
    """Return balances and current monthly-goal progress for one therapist."""

    from app.services.points import get_balance

    therapist = await db.therapist.find_unique(
        where={"userId": therapist_user_id}
    )
    if therapist is None:
        return {
            "balance": 0,
            "pending": 0,
            "sessionCredits": 0,
            "goalCredits": 0,
            "monthlyGoal": None,
        }

    balance = await get_balance(db, therapist_user_id)

    transactions = await db.pointtransaction.find_many(
        where={
            "userId": therapist_user_id,
            "type": {"in": ["SESSION_CREDIT", "GOAL_CREDIT"]},
        }
    )

    session_credits = sum(
        row.delta
        for row in (transactions or [])
        if row.type == "SESSION_CREDIT"
        and row.status in ("PENDING", "AVAILABLE")
    )
    goal_credits = sum(
        row.delta
        for row in (transactions or [])
        if row.type == "GOAL_CREDIT"
        and row.status in ("PENDING", "AVAILABLE")
    )

    now = nepal_now()
    period_start = now.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    period_end = period_start.replace(
        day=monthrange(now.year, now.month)[1],
        hour=23,
        minute=59,
        second=59,
        microsecond=999999,
    )

    goal = await db.therapistcreditgoal.find_first(
        where={
            "therapistId": therapist.id,
            "goalType": "SESSION_COUNT",
            "periodStart": period_start,
        }
    )

    monthly_goal = None
    if goal is not None:
        monthly_goal = {
            "target": goal.target,
            "currentCount": goal.currentCount,
            "creditAmount": goal.creditAmount,
            "status": goal.status,
            "periodStart": goal.periodStart,
            "periodEnd": goal.periodEnd,
            "achievedAt": goal.achievedAt,
        }

    return {
        "balance": balance["balance"],
        "pending": balance["pending"],
        "sessionCredits": session_credits,
        "goalCredits": goal_credits,
        "monthlyGoal": monthly_goal,
    }


async def award_session_credit(db: Prisma, session) -> object | None:
    """Award credits for one completed therapist session.

    The award starts as PENDING. Existing points maturity rules will release it
    after the configured hold period.
    """

    config = await get_config(db)
    amount = int(config["therapistSessionCredit"])

    if amount <= 0:
        return None

    session_id = getattr(session, "id", None)
    therapist_id = getattr(session, "therapistId", None)

    if not session_id or not therapist_id:
        logger.error(
            "Cannot award session credit: incomplete session data "
            "session_id=%s therapist_id=%s",
            session_id,
            therapist_id,
        )
        return None

    therapist = await db.therapist.find_unique(
        where={"id": therapist_id}
    )

    if therapist is None:
        logger.error(
            "Cannot award session credit: therapist %s not found",
            therapist_id,
        )
        return None

    transaction = await grant(
        db,
        therapist.userId,
        delta=amount,
        type="SESSION_CREDIT",
        status="PENDING",
        reason="Completed therapy session",
        ref_type="SESSION",
        ref_id=session_id,
        idempotency_key=f"session-credit:{session_id}",
    )

    if transaction is not None:
        try:
            from app.services.notification_events import notify_session_credit_earned

            await notify_session_credit_earned(
                db,
                therapist.userId,
                amount,
                session_id=session_id,
            )
        except Exception:
            logger.exception(
                "Could not notify therapist of session credit for session %s",
                session_id,
            )

    return transaction

async def award_monthly_session_goal(
    db: Prisma,
    session,
) -> object | None:
    """Award the monthly session-count goal exactly once."""

    therapist_id = getattr(session, "therapistId", None)
    if not therapist_id:
        logger.error(
            "Cannot calculate monthly goal: session has no therapistId",
        )
        return None

    now = nepal_now()
    period_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = monthrange(now.year, now.month)[1]
    period_end = period_start.replace(
        day=last_day,
        hour=23,
        minute=59,
        second=59,
        microsecond=999999,
    )

    config = await get_config(db)

    target = int(config["therapistSessionGoalTarget"])
    credit_amount = int(config["therapistSessionGoalCredit"])

    if target <= 0 or credit_amount <= 0:
        return None

    completed_count = await db.session.count(
        where={
            "therapistId": therapist_id,
            "status": "COMPLETED",
            "completionDisputedAt": None,
            "date": {
                "gte": period_start,
                "lte": period_end,
            },
        }
    )

    goal = await db.therapistcreditgoal.find_first(
        where={
            "therapistId": therapist_id,
            "goalType": "SESSION_COUNT",
            "periodStart": period_start,
        }
    )

    if completed_count < target:
        if goal is None:
            await db.therapistcreditgoal.create(
                data={
                    "therapistId": therapist_id,
                    "goalType": "SESSION_COUNT",
                    "target": target,
                    "creditAmount": credit_amount,
                    "periodStart": period_start,
                    "periodEnd": period_end,
                    "currentCount": completed_count,
                    "status": "ACTIVE",
                    "achievedAt": None,
                }
            )
        else:
            await db.therapistcreditgoal.update_many(
                where={"id": goal.id},
                data={
                    "target": target,
                    "creditAmount": credit_amount,
                    "currentCount": completed_count,
                    "status": "ACTIVE",
                    "achievedAt": None,
                },
            )
        return None

    goal_was_new = goal is None
    if goal_was_new:
        goal = await db.therapistcreditgoal.create(
            data={
                "therapistId": therapist_id,
                "goalType": "SESSION_COUNT",
                "target": target,
                "creditAmount": credit_amount,
                "periodStart": period_start,
                "periodEnd": period_end,
                "currentCount": completed_count,
                "status": "ACHIEVED",
                "achievedAt": datetime.now(timezone.utc),
            }
        )
        goal_achievement_was_changed = True
    elif getattr(goal, "status", None) != "ACHIEVED":
        achieved = await db.therapistcreditgoal.update_many(
            where={
                "id": goal.id,
                "status": "ACTIVE",
            },
            data={
                "target": target,
                "creditAmount": credit_amount,
                "currentCount": completed_count,
                "status": "ACHIEVED",
                "achievedAt": datetime.now(timezone.utc),
            },
        )
        if achieved != 1:
            return None
        goal_achievement_was_changed = True
    else:
        goal_achievement_was_changed = False

    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    if therapist is None:
        logger.error(
            "Cannot award monthly goal: therapist %s not found",
            therapist_id,
        )
        return None

    transaction = await grant(
        db,
        therapist.userId,
        delta=credit_amount,
        type="GOAL_CREDIT",
        status="PENDING",
        reason=f"Completed {target} sessions in one month",
        ref_type="THERAPIST_GOAL",
        ref_id=goal.id,
        idempotency_key=f"goal-credit:{goal.id}",
    )

    if transaction is not None and goal_achievement_was_changed:
        try:
            from app.services.notification_events import notify_monthly_goal_achieved

            await notify_monthly_goal_achieved(
                db,
                therapist.userId,
                target=target,
                points=credit_amount,
                goal_id=goal.id,
            )
        except Exception:
            logger.exception(
                "Could not notify therapist of monthly goal %s",
                goal.id,
            )

    return transaction

async def reverse_session_credits(
    db: Prisma,
    session_id: str,
) -> int:
    """Reverse session credit for a cancelled, refunded, or reset session."""

    rows = await db.pointtransaction.find_many(
        where={
            "type": "SESSION_CREDIT",
            "refType": "SESSION",
            "refId": session_id,
            "status": {"in": ["PENDING", "AVAILABLE"]},
        }
    )

    reversed_count = 0

    for row in rows or []:
        changed = await db.pointtransaction.update_many(
            where={
                "id": row.id,
                "status": {"in": ["PENDING", "AVAILABLE"]},
            },
            data={"status": "REVERSED"},
        )

        if changed == 1:
            reversed_count += 1
            logger.info(
                "Reversed therapist session credit %s for session %s",
                row.id,
                session_id,
            )

    return reversed_count


async def recalculate_monthly_goal(
    db: Prisma,
    session_id: str,
) -> None:
    """Recalculate a monthly goal after a session is cancelled or reset."""

    session = await db.session.find_unique(
        where={"id": session_id}
    )

    if session is None:
        return

    therapist_id = getattr(session, "therapistId", None)
    if not therapist_id:
        return

    now = nepal_now()
    period_start = now.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    period_end = period_start.replace(
        day=monthrange(now.year, now.month)[1],
        hour=23,
        minute=59,
        second=59,
        microsecond=999999,
    )

    goal = await db.therapistcreditgoal.find_first(
        where={
            "therapistId": therapist_id,
            "goalType": "SESSION_COUNT",
            "periodStart": period_start,
        }
    )

    if goal is None:
        return

    completed_count = await db.session.count(
        where={
            "therapistId": therapist_id,
            "status": "COMPLETED",
            "completionDisputedAt": None,
            "date": {
                "gte": period_start,
                "lte": period_end,
            },
        }
    )

    if completed_count >= goal.target:
        await db.therapistcreditgoal.update_many(
            where={
                "id": goal.id,
                "status": "ACTIVE",
            },
            data={
                "currentCount": completed_count,
                "status": "ACHIEVED",
                "achievedAt": datetime.now(timezone.utc),
            },
        )
        return

    changed = await db.therapistcreditgoal.update_many(
        where={
            "id": goal.id,
            "status": "ACHIEVED",
        },
        data={
            "currentCount": completed_count,
            "status": "ACTIVE",
            "achievedAt": None,
        },
    )

    if changed != 1:
        await db.therapistcreditgoal.update_many(
            where={"id": goal.id},
            data={"currentCount": completed_count},
        )
        return

    goal_rows = await db.pointtransaction.find_many(
        where={
            "type": "GOAL_CREDIT",
            "refType": "THERAPIST_GOAL",
            "refId": goal.id,
            "status": {"in": ["PENDING", "AVAILABLE"]},
        }
    )

    for row in goal_rows or []:
        await db.pointtransaction.update_many(
            where={
                "id": row.id,
                "status": {"in": ["PENDING", "AVAILABLE"]},
            },
            data={"status": "REVERSED"},
        )


async def reverse_therapist_session_credits(
    db: Prisma,
    session_id: str,
) -> int:
    """Reverse session and monthly-goal credits for one session."""

    reversed_count = await reverse_session_credits(db, session_id)

    try:
        await recalculate_monthly_goal(db, session_id)
    except Exception:
        logger.exception(
            "Could not recalculate monthly goal after session %s",
            session_id,
        )

    return reversed_count