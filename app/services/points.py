"""Referral and loyalty points.

The ledger is append-only: every earn, spend, reversal and expiry is a row, and
the balance is a sum over them. A mutable counter would give no audit trail, no
way to answer "why is my balance this", and would race on concurrent redemption.

Money-adjacent rules that live here rather than in the router:

* Referral points land PENDING. A referred patient's booking holds them until
  one of the patient's visits is completed (cancelling takes them back), so
  book-then-cancel is not free points. A referred therapist's verification
  holds them for `holdDays`.
* Therapists redeem points into earnings at admin-set levels
  (app.services.points_cashout); patients spend them on bookings.
* Every award carries an idempotency key, so a retried request cannot credit
  twice.
"""
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from prisma import Prisma

from app.services.referrals import role_name

logger = logging.getLogger(__name__)

CONFIG_KEY = "points_config"

DEFAULT_CONFIG = {
    # Rs per point. Stored rather than hardcoded so it can change without a
    # deploy; never re-rate points already earned.
    "pointToNpr": 1.0,
    # Points per referral, by who refers whom. All points: a therapist
    # turns them into earnings at `therapistRedemptionLevels`.
    "referralAwardPatientReferrer": 250,
    "referralAwardTherapistRefersTherapist": 1000,
    "referralAwardTherapistRefersPatient": 500,
    # Rupees off the referred friend's first visit, given as a voucher at signup.
    "refereeDiscountNpr": 200,
    # Used only for a role pairing none of the above covers.
    "referralAwardPoints": 500,
    # What a therapist's points are worth: redeem exactly `points` for `rupees`
    # into earnings. Levels, not a rate, so a bigger one can pay better.
    "therapistRedemptionLevels": [
        {"points": 100, "rupees": 10},
        {"points": 500, "rupees": 50},
        {"points": 1000, "rupees": 100},
    ],
    # Days an award stays PENDING before it can be spent.
    "holdDays": 7,
    # None disables expiry. Off at launch: easy to switch on for newly earned
    # points later, ugly to explain if applied retroactively.
    "expiryDays": None,
    "maxRewardedReferralsPerMonth": 5,
    "maxRewardedReferralsLifetime": 50,
    # A discount may never zero a session, which would create refund and payout
    # edges.
    "maxRedemptionFractionOfFee": 0.5,
    # Invite text returned by GET /points/me/referrals. Placeholders: {code},
    # {link}, {refereeDiscount}.
    "referralShareMessagePatient": (
        "Get Rs {refereeDiscount} off your first physiotherapy home visit with "
        "Sahayatri Physio. Sign up with my code {code}: {link}"
    ),
    "referralShareMessageTherapist": (
        "Join me on Sahayatri Physio, for physiotherapy at home or to work as a "
        "physiotherapist. Sign up with my code {code}: {link}"
    ),
    "therapistSessionCredit": 10,
    "therapistSessionGoalTarget": 20,
    "therapistSessionGoalCredit": 500,
}


async def get_config(db: Prisma) -> dict:
    row = await db.setting.find_unique(where={"key": CONFIG_KEY})
    if not row:
        return DEFAULT_CONFIG.copy()
    return {**DEFAULT_CONFIG, **json.loads(row.jsonValue)}


#: Keys where null is a real value ("off"), not "leave unchanged".
_NULLABLE_CONFIG_KEYS = frozenset({"expiryDays"})


async def save_config(db: Prisma, data: dict) -> dict:
    current = await get_config(db)
    merged = {
        **current,
        **{
            k: v
            for k, v in data.items()
            if v is not None or k in _NULLABLE_CONFIG_KEYS
        },
    }
    await db.setting.upsert(
        where={"key": CONFIG_KEY},
        data={
            "create": {"key": CONFIG_KEY, "jsonValue": json.dumps(merged)},
            "update": {"jsonValue": json.dumps(merged)},
        },
    )
    return merged


# -- Balance ----------------------------------------------------------------


