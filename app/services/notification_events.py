"""Producers for the per-user notification feed.

`user_notification.py` is the storage layer -- create, list, mark read. This
module is the *event* layer: one function per thing that actually happens in
the product, each deciding who hears about it and in what words.

Three rules hold throughout:

* **The type registry is a contract.** ``NotificationType`` is the complete set
  of keys a client may switch on, and ``RefType`` the complete set of things a
  notification can point at. Adding a key is additive; renaming one breaks
  every installed app. Documented in ``docs/notification_types.md``.

* **A notification never breaks the request that caused it.** Every write goes
  through ``safe_notify``, which swallows and logs, mirroring
  ``app/services/email/dispatch.py``. Routers schedule these through FastAPI
  ``BackgroundTasks`` so the round-trip is off the response path as well. A
  booking must not 500 because an insert failed.

* **Decisions are announced once.** ``notify_once`` refuses to write a second
  row with the same (user, type, refId), so a retried admin approval or a
  re-saved session status cannot stack duplicates in someone's feed. Events
  that can genuinely recur for the same subject -- a session rescheduled twice
  -- deliberately use ``safe_notify`` instead.

* **Copy is data.** Producers decide *who* hears about an event and compute
  the facts; the words come from the template for that (type, audience), which
  admins can edit. See ``notification_templates.py``.

Recipients are *users*. A session carries a `therapistId` pointing at the
Therapist profile, not at a User, so every therapist-facing producer resolves
`therapist.userId` before writing.
"""

import logging
from enum import StrEnum
from types import SimpleNamespace

from prisma import Prisma

from app.services.review_rules import review_state, utc_now
from app.services.user_notification import create_notification

logger = logging.getLogger(__name__)


class NotificationType(StrEnum):
    """Every key the feed can carry. See docs/notification_types.md."""

    # -- Bookings --
    SESSION_BOOKED = "SESSION_BOOKED"
    SESSION_NEW_BOOKING = "SESSION_NEW_BOOKING"
    SESSION_RESCHEDULED = "SESSION_RESCHEDULED"
    SESSION_RESCHEDULE_REQUESTED = "SESSION_RESCHEDULE_REQUESTED"
    SESSION_RESCHEDULE_APPROVED = "SESSION_RESCHEDULE_APPROVED"
    SESSION_RESCHEDULE_DECLINED = "SESSION_RESCHEDULE_DECLINED"
    SESSION_DECLINE_REQUESTED = "SESSION_DECLINE_REQUESTED"
    SESSION_DECLINE_APPROVED = "SESSION_DECLINE_APPROVED"
    SESSION_DECLINE_DECLINED = "SESSION_DECLINE_DECLINED"
    SESSION_CANCELLED = "SESSION_CANCELLED"
    SESSION_STARTED = "SESSION_STARTED"
    SESSION_COMPLETED = "SESSION_COMPLETED"
    SESSION_RATE_REQUEST = "SESSION_RATE_REQUEST"
    SESSION_CONFIRM_REQUEST = "SESSION_CONFIRM_REQUEST"
    SESSION_CONFIRMED = "SESSION_CONFIRMED"
    PACKAGE_EXPIRED = "PACKAGE_EXPIRED"

    # -- Money --
    PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
    REFUND_REQUESTED = "REFUND_REQUESTED"
    REFUND_APPROVED = "REFUND_APPROVED"
    REFUND_DENIED = "REFUND_DENIED"
    PAYOUT_APPROVED = "PAYOUT_APPROVED"
    PAYOUT_PAID = "PAYOUT_PAID"
    PAYOUT_REJECTED = "PAYOUT_REJECTED"
    REFUND_DETAILS_NEEDED = "REFUND_DETAILS_NEEDED"
    REFUND_COMPLETED = "REFUND_COMPLETED"
    REFUND_DELAYED = "REFUND_DELAYED"

    # -- Therapist lifecycle --
    APPLICATION_APPROVED = "APPLICATION_APPROVED"
    APPLICATION_REJECTED = "APPLICATION_REJECTED"
    RATE_CHANGE_APPROVED = "RATE_CHANGE_APPROVED"
    RATE_CHANGE_REJECTED = "RATE_CHANGE_REJECTED"
    LEAVE_APPROVED = "LEAVE_APPROVED"
    LEAVE_REJECTED = "LEAVE_REJECTED"
    DOCUMENT_VERIFIED = "DOCUMENT_VERIFIED"
    DOCUMENT_REJECTED = "DOCUMENT_REJECTED"

    # -- Care record --
    REPORT_UPLOADED = "REPORT_UPLOADED"

    # -- Rewards --
    REFERRAL_JOINED = "REFERRAL_JOINED"
    REFERRAL_REWARDED = "REFERRAL_REWARDED"
    POINTS_MATURED = "POINTS_MATURED"
    SESSION_CREDIT_EARNED = "SESSION_CREDIT_EARNED"
    MONTHLY_GOAL_ACHIEVED = "MONTHLY_GOAL_ACHIEVED"

    # -- Reminders --
    SESSION_REMINDER_24H = "SESSION_REMINDER_24H"
    SESSION_REMINDER_1H = "SESSION_REMINDER_1H"
    SESSION_COMPLETE_REMINDER = "SESSION_COMPLETE_REMINDER"


