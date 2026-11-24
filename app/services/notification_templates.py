"""The copy of every notification, as data.

Each notification the product can send has a *template* per recipient role
(`audience`): a title and a body with `{name}` placeholders. The defaults below
are the English copy and the only thing code needs to run; admins can override
them per locale (see `notification_template_store.py`).

Producers in `notification_events.py` work out the facts (who, when, how much,
and any wording that depends on a branch -- a home visit versus a clinic one,
who cancelled, whether a reason was given) and hand them over as placeholder
values. A template therefore never contains logic, and an admin editing one
cannot break a sentence by removing a branch.

Rendering is a single regex pass that swaps whole `{name}` tokens. It is not
`str.format`: there is no attribute or index access, so an admin-supplied
template cannot reach into an object, and braces that are not a plain token are
left alone.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    Audience,
    NotificationCategory,
    NotificationType,
)


@dataclass(frozen=True)
class Placeholder:
    name: str
    example: str


@dataclass(frozen=True)
class TemplateDef:
    type: NotificationType
    audience: Audience
    description: str
    placeholders: tuple[Placeholder, ...]
    title: str
    body: str
    # Whether the push is on until an admin switches it off. Feed-only types
    # (payout notices) start off; the admin can turn their push on.
    push_default: bool = True

    @property
    def category(self) -> NotificationCategory:
        return CATEGORY_BY_TYPE[self.type]

    @property
    def names(self) -> frozenset[str]:
        return frozenset(p.name for p in self.placeholders)


# ── Rendering ──────────────────────────────────────────────────────────────

_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SPACE_RUN = re.compile(r" {2,}")
# Stands in for a token that rendered empty until its neighbouring gap is closed.
_EMPTY = chr(0xE000)
_EMPTY_RUN = re.compile(f" ?{_EMPTY}(?: ?{_EMPTY})* ?")
# A plain token (skipped) or a brace that is not part of one (captured).
_STRAY = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}|(\{[^{}]*\}?|\})")


def find_placeholders(text: str) -> list[str]:
    """Distinct `{name}` tokens in `text`, in order of first appearance."""
    return list(dict.fromkeys(_TOKEN.findall(text)))


def find_stray_braces(text: str) -> list[str]:
    """Fragments with a `{` or `}` that is not part of a plain `{name}` token."""
    return [m.group(1) for m in _STRAY.finditer(text) if m.group(1)]


def validate_placeholders(text: str, allowed: Iterable[str]) -> list[str]:
    """Names used in `text` that are not in `allowed`."""
    permitted = set(allowed)
    return [name for name in find_placeholders(text) if name not in permitted]


def render_template(
    text: str, values: Mapping[str, object], allowed: Iterable[str]
) -> str:
    """Replace `{name}` tokens for allowed names; a missing value is empty.

    Tokens whose name is not allowed stay as written. Optional fragments (a
    reason, a rebooking hint) are passed as empty strings when absent: the gap
    around them closes to a single space. Spaces inside values are never
    touched; only runs of spaces written in the template are collapsed.
    """
    permitted = set(allowed)

    def substitute(match: re.Match) -> str:
        name = match.group(1)
        if name not in permitted:
            return match.group(0)
        value = values.get(name)
        return _EMPTY if value is None or value == "" else str(value)

    pieces = []
    position = 0
    for match in _TOKEN.finditer(text):
        pieces.append(_SPACE_RUN.sub(" ", text[position : match.start()]))
        pieces.append(substitute(match))
        position = match.end()
    pieces.append(_SPACE_RUN.sub(" ", text[position:]))

    def close_gap(run: re.Match) -> str:
        return " " if run.group(0).startswith(" ") or run.group(0).endswith(" ") else ""

    return _EMPTY_RUN.sub(close_gap, "".join(pieces)).strip()


def category_for(type_: NotificationType | str) -> NotificationCategory:
    return CATEGORY_BY_TYPE[NotificationType(type_)]


# ── Placeholders ───────────────────────────────────────────────────────────

THERAPIST_NAME = Placeholder("therapist_name", "Anita Sharma")
PATIENT_NAME = Placeholder("patient_name", "Ramesh Karki")
WHEN = Placeholder("when", "Sat, 14 Jun at 10:00")
VERB = Placeholder("verb", "will visit you")
REBOOK_HINT = Placeholder("rebook_hint", "You can book another time from the app.")
AMOUNT = Placeholder("amount", "Rs 1,500")
REASON_NOTE = Placeholder("reason_note", "Reason: The session was attended")
DOCUMENT = Placeholder("document", "Educational Certificate")
YOUR = Placeholder("your", "Anita, your")
DATES = Placeholder("dates", "2026-06-20 to 2026-06-24")
POINTS = Placeholder("points", "250")
REFERENCE = Placeholder("reference", "PO-0419")
ACCOUNT = Placeholder("account", "eSewa (98•••••210)")
REASON = Placeholder("reason", "The eSewa name did not match your profile name")


# ── Defaults ───────────────────────────────────────────────────────────────

_P = Audience.PATIENT
_T = Audience.THERAPIST
_N = NotificationType

_DEFS: tuple[TemplateDef, ...] = (
    # -- Bookings --
    TemplateDef(
        _N.SESSION_BOOKED,
        _P,
        "A patient's booking was confirmed.",
        (THERAPIST_NAME, VERB, WHEN),
        "Booking confirmed",
        "{therapist_name} {verb} on {when}.",
    ),
    TemplateDef(
        _N.SESSION_NEW_BOOKING,
        _T,
        "A patient booked a session with the therapist.",
        (PATIENT_NAME, WHEN),
        "New booking",
        "{patient_name} booked you for {when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULED,
        _P,
        "A session was moved to a new time (patient's copy).",
        (THERAPIST_NAME, WHEN),
        "Session moved",
        "Your session with {therapist_name} is now on {when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULED,
        _T,
        "A patient moved their session to a new time (therapist's copy).",
        (PATIENT_NAME, WHEN),
        "Session moved",
        "{patient_name} moved their session to {when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_REQUESTED,
        _P,
        "The therapist asked to move a session; the patient is told it is pending.",
        (THERAPIST_NAME, WHEN),
        "Reschedule requested",
        "{therapist_name} has asked to move your {when} session. We will confirm "
        "a new time with you shortly.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_REQUESTED,
        _T,
        "A patient asked to move a session; the therapist has to answer.",
        (PATIENT_NAME, WHEN),
        "Reschedule requested",
        "{patient_name} has asked to move the {when} session.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_APPROVED,
        _P,
        "Admin approved the therapist's reschedule request (patient's copy).",
        (THERAPIST_NAME, WHEN),
        "Reschedule approved",
        "Your session with {therapist_name} has been moved to {when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_APPROVED,
        _T,
        "Admin approved the therapist's reschedule request (therapist's copy).",
        (PATIENT_NAME, WHEN),
        "Reschedule approved",
        "Your reschedule request was approved — {patient_name}'s session is now "
        "{when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_DECLINED,
        _P,
        "Admin declined the therapist's reschedule request (patient's copy).",
        (THERAPIST_NAME, WHEN),
        "Reschedule declined",
        "Your session with {therapist_name} stays at {when}.",
    ),
    TemplateDef(
        _N.SESSION_RESCHEDULE_DECLINED,
        _T,
        "Admin declined the therapist's reschedule request (therapist's copy). "
        "`reason_note` is empty when admin gave no note.",
        (WHEN, REASON_NOTE),
        "Reschedule declined",
        "Your reschedule request was declined — the session stays at {when}. "
        "{reason_note}",
    ),
    TemplateDef(
        _N.SESSION_DECLINE_REQUESTED,
        _T,
        "The therapist asked to hand a session back; acknowledges the request.",
        (PATIENT_NAME, WHEN),
        "Decline request sent",
        "We have your request to decline the {when} session with {patient_name}. "
        "Our team will confirm before the patient is told.",
    ),
    TemplateDef(
        _N.SESSION_DECLINE_APPROVED,
        _P,
        "Admin approved the therapist's decline request; the patient hears the "
        "session is cancelled.",
        (THERAPIST_NAME, WHEN),
        "Session cancelled",
        "{therapist_name} cancelled your {when} session. You can book another "
        "time from the app.",
    ),
    TemplateDef(
        _N.SESSION_DECLINE_APPROVED,
        _T,
        "Admin approved the therapist's decline request (therapist's copy).",
        (PATIENT_NAME, WHEN),
        "Decline request approved",
        "Your decline request was approved — the {when} session with "
        "{patient_name} is cancelled.",
    ),
    TemplateDef(
        _N.SESSION_DECLINE_DECLINED,
        _T,
        "Admin declined the therapist's decline request. `reason_note` is empty "
        "when admin gave no note.",
        (PATIENT_NAME, WHEN, REASON_NOTE),
        "Decline request declined",
        "Your decline request was declined — the {when} session with "
        "{patient_name} continues as scheduled. {reason_note}",
    ),
    TemplateDef(
        _N.SESSION_CANCELLED,
        _P,
        "A session was cancelled. `cancellation` says who cancelled it.",
        (
            Placeholder(
                "cancellation",
                "Anita Sharma cancelled your Sat, 14 Jun at 10:00 session.",
            ),
            REBOOK_HINT,
        ),
        "Session cancelled",
        "{cancellation} {rebook_hint}",
    ),
    TemplateDef(
        _N.SESSION_CANCELLED,
        _T,
        "A session was cancelled. `cancellation` says who cancelled it.",
        (
            Placeholder(
                "cancellation",
                "Ramesh Karki cancelled the Sat, 14 Jun at 10:00 session.",
            ),
        ),
        "Session cancelled",
        "{cancellation}",
    ),
    TemplateDef(
        _N.SESSION_STARTED,
        _P,
        "The therapist started the visit.",
        (THERAPIST_NAME,),
        "Your visit has started",
        "{therapist_name} has started your visit. The session is under way.",
    ),
    TemplateDef(
        _N.SESSION_COMPLETED,
        _P,
        "A visit finished and the patient has already rated the therapist.",
        (THERAPIST_NAME, WHEN),
        "Session completed",
        "Your {when} session with {therapist_name} is complete. Take care and "
        "rest well.",
    ),
    TemplateDef(
        _N.SESSION_COMPLETED,
        _T,
        "A visit finished; records the earnings.",
        (PATIENT_NAME, WHEN, Placeholder("fee", "Rs 1,500")),
        "Session completed",
        "Your {when} session with {patient_name} is marked complete. {fee} has "
        "been added to your earnings.",
    ),
    TemplateDef(
        _N.SESSION_RATE_REQUEST,
        _P,
        "A visit finished; asks the patient to rate it while the rating window "
        "is open.",
        (THERAPIST_NAME,),
        "How was your session?",
        "How was your session with {therapist_name}? Tap to rate.",
    ),
    TemplateDef(
        _N.SESSION_CONFIRM_REQUEST,
        _P,
        "A visit finished; asks the patient to confirm it happened, which "
        "releases the therapist's payment.",
        (THERAPIST_NAME,),
        "Did your visit happen?",
        "Did your visit with {therapist_name} happen? Tap to confirm.",
    ),
    TemplateDef(
        _N.SESSION_CONFIRMED,
        _T,
        "The patient confirmed the visit happened.",
        (PATIENT_NAME,),
        "Visit confirmed",
        "{patient_name} confirmed your visit. Your payment is released.",
    ),
    TemplateDef(
        _N.PACKAGE_EXPIRED,
        _P,
        "A therapy package passed its validity date. Unused sessions are "
        "forfeited and visits booked after that date are cancelled.",
        (
            Placeholder("package_name", "Knee Replacement Therapy"),
            Placeholder("date", "17 Jan 2027"),
            Placeholder(
                "unused_note", "2 unused sessions can no longer be booked."
            ),
        ),
        "Your package has expired",
        "{package_name} expired on {date}. {unused_note}",
    ),
    # -- Money --
    TemplateDef(
        _N.PAYMENT_RECEIVED,
        _P,
        "A payment settled. `visit_details` is empty when the payment is not "
        "tied to a session.",
        (
            Placeholder("method", "Khalti"),
            AMOUNT,
            Placeholder(
                "visit_details",
                "Anita Sharma will visit you on Sat, 14 Jun at 10:00.",
            ),
        ),
        "Payment received",
        "{method} payment of {amount} confirmed. {visit_details}",
    ),
    TemplateDef(
        _N.REFUND_REQUESTED,
        _P,
        "A refund case was opened on the patient's booking. `booking_suffix` is "
        "empty or starts with a space.",
        (AMOUNT, Placeholder("booking_suffix", " for booking 7F3A21")),
        "Refund request received",
        "We have opened a refund request of {amount}{booking_suffix}. Our team "
        "will review it and get back to you.",
    ),
    TemplateDef(
        _N.REFUND_APPROVED,
        _P,
        "A refund was approved.",
        (AMOUNT,),
        "Refund approved",
        "Your refund of {amount} is approved. We will send it within a few "
        "working days and let you know when it is done.",
    ),
    TemplateDef(
        _N.REFUND_DETAILS_NEEDED,
        _P,
        "A refund is approved but we need to know which wallet to send it to.",
        (AMOUNT,),
        "Tell us where to send your refund",
        "Your refund of {amount} is approved. Please add your eSewa, Khalti or "
        "Fonepay number so we can send it.",
    ),
    TemplateDef(
        _N.REFUND_COMPLETED,
        _P,
        "An admin has sent the refund. `reference_note` is empty for cash.",
        (
            AMOUNT,
            Placeholder("method", "eSewa"),
            Placeholder("reference_note", "Reference: 0AB12CD."),
        ),
        "Refund sent",
        "We have sent your refund of {amount} through {method}. {reference_note}",
    ),
    TemplateDef(
        _N.REFUND_DELAYED,
        _P,
        "An admin could not send the refund and will try again.",
        (AMOUNT,),
        "Your refund is delayed",
        "We could not send your refund of {amount} yet. Our team will try again "
        "and keep you updated.",
    ),
    TemplateDef(
        _N.REFUND_DENIED,
        _P,
        "A refund was denied. `reason_note` is empty when no reason was given.",
        (AMOUNT, REASON_NOTE),
        "Refund not approved",
        "We could not approve your refund of {amount}. {reason_note} Contact "
        "support if you would like us to look again.",
    ),
    # -- Payouts (therapist only; feed first, push off until an admin turns it on) --
    TemplateDef(
        _N.PAYOUT_APPROVED,
        _T,
        "The payout team approved a payout request and is sending the money.",
        (REFERENCE, AMOUNT, ACCOUNT),
        "Payout approved",
        "Your payout {reference} of {amount} was approved and is being sent to your {account}.",
        push_default=False,
    ),
    TemplateDef(
        _N.PAYOUT_PAID,
        _T,
        "The money of a payout request was sent.",
        (AMOUNT, ACCOUNT),
        "Payout sent",
        "{amount} was sent to your {account}.",
        push_default=False,
    ),
    TemplateDef(
        _N.PAYOUT_REJECTED,
        _T,
        "A payout request was rejected; the money is back in the balance. `reason` is the payout team's own text.",
        (REFERENCE, REASON),
        "Payout rejected",
        "Your payout {reference} was rejected: {reason}. The money is back in your balance.",
        push_default=False,
    ),
    # -- Therapist lifecycle --
    TemplateDef(
        _N.APPLICATION_APPROVED,
        _T,
        "The therapist application was approved. `your` is \"Anita, your\" "
        "when the name is known, else \"Your\".",
        (YOUR,),
        "You are verified",
        "{your} therapist account is approved. Set your availability and you "
        "will start receiving bookings.",
    ),
    TemplateDef(
        _N.APPLICATION_REJECTED,
        _T,
        "The therapist application was rejected. `reason_note` is empty when no "
        "note was given.",
        (YOUR, REASON_NOTE),
        "Update on your application",
        "{your} therapist application was not approved. {reason_note} You can "
        "reapply with updated documents once the issue is resolved.",
    ),
    TemplateDef(
        _N.RATE_CHANGE_APPROVED,
        _T,
        "A session-rate change was approved.",
        (Placeholder("new_rate", "Rs 2,000"),),
        "New rate approved",
        "Your session rate is now {new_rate}. New bookings will be charged at "
        "this rate.",
    ),
    TemplateDef(
        _N.RATE_CHANGE_REJECTED,
        _T,
        "A session-rate change was rejected. `reason_note` is empty when no "
        "note was given.",
        (REASON_NOTE,),
        "Rate change not approved",
        "Your rate change request was not approved. {reason_note} Your current "
        "rate stays as it is.",
    ),
    TemplateDef(
        _N.DOCUMENT_VERIFIED,
        _T,
        "An admin verified a replacement document of an approved therapist. "
        "`document` is its kind, such as \"Educational Certificate\".",
        (DOCUMENT,),
        "Document verified",
        "Your {document} was verified.",
    ),
    TemplateDef(
        _N.DOCUMENT_REJECTED,
        _T,
        "An admin rejected a replacement document of an approved therapist. "
        "`reason_note` is empty when no note was given.",
        (DOCUMENT, REASON_NOTE),
        "Document not accepted",
        "Your {document} was not accepted. {reason_note} Upload a new copy from "
        "Update bio & portfolio. Your account is not affected.",
    ),
    TemplateDef(
        _N.LEAVE_APPROVED,
        _T,
        "A time-off request was approved.",
        (DATES,),
        "Time off approved",
        "Your time off for {dates} is approved. Those slots are now closed to "
        "new bookings.",
    ),
    TemplateDef(
        _N.LEAVE_REJECTED,
        _T,
        "A time-off request was rejected. `reason_note` is empty when no note "
        "was given.",
        (DATES, REASON_NOTE),
        "Time off not approved",
        "Your time off request for {dates} was not approved. {reason_note} Your "
        "schedule is unchanged.",
    ),
    # -- Care record --
    TemplateDef(
        _N.REPORT_UPLOADED,
        _P,
        "A therapist filed a report or exercise plan for the patient.",
        (
            THERAPIST_NAME,
            Placeholder(
                "report_detail", "\"Week 3 exercise plan\" is ready to read."
            ),
        ),
        "New report from your therapist",
        "{therapist_name} shared a report with you. {report_detail}",
    ),
    # -- Rewards --
    *(
        definition
        for audience in Audience
        for definition in (
            TemplateDef(
                _N.REFERRAL_JOINED,
                audience,
                "Someone signed up with the recipient's referral code.",
                (Placeholder("joiner_name", "Bishal"),),
                "{joiner_name} joined with your code",
                "{joiner_name} signed up using your referral code. You earn "
                + (
                    "points when they book their first session, or, for a "
                    "physiotherapist, once they are verified."
                    if audience == _T
                    else "points when they book their first session."
                ),
            ),
            TemplateDef(
                _N.REFERRAL_REWARDED,
                audience,
                "Referral points landed in the recipient's ledger.",
                (POINTS,),
                "You earned {points} points",
                "Thanks for your referral. The points are in your rewards "
                "balance."
                + (
                    " Redeem them into your earnings once you reach a level."
                    if audience == _T
                    else ""
                ),
            ),
            TemplateDef(
                _N.POINTS_MATURED,
                audience,
                "Held points finished their hold and can now be spent.",
                (POINTS,),
                "{points} points are ready to use",
                "Your held points have cleared. "
                + (
                    "Redeem them into your earnings once you reach a level."
                    if audience == _T
                    else "Apply them to your next booking to lower the fee."
                ),
            ),
        )
    ),
    TemplateDef(
        _N.SESSION_CREDIT_EARNED,
        _T,
        "The therapist earned credits for a completed session.",
        (POINTS,),
        "You earned {points} credit points",
        "Your completed session earned {points} credit points.",
    ),
    TemplateDef(
        _N.MONTHLY_GOAL_ACHIEVED,
        _T,
        "The therapist completed the monthly session goal.",
        (
            Placeholder("target", "20"),
            Placeholder("points", "500"),
        ),
        "Monthly goal achieved",
        "Congratulations! You completed {target} sessions and earned "
        "{points} credit points.",
    ),
    # -- Reminders --
    TemplateDef(
        _N.SESSION_REMINDER_24H,
        _P,
        "Sent about a day before a scheduled visit (patient's copy).",
        (THERAPIST_NAME, VERB, WHEN),
        "Visit tomorrow",
        "Reminder: {therapist_name} {verb} on {when}.",
    ),
    TemplateDef(
        _N.SESSION_REMINDER_24H,
        _T,
        "Sent about a day before a scheduled visit (therapist's copy).",
        (PATIENT_NAME, WHEN),
        "Visit tomorrow",
        "Reminder: you have a session with {patient_name} on {when}.",
    ),
    TemplateDef(
        _N.SESSION_REMINDER_1H,
        _P,
        "Sent within the hour before a scheduled visit (patient's copy).",
        (THERAPIST_NAME, VERB, WHEN),
        "Visit within the hour",
        "{therapist_name} {verb} on {when}. Please be ready.",
    ),
    TemplateDef(
        _N.SESSION_REMINDER_1H,
        _T,
        "Sent within the hour before a scheduled visit (therapist's copy).",
        (PATIENT_NAME, WHEN),
        "Visit within the hour",
        "Your session with {patient_name} is on {when}.",
    ),
    TemplateDef(
        _N.SESSION_COMPLETE_REMINDER,
        _T,
        "Sent once to a therapist whose visit is still scheduled 30 minutes "
        "after its start, or has been running for over 4 hours.",
        (PATIENT_NAME,),
        "Did your visit happen?",
        "Did your visit with {patient_name} happen? Start it or mark it "
        "completed, otherwise the patient sees it as no response.",
    ),
)

DEFAULT_TEMPLATES: dict[tuple[NotificationType, Audience], TemplateDef] = {
    (definition.type, definition.audience): definition for definition in _DEFS
}