async def get_balance(db: Prisma, user_id: str) -> dict:
    """Balance plus the three totals the rewards screen shows."""
    now = datetime.now(timezone.utc)
    rows = await db.pointtransaction.find_many(where={"userId": user_id})

    available = earned = used = pending = 0
    for row in rows:
        unexpired = row.expiresAt is None or row.expiresAt > now
        if row.status == "AVAILABLE" and unexpired:
            available += row.delta
        if row.status == "PENDING":
            pending += row.delta
        # Earned and used are lifetime figures and deliberately ignore expiry:
        # "you have earned 640" should not shrink because some lapsed.
        if row.delta > 0 and row.status in ("AVAILABLE", "PENDING"):
            earned += row.delta
        if row.delta < 0 and row.status == "AVAILABLE":
            used += -row.delta

    referred = await db.user.count(where={"referredById": user_id})

    return {
        "balance": available,
        "pending": pending,
        "earned": earned,
        "used": used,
        "referred": referred,
    }


async def list_transactions(db: Prisma, user_id: str, skip=0, limit=50):
    where = {"userId": user_id}
    items = await db.pointtransaction.find_many(
        where=where, skip=skip, take=limit, order={"createdAt": "desc"}
    )
    total = await db.pointtransaction.count(where=where)
    return items, total


# -- Writing to the ledger --------------------------------------------------


async def _exists(db: Prisma, idempotency_key: str) -> bool:
    if not idempotency_key:
        return False
    found = await db.pointtransaction.find_unique(
        where={"idempotencyKey": idempotency_key}
    )
    return found is not None


async def grant(
    db: Prisma,
    user_id: str,
    *,
    delta: int,
    type: str,
    status: str = "AVAILABLE",
    reason: str | None = None,
    ref_type: str | None = None,
    ref_id: str | None = None,
    idempotency_key: str | None = None,
    expires_at: datetime | None = None,
):
    if delta == 0:
        return None
    if idempotency_key and await _exists(db, idempotency_key):
        return None  # already credited; a retry must not double up
    return await db.pointtransaction.create(
        data={
            "userId": user_id,
            "delta": delta,
            "type": type,
            "status": status,
            "reason": reason,
            "refType": ref_type,
            "refId": ref_id,
            "idempotencyKey": idempotency_key,
            "expiresAt": expires_at,
        }
    )


async def _rewarded_referral_count(db: Prisma, user_id: str, since):
    where = {
        "userId": user_id,
        "type": "REFERRAL_EARN",
        "status": {"in": ["PENDING", "AVAILABLE"]},
    }
    if since:
        where["createdAt"] = {"gte": since}
    return await db.pointtransaction.count(where=where)


async def _within_caps(db: Prisma, referrer_id: str, config: dict) -> bool:
    month_cap = int(config["maxRewardedReferralsPerMonth"])
    life_cap = int(config["maxRewardedReferralsLifetime"])

    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    if month_cap:
        used = await _rewarded_referral_count(db, referrer_id, month_start)
        if used >= month_cap:
            return False
    if life_cap:
        used = await _rewarded_referral_count(db, referrer_id, None)
        if used >= life_cap:
            return False
    return True



#: Ledger type of every referral award.
REFERRAL_EARN = "REFERRAL_EARN"

#: `refType` of an award made when a referred patient books. It stays PENDING
#: until one of their visits is completed -- not for `holdDays` -- so
#: `mature_pending` leaves it alone.
REF_BOOKING = "BOOKING"

#: `refType` of an award made when a referred therapist is verified. An
#: ordinary held award: PENDING for `holdDays`, then AVAILABLE.
REF_VERIFIED = "VERIFICATION"