class RefType(StrEnum):
    """What `refId` names, so a client knows which screen to deep-link to."""

    SESSION = "SESSION"
    PAYMENT = "PAYMENT"
    REFUND = "REFUND"
    REPORT = "REPORT"
    THERAPIST = "THERAPIST"
    RATE_CHANGE = "RATE_CHANGE"
    LEAVE = "LEAVE"
    REFERRAL = "REFERRAL"
    POINTS = "POINTS"
    PAYOUT = "PAYOUT"
    PACKAGE = "PACKAGE"


class NotificationCategory(StrEnum):
    """What a push is about. It picks the Android channel and the
    per-user switch. BOOKINGS, PAYMENTS and ACCOUNT are locked on."""

    BOOKINGS = "BOOKINGS"
    PAYMENTS = "PAYMENTS"
    ACCOUNT = "ACCOUNT"
    REWARDS = "REWARDS"
    REMINDERS = "REMINDERS"


class Audience(StrEnum):
    """The recipient's role. Notification copy is written per audience; admins
    never receive notifications."""

    PATIENT = "PATIENT"
    THERAPIST = "THERAPIST"


_BOOKINGS = (
    NotificationType.SESSION_BOOKED,
    NotificationType.SESSION_NEW_BOOKING,
    NotificationType.SESSION_RESCHEDULED,
    NotificationType.SESSION_RESCHEDULE_REQUESTED,
    NotificationType.SESSION_RESCHEDULE_APPROVED,
    NotificationType.SESSION_RESCHEDULE_DECLINED,
    NotificationType.SESSION_DECLINE_REQUESTED,
    NotificationType.SESSION_DECLINE_APPROVED,
    NotificationType.SESSION_DECLINE_DECLINED,
    NotificationType.SESSION_CANCELLED,
    NotificationType.SESSION_STARTED,
    NotificationType.SESSION_COMPLETED,
    NotificationType.SESSION_RATE_REQUEST,
    NotificationType.SESSION_CONFIRM_REQUEST,
    NotificationType.SESSION_CONFIRMED,
    NotificationType.PACKAGE_EXPIRED,
)
_PAYMENTS = (
    NotificationType.PAYMENT_RECEIVED,
    NotificationType.REFUND_REQUESTED,
    NotificationType.REFUND_APPROVED,
    NotificationType.REFUND_DENIED,
    NotificationType.PAYOUT_APPROVED,
    NotificationType.PAYOUT_PAID,
    NotificationType.PAYOUT_REJECTED,
    NotificationType.REFUND_DETAILS_NEEDED,
    NotificationType.REFUND_COMPLETED,
    NotificationType.REFUND_DELAYED,
)
_ACCOUNT = (
    NotificationType.APPLICATION_APPROVED,
    NotificationType.APPLICATION_REJECTED,
    NotificationType.RATE_CHANGE_APPROVED,
    NotificationType.RATE_CHANGE_REJECTED,
    NotificationType.LEAVE_APPROVED,
    NotificationType.LEAVE_REJECTED,
    NotificationType.DOCUMENT_VERIFIED,
    NotificationType.DOCUMENT_REJECTED,
    NotificationType.REPORT_UPLOADED,
)
_REWARDS = (
    NotificationType.REFERRAL_JOINED,
    NotificationType.REFERRAL_REWARDED,
    NotificationType.POINTS_MATURED,
    NotificationType.SESSION_CREDIT_EARNED,
    NotificationType.MONTHLY_GOAL_ACHIEVED,
)
_REMINDERS = (
    NotificationType.SESSION_REMINDER_24H,
    NotificationType.SESSION_REMINDER_1H,
    NotificationType.SESSION_COMPLETE_REMINDER,
)

# Every NotificationType has exactly one category; a test enforces it, so a new
# type cannot ship without deciding which channel its push uses.
CATEGORY_BY_TYPE: dict[NotificationType, NotificationCategory] = {
    **dict.fromkeys(_BOOKINGS, NotificationCategory.BOOKINGS),
    **dict.fromkeys(_PAYMENTS, NotificationCategory.PAYMENTS),
    **dict.fromkeys(_ACCOUNT, NotificationCategory.ACCOUNT),
    **dict.fromkeys(_REWARDS, NotificationCategory.REWARDS),
    **dict.fromkeys(_REMINDERS, NotificationCategory.REMINDERS),
}


# ── Writing ────────────────────────────────────────────────────────────────


async def safe_notify(
    db: Prisma,
    user_id: str | None,
    *,
    type: NotificationType | str,
    title: str,
    body: str,
    ref_type: RefType | str | None = None,
    ref_id: str | None = None,
    push: bool = True,
) -> None:
    """Write one notification, swallowing every failure.

    The feed is secondary to whatever the user was actually doing. A missing
    recipient (an unresolved therapist profile, say) is a no-op rather than an
    error, for the same reason. `push=False` writes the feed row only.
    """
    if not user_id:
        return
    try:
        notification = await create_notification(
            db,
            user_id,
            type=str(type),
            title=title,
            body=body,
            ref_type=str(ref_type) if ref_type else None,
            ref_id=ref_id,
        )
    except Exception:
        logger.exception(
            "Notification write failed",
            extra={"userId": user_id, "type": str(type), "refId": ref_id},
        )
        return
    if not push:
        return
    # Imported here because the push package reads CATEGORY_BY_TYPE from this
    # module. Scheduling is fire-and-forget: the feed row is already written.
    try:
        from app.services.push.dispatch import schedule_push

        schedule_push(db, notification)
    except Exception:
        logger.exception(
            "Push scheduling failed",
            extra={"userId": user_id, "type": str(type), "refId": ref_id},
        )


async def notify_once(
    db: Prisma,
    user_id: str | None,
    *,
    type: NotificationType | str,
    title: str,
    body: str,
    ref_type: RefType | str | None = None,
    ref_id: str | None = None,
    push: bool = True,
) -> None:
    """`safe_notify`, but skip if this exact event was already announced.

    The guard is (userId, type, refId): a retried approval, a re-saved session
    status, or a second call from a client that did not get the first response
    all resolve to the same triple. Without `ref_id` there is no key to dedupe
    on, so it degrades to `safe_notify`.
    """
    if not user_id:
        return
    if ref_id:
        try:
            existing = await db.notification.find_first(
                where={"userId": user_id, "type": str(type), "refId": ref_id}
            )
            if existing:
                return
        except Exception:
            # A failed dedupe check must not cost the user the notification.
            logger.exception(
                "Notification dedupe check failed; writing anyway",
                extra={"userId": user_id, "type": str(type), "refId": ref_id},
            )
    await safe_notify(
        db,
        user_id,
        type=type,
        title=title,
        body=body,
        ref_type=ref_type,
        ref_id=ref_id,
        push=push,
    )


async def _audience_of(db: Prisma, user_id: str) -> Audience:
    """The recipient's role, for events either side of the app can receive."""
    try:
        user = await db.user.find_unique(where={"id": user_id})
    except Exception:
        logger.exception("Recipient lookup for notification failed")
        return Audience.PATIENT
    if getattr(user, "role", None) == "THERAPIST":
        return Audience.THERAPIST
    return Audience.PATIENT


async def _announce(
    db: Prisma,
    user_id: str | None,
    *,
    type: NotificationType,
    values: dict[str, str],
    ref_type: RefType,
    ref_id: str | None = None,
    audience: Audience | None = None,
    once: bool = True,
) -> None:
    """Render this event's template for the recipient and write it.

    `values` are the facts and any branch-dependent wording the template may
    use; the words around them come from the template (see
    `notification_templates.py`). `audience=None` looks the role up. With
    `once` the write goes through `notify_once`, else `safe_notify`.
    """
    if not user_id:
        return
    # Imported here because the template module reads CATEGORY_BY_TYPE from
    # this one.
    from app.services.notification_template_store import render_notification

    try:
        rendered = await render_notification(
            db,
            type,
            audience or await _audience_of(db, user_id),
            values,
            user_id,
        )
    except Exception:
        logger.exception(
            "Notification render failed",
            extra={"userId": user_id, "type": str(type), "refId": ref_id},
        )
        return
    write = notify_once if once else safe_notify
    await write(
        db,
        user_id,
        type=type,
        title=rendered.title,
        body=rendered.body,
        ref_type=ref_type,
        ref_id=ref_id,
        push=rendered.push_enabled,
    )


# ── Copy helpers ───────────────────────────────────────────────────────────


def _first_name(name: str | None) -> str:
    return (name or "").split()[0] if name else ""


def _npr(amount) -> str:
    """`Rs 1,500` -- matching how money is written everywhere else."""
    try:
        return "Rs {:,.0f}".format(float(amount))
    except (TypeError, ValueError):
        return "Rs 0"


def _when(date_value, time_value) -> str:
    """`Sat, 14 Jun at 10:00` -- the two facts a patient needs to plan around."""
    parts = []
    try:
        parts.append(
            "{}, {} {}".format(
                date_value.strftime("%a"), date_value.day, date_value.strftime("%b")
            )
        )
    except AttributeError:
        if date_value:
            parts.append(str(date_value)[:10])
    if time_value:
        parts.append("at {}".format(time_value))
    return " ".join(parts) if parts else "the scheduled time"


def _reason_note(reason: str | None) -> str:
    """`Reason: ...` when someone gave one, else nothing for the template to show."""
    text = (reason or "").strip()
    return "Reason: {}".format(text) if text else ""


_REBOOK_HINT = "You can book another time from the app."


def _visit_verb(session_type: str | None) -> str:
    """Home visits come to you; everything else you go to."""
    return "will visit you" if (session_type or "") == "HOME_VISIT" else "will see you"