#: A referee's session that still holds a slot (so a held award can move to it).
_ACTIVE_SESSION_STATUSES = ["SCHEDULED", "IN_PROGRESS", "RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]


def referral_key(referee_id: str) -> str:
    """The live award for one referred user. Reversing an award re-keys it, so
    a later qualifying event can pay again."""
    return "referral:{}:referrer".format(referee_id)


def referee_from_key(key: str | None) -> str | None:
    parts = (key or "").split(":")
    return parts[1] if len(parts) >= 3 and parts[0] == "referral" else None


def _referral_amount(config: dict, referrer, referee) -> int:
    """Points the referrer earns, by the roles of both parties.

    A missing referrer or an unrecognised pairing falls back to the flat
    `referralAwardPoints` rather than paying nothing, so a role added later
    still rewards the person who brought someone in.
    """
    referrer_role = role_name(getattr(referrer, "role", None))
    referee_role = role_name(getattr(referee, "role", None))

    if referrer_role == "THERAPIST":
        if referee_role == "THERAPIST":
            return int(config["referralAwardTherapistRefersTherapist"])
        return int(config["referralAwardTherapistRefersPatient"])
    if referrer_role == "PATIENT":
        return int(config["referralAwardPatientReferrer"])
    return int(config["referralAwardPoints"])


@dataclass(frozen=True)
class ReferralAward:
    """Points a referrer was just given, for the caller to announce."""

    user_id: str
    kind: str  # always "POINTS"; kept so callers need not change
    amount: int
    ref_id: str | None


async def _award(
    db: Prisma,
    config: dict,
    *,
    referrer,
    referee,
    status: str,
    ref_type: str,
    ref_id: str,
    reason: str,
):
    """Write one referral award, once per referee. Returns the row or None."""
    if await _exists(db, referral_key(referee.id)):
        return None
    amount = _referral_amount(config, referrer, referee)
    if amount <= 0:
        return None
    if not await _within_caps(db, referrer.id, config):
        return None
    expiry_days = config.get("expiryDays")
    expires_at = (
        datetime.now(timezone.utc) + timedelta(days=int(expiry_days)) if expiry_days else None
    )
    try:
        return await grant(
            db,
            referrer.id,
            delta=amount,
            type=REFERRAL_EARN,
            status=status,
            reason=reason,
            ref_type=ref_type,
            ref_id=ref_id,
            idempotency_key=referral_key(referee.id),
            expires_at=expires_at,
        )
    except Exception as exc:  # two requests raced on the key: one already paid
        if type(exc).__name__ == "UniqueViolationError":
            return None
        raise


async def _referred_patient_and_referrer(db: Prisma, patient_id: str | None):
    if not patient_id:
        return None, None
    patient = await db.user.find_unique(where={"id": patient_id})
    if patient is None or not patient.referredById or role_name(patient.role) != "PATIENT":
        return None, None
    referrer = await db.user.find_unique(where={"id": patient.referredById})
    return patient, referrer


async def award_referral_for_booking(db: Prisma, session) -> list[ReferralAward]:
    """A referred patient's booking is confirmed: the referrer's points land
    PENDING, tied to that booking, until one of the patient's visits is
    completed. Cancelling the booking takes them back (`reverse_booking_award`).

    Any referrer -- patient or therapist. Never raises: the booking has already
    happened and must not fail over a reward.
    """
    try:
        patient, referrer = await _referred_patient_and_referrer(db, getattr(session, "patientId", None))
        if referrer is None:
            return []
        config = await get_config(db)
        await _award(
            db,
            config,
            referrer=referrer,
            referee=patient,
            status="PENDING",
            ref_type=REF_BOOKING,
            ref_id=session.id,
            reason="Referral: {} booked a session".format(patient.name),
        )
    except Exception:
        logger.exception("Referral award on booking failed for session %s", getattr(session, "id", None))
    # Announced when the visit is done and the points become usable.
    return []


async def award_referral_for_session(db: Prisma, session) -> list[ReferralAward]:
    """A session was completed: release the referrer's points held on the
    patient's booking, now usable.

    Released on whichever of the patient's visits completes first -- they did
    have a visit. A booking made before this rule existed has no held award;
    the completed visit then pays it directly. Safe to call repeatedly.
    """
    patient_id = getattr(session, "patientId", None)
    if patient_id is None:
        full = await db.session.find_unique(where={"id": session.id})
        patient_id = getattr(full, "patientId", None)
    patient, referrer = await _referred_patient_and_referrer(db, patient_id)
    if referrer is None:
        return []

    row = await db.pointtransaction.find_unique(where={"idempotencyKey": referral_key(patient.id)})
    if row is not None:
        if row.status != "PENDING" or row.refType != REF_BOOKING:
            return []
        moved = await db.pointtransaction.update_many(
            where={"id": row.id, "status": "PENDING"},
            # Re-pointed at the visit that happened, so refunding *it* is what
            # can take the points back.
            data={"status": "AVAILABLE", "refId": session.id},
        )
        if not moved:
            return []
        return [ReferralAward(row.userId, "POINTS", row.delta, row.id)]

    config = await get_config(db)
    created = await _award(
        db,
        config,
        referrer=referrer,
        referee=patient,
        status="AVAILABLE",
        ref_type=REF_BOOKING,
        ref_id=session.id,
        reason="Referral: {} completed a session".format(patient.name),
    )
    return [ReferralAward(created.userId, "POINTS", created.delta, created.id)] if created else []


async def award_referral_for_verified_therapist(db: Prisma, user_id: str) -> list[ReferralAward]:
    """A referred therapist was verified: their referring therapist earns
    points, held for `holdDays` (reversed if the account is suspended in that
    time). Never raises.
    """
    try:
        user = await db.user.find_unique(where={"id": user_id})
        if (
            user is None
            or not user.referredById
            or role_name(user.role) != "THERAPIST"
            or role_name(getattr(user, "status", None)) != "APPROVED"
        ):
            return []
        referrer = await db.user.find_unique(where={"id": user.referredById})
        if referrer is None or role_name(referrer.role) != "THERAPIST":
            return []
        config = await get_config(db)
        row = await _award(
            db,
            config,
            referrer=referrer,
            referee=user,
            status="PENDING" if int(config["holdDays"]) > 0 else "AVAILABLE",
            ref_type=REF_VERIFIED,
            ref_id=user.id,
            reason="Referral: {} was verified as a physiotherapist".format(user.name),
        )
        return [ReferralAward(row.userId, "POINTS", row.delta, row.id)] if row else []
    except Exception:
        logger.exception("Referral award on verification failed for %s", user_id)
        return []


async def award_verified_referrals_for(db: Prisma, referrer_id: str) -> None:
    """Catch up any referred therapist who is verified but unrewarded.

    Therapists are approved from several admin screens; this runs when the
    referrer looks at their points, so a path that forgot to call
    `award_referral_for_verified_therapist` still pays. Never raises.
    """
    try:
        referred = await db.user.find_many(
            where={"referredById": referrer_id, "role": "THERAPIST", "status": "APPROVED"}
        )
        for user in referred or []:
            if not await _exists(db, referral_key(user.id)):
                await award_referral_for_verified_therapist(db, user.id)
    except Exception:
        logger.exception("Could not catch up verified referrals for %s", referrer_id)


async def announce_awards(db: Prisma, awards: list[ReferralAward]) -> None:
    """Tell each recipient what they earned. Notification helpers never raise."""
    from app.services.notification_events import notify_referral_rewarded

    for award in awards:
        await notify_referral_rewarded(db, award.user_id, award.amount, transaction_id=award.ref_id)


async def _void(db: Prisma, row) -> None:
    """Reverse one award: REVERSED drops it from the balance (only AVAILABLE
    rows count), and the new key frees the referee to qualify again."""
    await db.pointtransaction.update(
        where={"id": row.id},
        data={
            "status": "REVERSED",
            "idempotencyKey": "{}:reversed:{}".format(
                getattr(row, "idempotencyKey", None) or "award", row.id
            ),
        },
    )


async def reverse_booking_award(db: Prisma, session_id: str) -> None:
    """A booking was cancelled before its visit: take back the points held on
    it, then hold them on the patient's next booking, if there is one. Never
    raises."""
    try:
        rows = await db.pointtransaction.find_many(
            where={
                "type": REFERRAL_EARN,
                "refType": REF_BOOKING,
                "refId": session_id,
                "status": "PENDING",
            }
        )
        for row in rows or []:
            await _void(db, row)
            referee_id = referee_from_key(getattr(row, "idempotencyKey", None))
            if not referee_id:
                continue
            following = await db.session.find_first(
                where={
                    "patientId": referee_id,
                    "id": {"not": session_id},
                    "status": {"in": _ACTIVE_SESSION_STATUSES},
                },
                order={"createdAt": "asc"},
            )
            if following is not None:
                await award_referral_for_booking(db, following)
    except Exception:
        logger.exception("Could not reverse the booking award for session %s", session_id)


async def reverse_referral_for_referee(db: Prisma, referee_id: str, reason: str) -> None:
    """The referred account was suspended, rejected or removed: take back the
    referrer's award while it is still held. Once usable it stays. Never
    raises."""
    try:
        row = await db.pointtransaction.find_unique(where={"idempotencyKey": referral_key(referee_id)})
        if row is not None and row.status == "PENDING":
            await _void(db, row)
            logger.info("Reversed referral award %s: %s", row.id, reason)
    except Exception:
        logger.exception("Could not reverse the referral award for %s", referee_id)


async def mature_pending(db: Prisma, user_id: str) -> int:
    """Move held awards to AVAILABLE once the hold has elapsed.

    Done on read rather than by a scheduler: a balance is only observed when
    someone looks at it, so a cron job would buy nothing and add a moving part
    to operate.

    The rows are read before they are flipped so the user can be told how many
    points cleared. That read is on the same index as the write, and the
    notification is naturally once-only -- PENDING becomes AVAILABLE exactly
    once, so the same points can never be announced twice.
    """
    config = await get_config(db)
    hold_days = int(config["holdDays"])
    cutoff = datetime.now(timezone.utc) - timedelta(days=hold_days)
    where = {
        "userId": user_id,
        "status": "PENDING",
        "createdAt": {"lte": cutoff},
        # Held on a booking: released by the visit, not the clock.
        "OR": [{"refType": None}, {"refType": {"not": REF_BOOKING}}],
    }

    maturing = await db.pointtransaction.find_many(where=where)
    eligible = []
    
    for row in maturing or []:
        if (
            row.type == "SESSION_CREDIT"
            and row.refType == "SESSION"
            and row.refId
        ):
            session = await db.session.find_unique(where={"id": row.refId})
            if (
                session is not None
                and getattr(session, "completionDisputedAt", None) is not None
            ):
                continue
        eligible.append(row)

    if not eligible:
        return 0

    eligible_ids = [row.id for row in eligible]
    moved = await db.pointtransaction.update_many(
        where={
            "id": {"in": eligible_ids},
            "status": "PENDING",
            "createdAt": {"lte": cutoff},
        },
        data={"status": "AVAILABLE"},
    )

    cleared = sum(row.delta for row in (maturing or []) if row.delta > 0)
    if cleared > 0:
        from app.services.notification_events import notify_points_matured

        # Swallows on failure -- a balance read must never fail because of a
        # notification.
        await notify_points_matured(db, user_id, cleared)
    return moved


async def reverse_for_session(db: Prisma, session_id: str, reason: str) -> int:
    """Void referral awards tied to a session that was cancelled after
    completion, refunded, or reset by an admin.

    The row is marked REVERSED, which drops it from the balance (only
    AVAILABLE rows count) and stays legible in the ledger. It used to also add
    a negative adjustment, which took the points off twice.
    """
    rows = await db.pointtransaction.find_many(
        where={
            "refType": {"in": ["SESSION", REF_BOOKING]},
            "refId": session_id,
            "type": REFERRAL_EARN,
            "status": {"in": ["PENDING", "AVAILABLE"]},
        }
    )
    for row in rows:
        await _void(db, row)
        logger.info("Reversed referral award %s: %s", row.id, reason)
    return len(rows)


async def redeem(db: Prisma, user_id: str, points: int, *, session_id: str, fee: float):
    """Spend points against a booking. Returns (transaction, error)."""
    if points <= 0:
        return None, "Enter how many points to use"

    config = await get_config(db)
    await mature_pending(db, user_id)

    balance = (await get_balance(db, user_id))["balance"]
    if points > balance:
        return None, "You do not have that many points"

    rate = float(config["pointToNpr"])
    cap_fraction = float(config["maxRedemptionFractionOfFee"])
    max_points = int((fee * cap_fraction) / rate) if rate > 0 else 0
    if max_points <= 0:
        return None, "Points cannot be used on this booking"
    if points > max_points:
        return None, "You can use up to {} points on this booking".format(max_points)

    row = await grant(
        db,
        user_id,
        delta=-points,
        type="REDEMPTION",
        status="AVAILABLE",
        reason="Applied to a session booking",
        ref_type="SESSION",
        ref_id=session_id,
        idempotency_key="redeem:{}".format(session_id),
    )
    if row is None:
        return None, "Points have already been applied to this booking"
    return row, None