async def _session_context(db: Prisma, session_id: str):
    """Both parties, both names and the human time, from one read.

    Producers resolve their own copy from the database rather than trusting
    whatever the caller happened to have in hand: the router's session dict is
    shaped differently on every path, and a notification that names the wrong
    person is worse than none.
    """
    try:
        session = await db.session.find_unique(
            where={"id": session_id},
            include={"therapist": True, "patient": True},
        )
    except Exception:
        logger.exception("Session lookup for notification failed")
        return None
    if not session:
        return None

    therapist = getattr(session, "therapist", None)
    patient = getattr(session, "patient", None)
    patient_name = getattr(patient, "name", None) or "Your patient"
    therapist_name = getattr(therapist, "name", None) or "Your therapist"
    when = _when(getattr(session, "date", None), getattr(session, "time", None))
    verb = _visit_verb(getattr(session, "type", None))
    return SimpleNamespace(
        patient_user_id=getattr(session, "patientId", None),
        therapist_user_id=getattr(therapist, "userId", None),
        ended_at=getattr(session, "endedAt", None),
        date=getattr(session, "date", None),
        patient_name=patient_name,
        therapist_name=therapist_name,
        when=when,
        verb=verb,
        # The placeholder values every session template draws from.
        values={
            "therapist_name": therapist_name,
            "patient_name": patient_name,
            "when": when,
            "verb": verb,
            "fee": _npr(getattr(session, "fee", 0)),
        },
    )


async def _therapist_user_id(db: Prisma, therapist_id: str | None) -> str | None:
    if not therapist_id:
        return None
    try:
        therapist = await db.therapist.find_unique(where={"id": therapist_id})
    except Exception:
        logger.exception("Therapist lookup for notification failed")
        return None
    return getattr(therapist, "userId", None) if therapist else None


# ── Bookings ───────────────────────────────────────────────────────────────


async def notify_session_booked(db: Prisma, session_id: str) -> None:
    """A slot was booked. Both sides hear it, each in their own words."""
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.patient_user_id,
        type=NotificationType.SESSION_BOOKED,
        audience=Audience.PATIENT,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )
    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_NEW_BOOKING,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )


async def notify_session_rescheduled(db: Prisma, session_id: str) -> None:
    """The patient moved the slot themselves; the therapist's day changed.

    Deliberately not `notify_once`: a session can legitimately be moved more
    than once, and each move is news.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.patient_user_id,
        type=NotificationType.SESSION_RESCHEDULED,
        audience=Audience.PATIENT,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )
    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_RESCHEDULED,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )


async def notify_reschedule_requested(
    db: Prisma, session_id: str, *, actor_user_id: str | None = None
) -> None:
    """One side asked to move the slot. The other side has to answer."""
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    if actor_user_id and actor_user_id == ctx.therapist_user_id:
        await _announce(
            db,
            ctx.patient_user_id,
            type=NotificationType.SESSION_RESCHEDULE_REQUESTED,
            audience=Audience.PATIENT,
            values=ctx.values,
            ref_type=RefType.SESSION,
            ref_id=session_id,
            once=False,
        )
        return

    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_RESCHEDULE_REQUESTED,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )


async def notify_decline_requested(db: Prisma, session_id: str) -> None:
    """The therapist asked to hand a session back.

    Only the therapist is told, and only that the request is in. The patient
    hears nothing until the decision actually lands as a cancellation --
    telling them their visit *might* fall through helps no one.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_DECLINE_REQUESTED,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )


async def notify_request_resolved(
    db: Prisma,
    session_id: str,
    *,
    request_type: str,
    approved: bool,
    note: str | None = None,
) -> None:
    """A therapist's reschedule/decline request was decided by admin.

    Every row is written with ``once=False``: a visit can be moved or kept by
    admin more than once (the therapist asks again later), and each decision
    must reach both people. A double click cannot duplicate them, because the
    second resolve finds no pending request and never gets here.

    ``note`` is the admin's reason for a refusal. Only the therapist (who
    asked) sees it.

    The body reads the *current* row, so `ctx.when` already reflects the
    decision: a moved slot for an approved reschedule, the original one
    otherwise.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    therapist_values = {
        **ctx.values,
        "reason_note": "" if approved else _reason_note(note),
    }

    if request_type == "RESCHEDULE_REQUESTED":
        type_ = (
            NotificationType.SESSION_RESCHEDULE_APPROVED
            if approved
            else NotificationType.SESSION_RESCHEDULE_DECLINED
        )
        await _announce(
            db,
            ctx.patient_user_id,
            type=type_,
            audience=Audience.PATIENT,
            values=ctx.values,
            ref_type=RefType.SESSION,
            ref_id=session_id,
            once=False,
        )
        await _announce(
            db,
            ctx.therapist_user_id,
            type=type_,
            audience=Audience.THERAPIST,
            values=therapist_values,
            ref_type=RefType.SESSION,
            ref_id=session_id,
            once=False,
        )
        return

    # DECLINE_REQUESTED: the patient never heard the request was in, so they
    # are only told once it actually becomes a cancellation.
    if approved:
        await _announce(
            db,
            ctx.patient_user_id,
            type=NotificationType.SESSION_DECLINE_APPROVED,
            audience=Audience.PATIENT,
            values=ctx.values,
            ref_type=RefType.SESSION,
            ref_id=session_id,
            once=False,
        )
    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_DECLINE_APPROVED
        if approved
        else NotificationType.SESSION_DECLINE_DECLINED,
        audience=Audience.THERAPIST,
        values=therapist_values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )


async def notify_session_cancelled(
    db: Prisma,
    session_id: str,
    *,
    actor_user_id: str | None = None,
    reason: str | None = None,
) -> None:
    """A session is off. Both sides hear it, and who did it is in the words."""
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    if reason == "therapist_leave":
        patient_cancellation = (
            "Your {} session with {} was cancelled because your therapist "
            "is on approved time off."
        ).format(ctx.when, ctx.therapist_name)
        therapist_cancellation = (
            "The {} session with {} was cancelled because your time off was approved."
        ).format(ctx.when, ctx.patient_name)
        rebook_hint = _REBOOK_HINT
    elif actor_user_id and actor_user_id == ctx.patient_user_id:
        patient_cancellation = "You cancelled your {} session with {}.".format(
            ctx.when, ctx.therapist_name
        )
        therapist_cancellation = "{} cancelled the {} session.".format(
            ctx.patient_name, ctx.when
        )
        rebook_hint = ""
    elif actor_user_id and actor_user_id == ctx.therapist_user_id:
        patient_cancellation = "{} cancelled your {} session.".format(
            ctx.therapist_name, ctx.when
        )
        therapist_cancellation = "You cancelled the {} session with {}.".format(
            ctx.when, ctx.patient_name
        )
        rebook_hint = _REBOOK_HINT
    else:
        patient_cancellation = "Your {} session with {} was cancelled by our team.".format(
            ctx.when, ctx.therapist_name
        )
        therapist_cancellation = "The {} session with {} was cancelled by our team.".format(
            ctx.when, ctx.patient_name
        )
        rebook_hint = _REBOOK_HINT

    await _announce(
        db,
        ctx.patient_user_id,
        type=NotificationType.SESSION_CANCELLED,
        audience=Audience.PATIENT,
        values={
            **ctx.values,
            "cancellation": patient_cancellation,
            "rebook_hint": rebook_hint,
        },
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )
    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_CANCELLED,
        audience=Audience.THERAPIST,
        values={**ctx.values, "cancellation": therapist_cancellation},
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )


async def _session_is_ratable(db: Prisma, ctx, session_id: str) -> bool:
    """A rating prompt is only honest while the rating screen would accept it.

    That is the per-session rule of `review_rules`: this session has no review
    yet and its rating window is open. Called as the visit completes, so the
    session is taken as completed whatever the row it was read from says.
    """
    if not ctx.patient_user_id:
        return False
    try:
        review = await db.review.find_first(where={"sessionId": session_id})
    except Exception:
        logger.exception("Review lookup for notification failed")
        return False
    visit = SimpleNamespace(status="COMPLETED", endedAt=ctx.ended_at, date=ctx.date)
    return review_state(visit, review, utc_now()) == "RATABLE"


async def notify_session_started(db: Prisma, session_id: str) -> None:
    """The therapist has arrived and the clock is running.

    Only the patient hears it. The therapist is the one who tapped Start, and
    an admin who force-starts a visit does not need to be told about their own
    action. `notify_once` keys on the session, so a retried start (or the
    status-change fan-out firing alongside the route) announces it once.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.patient_user_id,
        type=NotificationType.SESSION_STARTED,
        audience=Audience.PATIENT,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )


async def notify_session_completed(db: Prisma, session_id: str) -> None:
    """A visit is done.

    The therapist gets a completion record. The patient gets the rating prompt
    the design asks for -- but only while this session can still be rated; once
    it has been rated, or its window has closed, they get the plain completion
    instead.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_COMPLETED,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )

    if await _session_is_ratable(db, ctx, session_id):
        patient_type = NotificationType.SESSION_RATE_REQUEST
    else:
        patient_type = NotificationType.SESSION_COMPLETED
    await _announce(
        db,
        ctx.patient_user_id,
        type=patient_type,
        audience=Audience.PATIENT,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )

    # The patient is also asked whether the visit really happened; their
    # answer is what releases the therapist's payment early (SCRUM-130). A
    # separate row with its own tap target, written last so it sits on top of
    # the feed.
    await _announce(
        db,
        ctx.patient_user_id,
        type=NotificationType.SESSION_CONFIRM_REQUEST,
        audience=Audience.PATIENT,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )


async def notify_session_confirmed(db: Prisma, session_id: str) -> None:
    """The patient confirmed the visit; only the therapist hears it.

    `notify_once` keys on the session, so a second tap (the endpoint is
    idempotent) cannot announce it twice.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_CONFIRMED,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
    )


async def notify_session_status_change(
    db: Prisma,
    session_id: str,
    *,
    new_status: str,
    previous_status: str | None = None,
    actor_user_id: str | None = None,
) -> None:
    """Fan a session status write out to whichever producer it belongs to.

    Nothing fires unless the status actually moved: `PUT /sessions/{id}` is
    used for note and time edits too, and a client that re-saves the same
    status must not re-announce it.
    """
    if not new_status or new_status == previous_status:
        return

    if new_status == "CANCELLED":
        await notify_session_cancelled(db, session_id, actor_user_id=actor_user_id)
    elif new_status == "IN_PROGRESS":
        # Start has its own route, but an admin may still move a visit through
        # the generic PUT; the patient should hear about it either way.
        await notify_session_started(db, session_id)
    elif new_status == "COMPLETED":
        await notify_session_completed(db, session_id)
    elif new_status == "RESCHEDULE_REQUESTED":
        await notify_reschedule_requested(
            db, session_id, actor_user_id=actor_user_id
        )
    elif new_status == "DECLINE_REQUESTED":
        await notify_decline_requested(db, session_id)
    # SCHEDULED is deliberately silent: it is the state a booking is already
    # announced in. IN_PROGRESS is handled above -- the patient's visit has
    # begun, which is worth a line in their feed.


# ── Reminders ──────────────────────────────────────────────────────────────


async def notify_session_reminder(
    db: Prisma, session_id: str, type: NotificationType
) -> None:
    """Remind both sides of a visit that it is coming up.

    Not `notify_once`: the caller (`reminders.py`) has already claimed this
    reminder for this slot, and a rescheduled visit is reminded again.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    for user_id, audience in (
        (ctx.patient_user_id, Audience.PATIENT),
        (ctx.therapist_user_id, Audience.THERAPIST),
    ):
        await _announce(
            db,
            user_id,
            type=type,
            audience=audience,
            values=ctx.values,
            ref_type=RefType.SESSION,
            ref_id=session_id,
            once=False,
        )


async def notify_complete_reminder(db: Prisma, session_id: str) -> None:
    """Nudge the therapist about a visit that was never marked done.

    Therapist only. Not `notify_once`: the caller (`reminders.py`) has already
    claimed this reminder for the session, which is the once-only guard.
    """
    ctx = await _session_context(db, session_id)
    if not ctx:
        return

    await _announce(
        db,
        ctx.therapist_user_id,
        type=NotificationType.SESSION_COMPLETE_REMINDER,
        audience=Audience.THERAPIST,
        values=ctx.values,
        ref_type=RefType.SESSION,
        ref_id=session_id,
        once=False,
    )


# ── Money ──────────────────────────────────────────────────────────────────


def _method_label(method: str | None) -> str:
    """`KHALTI` -> `Khalti`, `BANK_TRANSFER` -> `Bank transfer`."""
    raw = (method or "").replace("_", " ").strip()
    return raw.capitalize() if raw else "Your"


async def notify_payment_received(db: Prisma, payment_id: str) -> None:
    """A payment settled. Only the payer hears it."""
    try:
        payment = await db.payment.find_unique(where={"id": payment_id})
    except Exception:
        logger.exception("Payment lookup for notification failed")
        return
    if not payment:
        return
    # Belt and braces: whatever the caller, "payment received" is only ever
    # said about money that has actually been received.
    if str(getattr(payment, "status", "")) != "COMPLETED":
        return

    visit_details = ""
    session_id = getattr(payment, "sessionId", None)
    if session_id:
        ctx = await _session_context(db, session_id)
        if ctx:
            visit_details = "{} {} on {}.".format(
                ctx.therapist_name, ctx.verb, ctx.when
            )

    await _announce(
        db,
        getattr(payment, "userId", None),
        type=NotificationType.PAYMENT_RECEIVED,
        audience=Audience.PATIENT,
        values={
            "method": _method_label(getattr(payment, "method", None)),
            "amount": _npr(getattr(payment, "amount", 0)),
            "visit_details": visit_details,
        },
        ref_type=RefType.PAYMENT,
        ref_id=payment_id,
    )


async def notify_refund_opened(
    db: Prisma, refund_id: str, *, patient_user_id: str, amount, booking_id: str = ""
) -> None:
    """A refund case was opened on the patient's booking."""
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REFUND_REQUESTED,
        audience=Audience.PATIENT,
        values={
            "amount": _npr(amount),
            "booking_suffix": " for booking {}".format(booking_id)
            if booking_id
            else "",
        },
        ref_type=RefType.REFUND,
        ref_id=refund_id,
    )


async def notify_refund_decided(
    db: Prisma,
    refund_id: str,
    *,
    patient_user_id: str,
    decision: str,
    amount,
    deny_reason: str | None = None,
) -> None:
    """A refund was approved or denied. Denials carry the reason."""
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REFUND_APPROVED
        if decision == "APPROVED"
        else NotificationType.REFUND_DENIED,
        audience=Audience.PATIENT,
        values={"amount": _npr(amount), "reason_note": _reason_note(deny_reason)},
        ref_type=RefType.REFUND,
        ref_id=refund_id,
    )


# ── Payouts ────────────────────────────────────────────────────────────────

_PAYOUT_TYPES = {
    "APPROVED": NotificationType.PAYOUT_APPROVED,
    "PAID": NotificationType.PAYOUT_PAID,
    "REJECTED": NotificationType.PAYOUT_REJECTED,
}


async def notify_payout_decided(db: Prisma, request, decision: str) -> None:
    """The payout team approved, paid or rejected a request: tell the therapist.

    `request` is the payout row with its `therapist` loaded. The account is named
    by its label and masked number, never the full number. These are feed
    entries; push is off by default (see `TemplateDef.push_default`).
    """
    from app.services.payout_accounts import mask_number
    from app.services.payouts import rupees

    await _announce(
        db,
        getattr(request.therapist, "userId", None),
        type=_PAYOUT_TYPES[decision],
        audience=Audience.THERAPIST,
        values={
            "reference": request.reference,
            "amount": rupees(request.amount),
            "account": (
                f"{request.accountLabel} "
                f"({mask_number(request.accountType, request.accountNumber)})"
            ),
            "reason": (request.rejectReason or "").strip().rstrip("."),
        },
        ref_type=RefType.PAYOUT,
        ref_id=request.id,
    )


async def notify_refund_details_needed(
    db: Prisma, refund_id: str, *, patient_user_id: str, amount
) -> None:
    """We need the patient's wallet. Sent again each time it is needed: the
    first details may have turned out to be wrong."""
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REFUND_DETAILS_NEEDED,
        audience=Audience.PATIENT,
        values={"amount": _npr(amount)},
        ref_type=RefType.REFUND,
        ref_id=refund_id,
        once=False,
    )


_PAYOUT_LABELS = {
    "ESEWA": "eSewa",
    "KHALTI": "Khalti",
    "FONEPAY": "Fonepay",
    "CASH": "cash",
    "BANK": "bank transfer",
}


async def notify_refund_completed(
    db: Prisma,
    refund_id: str,
    *,
    patient_user_id: str,
    amount,
    paid_via: str | None = None,
    reference: str | None = None,
) -> None:
    """The money has been sent, with the reference to trace it by."""
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REFUND_COMPLETED,
        audience=Audience.PATIENT,
        values={
            "amount": _npr(amount),
            "method": _PAYOUT_LABELS.get(paid_via or "", paid_via or "your wallet"),
            "reference_note": f"Reference: {reference}." if reference else "",
        },
        ref_type=RefType.REFUND,
        ref_id=refund_id,
    )


async def notify_refund_delayed(
    db: Prisma, refund_id: str, *, patient_user_id: str, amount
) -> None:
    """A payout could not be sent. Can happen more than once on a case."""
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REFUND_DELAYED,
        audience=Audience.PATIENT,
        values={"amount": _npr(amount)},
        ref_type=RefType.REFUND,
        ref_id=refund_id,
        once=False,
    )


# ── Therapist lifecycle ────────────────────────────────────────────────────


async def notify_application_decided(
    db: Prisma,
    *,
    user_id: str,
    user_name: str = "",
    therapist_id: str | None = None,
    approved: bool,
    note: str | None = None,
) -> None:
    """The in-app twin of the approval/rejection emails.

    A rejected therapist cannot sign in, so in practice only the approval is
    ever read in the app. The rejection row is still written: it is the record
    that shows up if the account is later approved, and the email carries the
    message in the meantime.
    """
    name = _first_name(user_name)
    await _announce(
        db,
        user_id,
        type=NotificationType.APPLICATION_APPROVED
        if approved
        else NotificationType.APPLICATION_REJECTED,
        audience=Audience.THERAPIST,
        values={
            "your": "{}, your".format(name) if name else "Your",
            "reason_note": _reason_note(note),
        },
        ref_type=RefType.THERAPIST,
        ref_id=therapist_id,
    )


async def notify_document_decided(
    db: Prisma,
    *,
    user_id: str,
    therapist_id: str | None = None,
    document: str | None = None,
    approved: bool,
    note: str | None = None,
) -> None:
    """An admin verified or rejected a document of an already approved therapist
    (a replacement). The account is not touched; this is the only news they get.
    """
    await _announce(
        db,
        user_id,
        type=NotificationType.DOCUMENT_VERIFIED
        if approved
        else NotificationType.DOCUMENT_REJECTED,
        audience=Audience.THERAPIST,
        values={
            "document": (document or "").strip() or "document",
            "reason_note": _reason_note(note),
        },
        ref_type=RefType.THERAPIST,
        ref_id=therapist_id,
        # A new upload of the same kind is a new decision, so every verdict
        # is announced.
        once=False,
    )


async def notify_rate_change_decided(
    db: Prisma,
    request_id: str,
    *,
    therapist_id: str,
    approved: bool,
    new_rate=None,
    admin_notes: str | None = None,
) -> None:
    """A session-rate change request was decided."""
    user_id = await _therapist_user_id(db, therapist_id)
    if not user_id:
        return

    await _announce(
        db,
        user_id,
        type=NotificationType.RATE_CHANGE_APPROVED
        if approved
        else NotificationType.RATE_CHANGE_REJECTED,
        audience=Audience.THERAPIST,
        values={"new_rate": _npr(new_rate), "reason_note": _reason_note(admin_notes)},
        ref_type=RefType.RATE_CHANGE,
        ref_id=request_id,
    )


async def notify_block_request_decided(
    db: Prisma,
    request_id: str,
    *,
    therapist_id: str,
    approved: bool,
    date_from: str = "",
    date_to: str = "",
    admin_notes: str | None = None,
) -> None:
    """A time-off request was approved or rejected."""
    user_id = await _therapist_user_id(db, therapist_id)
    if not user_id:
        return

    if date_from and date_to and date_from != date_to:
        span = "{} to {}".format(date_from, date_to)
    else:
        span = date_from or "the requested dates"

    await _announce(
        db,
        user_id,
        type=NotificationType.LEAVE_APPROVED
        if approved
        else NotificationType.LEAVE_REJECTED,
        audience=Audience.THERAPIST,
        values={"dates": span, "reason_note": _reason_note(admin_notes)},
        ref_type=RefType.LEAVE,
        ref_id=request_id,
    )


# ── Care record ────────────────────────────────────────────────────────────


async def notify_report_uploaded(
    db: Prisma,
    report_id: str,
    *,
    patient_user_id: str,
    title: str = "",
    therapist_name: str = "",
) -> None:
    """A therapist filed a report or exercise plan for the patient."""
    what = (title or "").strip()
    await _announce(
        db,
        patient_user_id,
        type=NotificationType.REPORT_UPLOADED,
        audience=Audience.PATIENT,
        values={
            "therapist_name": therapist_name or "Your therapist",
            "report_detail": '"{}" is ready to read.'.format(what)
            if what
            else "is ready to read.",
        },
        ref_type=RefType.REPORT,
        ref_id=report_id,
    )


# ── Rewards ────────────────────────────────────────────────────────────────


async def notify_referral_joined(
    db: Prisma, *, referrer_user_id: str, joiner_name: str = "", joiner_user_id: str = ""
) -> None:
    """Someone signed up with this user's referral code.

    Keyed on the joiner, so it is written once per person invited -- the payout
    that follows their first completed session is a separate event.
    """
    await _announce(
        db,
        referrer_user_id,
        type=NotificationType.REFERRAL_JOINED,
        values={"joiner_name": _first_name(joiner_name) or "Someone"},
        ref_type=RefType.REFERRAL,
        ref_id=joiner_user_id or None,
    )


async def notify_referral_rewarded(
    db: Prisma, user_id: str, points: int, *, transaction_id: str | None = None
) -> None:
    """Referral points landed in the ledger."""
    await _announce(
        db,
        user_id,
        type=NotificationType.REFERRAL_REWARDED,
        values={"points": str(points)},
        ref_type=RefType.REFERRAL,
        ref_id=transaction_id,
    )


async def notify_package_expired(db: Prisma, purchase, *, unused: int) -> None:
    """A package passed its validity date; its unused sessions are forfeited.

    Naturally once per purchase: expiry flips ACTIVE to EXPIRED under a
    compare-and-set, and the purchase id is the dedupe key besides.
    """
    expires = getattr(purchase, "expiresAt", None)
    await _announce(
        db,
        purchase.userId,
        type=NotificationType.PACKAGE_EXPIRED,
        values={
            "package_name": purchase.packageName,
            "date": expires.strftime("%d %b %Y") if expires else "",
            "unused_note": (
                f"{unused} unused session{'s' if unused != 1 else ''} can no "
                "longer be booked."
                if unused > 0
                else "Every session in it was used."
            ),
        },
        ref_type=RefType.PACKAGE,
        ref_id=purchase.id,
        audience=Audience.PATIENT,
    )


async def notify_points_matured(db: Prisma, user_id: str, points: int) -> None:
    """Held points finished their hold and can now be spent.

    Naturally once-per-row: maturation flips PENDING to AVAILABLE, so the same
    points can never mature twice.
    """
    if points <= 0:
        return
    await _announce(
        db,
        user_id,
        type=NotificationType.POINTS_MATURED,
        values={"points": str(points)},
        ref_type=RefType.POINTS,
        once=False,
    )


async def notify_session_credit_earned(
    db: Prisma,
    user_id: str,
    points: int,
    *,
    session_id: str,
) -> None:
    """Notify a therapist after a completed session earns credit points."""
    await _announce(
        db,
        user_id,
        type=NotificationType.SESSION_CREDIT_EARNED,
        values={"points": str(points)},
        ref_type=RefType.SESSION,
        ref_id=session_id,
        audience=Audience.THERAPIST,
    )


async def notify_monthly_goal_achieved(
    db: Prisma,
    user_id: str,
    *,
    target: int,
    points: int,
    goal_id: str,
) -> None:
    """Notify a therapist after reaching a monthly session-credit goal."""
    await _announce(
        db,
        user_id,
        type=NotificationType.MONTHLY_GOAL_ACHIEVED,
        values={
            "target": str(target),
            "points": str(points),
        },
        ref_type=RefType.POINTS,
        ref_id=goal_id,
        audience=Audience.THERAPIST,
    )
