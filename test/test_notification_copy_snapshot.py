"""Pins the exact wording of every notification the product can emit.

Each scenario drives one producer from `notification_events` with fixed data
and records `(type, recipient role, title, body, refType, refId)` for every row
it writes. The result is compared with `fixtures/notification_copy_snapshot.json`.

Notification copy is user-facing text that also reaches phones as push, so a
refactor of how it is built (templates, placeholders) must not move a single
character for default data. Change the fixture only when the copy is meant to
change.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import notification_events as events

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_PROFILE
from .test_notification_events import (
    PATIENT_USER_ID,
    SESSION_WITH_PARTIES,
    THERAPIST_USER_ID,
    WHEN,
    written,
)

SNAPSHOT_PATH = Path(__file__).parent / "fixtures" / "notification_copy_snapshot.json"

ROLE_BY_USER_ID = {PATIENT_USER_ID: "PATIENT", THERAPIST_USER_ID: "THERAPIST"}


def _session(**overrides) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(SESSION_WITH_PARTIES), **overrides})


def _party(base, **overrides) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(base), **overrides})


def _payment(**overrides) -> SimpleNamespace:
    fields = {
        "id": "payment-1",
        "userId": PATIENT_USER_ID,
        "amount": 1600.0,
        "status": "COMPLETED",
        "method": "KHALTI",
        "sessionId": "session-1",
    }
    return SimpleNamespace(**{**fields, **overrides})


def _lookup_user(**kwargs):
    user_id = kwargs["where"]["id"]
    role = ROLE_BY_USER_ID.get(user_id)
    return SimpleNamespace(id=user_id, role=role) if role else None


def _arrange(mock_db, session=SESSION_WITH_PARTIES, *, reviewed=False, payment=None):
    mock_db.session.find_unique.return_value = session
    mock_db.notification.find_first.return_value = None
    mock_db.review.find_first.return_value = (
        SimpleNamespace(id="review-1") if reviewed else None
    )
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    mock_db.payment.find_unique.return_value = payment
    mock_db.user.find_unique.side_effect = _lookup_user


# Shared sessions: a home visit and a clinic visit differ in the booking verb,
# and the nameless / dateless ones exercise the copy fallbacks.
CLINIC = _session(type="CLINIC")
DATE_ONLY = _session(time=None)
NO_DATE = _session(date=None, time=None)
NAMELESS = _session(
    therapist=_party(MOCK_THERAPIST_PROFILE, name=None),
    patient=_party(MOCK_PATIENT, name=None),
)


async def _booked(db):
    await events.notify_session_booked(db, "session-1")


async def _rescheduled(db):
    await events.notify_session_rescheduled(db, "session-1")


async def _reschedule_requested(db, actor):
    await events.notify_reschedule_requested(db, "session-1", actor_user_id=actor)


async def _resolved(db, request_type, approved):
    await events.notify_request_resolved(
        db, "session-1", request_type=request_type, approved=approved
    )


async def _cancelled(db, actor, reason=None):
    await events.notify_session_cancelled(
        db, "session-1", actor_user_id=actor, reason=reason
    )


async def _payment_received(db):
    await events.notify_payment_received(db, "payment-1")


async def _refund_opened(db, **kwargs):
    await events.notify_refund_opened(
        db, "refund-1", patient_user_id=PATIENT_USER_ID, amount=1500, **kwargs
    )


async def _refund_decided(db, decision, deny_reason=None):
    await events.notify_refund_decided(
        db,
        "refund-1",
        patient_user_id=PATIENT_USER_ID,
        decision=decision,
        amount=1500,
        deny_reason=deny_reason,
    )


async def _refund_details_needed(db):
    await events.notify_refund_details_needed(
        db, "refund-1", patient_user_id=PATIENT_USER_ID, amount=1500
    )


async def _refund_completed(db, **kwargs):
    await events.notify_refund_completed(
        db, "refund-1", patient_user_id=PATIENT_USER_ID, amount=1500, **kwargs
    )


async def _refund_delayed(db):
    await events.notify_refund_delayed(
        db, "refund-1", patient_user_id=PATIENT_USER_ID, amount=1500
    )


async def _application(db, **kwargs):
    await events.notify_application_decided(
        db, user_id=THERAPIST_USER_ID, therapist_id="therapist-1", **kwargs
    )


async def _document(db, **kwargs):
    await events.notify_document_decided(
        db, user_id=THERAPIST_USER_ID, therapist_id="therapist-1", **kwargs
    )


async def _rate_change(db, **kwargs):
    await events.notify_rate_change_decided(
        db, "rate-1", therapist_id="therapist-1", **kwargs
    )


async def _leave(db, **kwargs):
    await events.notify_block_request_decided(
        db, "leave-1", therapist_id="therapist-1", **kwargs
    )


async def _report(db, **kwargs):
    await events.notify_report_uploaded(
        db, "report-1", patient_user_id=PATIENT_USER_ID, **kwargs
    )


async def _referral_joined(db, user_id, **kwargs):
    await events.notify_referral_joined(
        db, referrer_user_id=user_id, joiner_user_id="user-9", **kwargs
    )


async def _referral_rewarded(db, user_id):
    await events.notify_referral_rewarded(db, user_id, 250, transaction_id="pt-1")


async def _points_matured(db, user_id):
    await events.notify_points_matured(db, user_id, 500)


async def _package_expired(db, unused):
    purchase = SimpleNamespace(
        id="purchase-1",
        userId=PATIENT_USER_ID,
        packageName="Knee Replacement Therapy",
        expiresAt=datetime(2027, 1, 17, 6, 0, tzinfo=UTC),
    )
    await events.notify_package_expired(db, purchase, unused=unused)


async def _payout_decided(db, decision, **overrides):
    request = SimpleNamespace(
        **{
            "id": "po-1",
            "reference": "PO-0419",
            "amount": 10000,
            "accountType": "ESEWA",
            "accountLabel": "eSewa",
            "accountNumber": "9841234210",
            "rejectReason": None,
            "therapist": SimpleNamespace(id="therapist-1", userId=THERAPIST_USER_ID),
            **overrides,
        }
    )
    await events.notify_payout_decided(db, request, decision)


# name -> (arrangement kwargs, producer call)
SCENARIOS = {
    "booked_home_visit": ({}, lambda db: _booked(db)),
    "booked_clinic": ({"session": CLINIC}, lambda db: _booked(db)),
    "booked_without_names": ({"session": NAMELESS}, lambda db: _booked(db)),
    "rescheduled": ({}, lambda db: _rescheduled(db)),
    "rescheduled_date_only": ({"session": DATE_ONLY}, lambda db: _rescheduled(db)),
    "rescheduled_no_date": ({"session": NO_DATE}, lambda db: _rescheduled(db)),
    "reschedule_requested_by_therapist": (
        {},
        lambda db: _reschedule_requested(db, THERAPIST_USER_ID),
    ),
    "reschedule_requested_by_patient": (
        {},
        lambda db: _reschedule_requested(db, PATIENT_USER_ID),
    ),
    "reschedule_requested_no_actor": ({}, lambda db: _reschedule_requested(db, None)),
    "decline_requested": ({}, lambda db: events.notify_decline_requested(db, "session-1")),
    "reschedule_approved": (
        {},
        lambda db: _resolved(db, "RESCHEDULE_REQUESTED", True),
    ),
    "reschedule_declined": (
        {},
        lambda db: _resolved(db, "RESCHEDULE_REQUESTED", False),
    ),
    "decline_approved": ({}, lambda db: _resolved(db, "DECLINE_REQUESTED", True)),
    "decline_declined": ({}, lambda db: _resolved(db, "DECLINE_REQUESTED", False)),
    "cancelled_by_patient": ({}, lambda db: _cancelled(db, PATIENT_USER_ID)),
    "cancelled_by_therapist": ({}, lambda db: _cancelled(db, THERAPIST_USER_ID)),
    "cancelled_by_admin": ({}, lambda db: _cancelled(db, "admin-1")),
    "cancelled_no_actor": ({}, lambda db: _cancelled(db, None)),
    "cancelled_for_leave": (
        {},
        lambda db: _cancelled(db, None, reason="therapist_leave"),
    ),
    "started": ({}, lambda db: events.notify_session_started(db, "session-1")),
    "completed_rate_request": (
        {"session": _session(endedAt=datetime.now(UTC))},
        lambda db: events.notify_session_completed(db, "session-1"),
    ),
    "completed_already_reviewed": (
        {"session": _session(endedAt=datetime.now(UTC)), "reviewed": True},
        lambda db: events.notify_session_completed(db, "session-1"),
    ),
    "confirmed_by_patient": (
        {},
        lambda db: events.notify_session_confirmed(db, "session-1"),
    ),
    "complete_reminder": (
        {},
        lambda db: events.notify_complete_reminder(db, "session-1"),
    ),
    "payment_for_home_visit": ({"payment": _payment()}, _payment_received),
    "payment_for_clinic_visit": (
        {"session": CLINIC, "payment": _payment(method="bank_transfer")},
        _payment_received,
    ),
    "payment_without_session": (
        {"payment": _payment(sessionId=None, method="ESEWA")},
        _payment_received,
    ),
    "payment_without_method": (
        {"payment": _payment(sessionId=None, method=None)},
        _payment_received,
    ),
    "payment_not_completed": (
        {"payment": _payment(status="PENDING")},
        _payment_received,
    ),
    "refund_opened_with_booking": ({}, lambda db: _refund_opened(db, booking_id="session-1")),
    "refund_opened_without_booking": ({}, lambda db: _refund_opened(db)),
    "refund_approved": ({}, lambda db: _refund_decided(db, "APPROVED")),
    "refund_details_needed": ({}, _refund_details_needed),
    "refund_completed_with_reference": (
        {},
        lambda db: _refund_completed(db, paid_via="KHALTI", reference="0AB12CD"),
    ),
    "refund_completed_in_cash": ({}, lambda db: _refund_completed(db, paid_via="CASH")),
    "refund_delayed": ({}, _refund_delayed),
    "refund_denied_with_reason": (
        {},
        lambda db: _refund_decided(db, "DENIED", "The session was attended"),
    ),
    "refund_denied_blank_reason": ({}, lambda db: _refund_decided(db, "DENIED", "   ")),
    "refund_denied_no_reason": ({}, lambda db: _refund_decided(db, "DENIED")),
    "application_approved_named": (
        {},
        lambda db: _application(db, user_name="Anisha Shrestha", approved=True),
    ),
    "application_approved_nameless": ({}, lambda db: _application(db, approved=True)),
    "application_rejected_named_with_note": (
        {},
        lambda db: _application(
            db, user_name="Anisha Shrestha", approved=False, note="Licence unclear"
        ),
    ),
    "application_rejected_nameless_no_note": (
        {},
        lambda db: _application(db, approved=False),
    ),
    "document_verified": (
        {},
        lambda db: _document(db, document="Educational Certificate", approved=True),
    ),
    "document_rejected_with_note": (
        {},
        lambda db: _document(
            db, document="Citizenship / ID", approved=False, note="Photo is blurry"
        ),
    ),
    "document_rejected_no_note": (
        {},
        lambda db: _document(db, document="NMC license", approved=False),
    ),
    "rate_change_approved": (
        {},
        lambda db: _rate_change(db, approved=True, new_rate=2000),
    ),
    "rate_change_rejected_with_notes": (
        {},
        lambda db: _rate_change(db, approved=False, admin_notes="Too steep a jump"),
    ),
    "rate_change_rejected_no_notes": ({}, lambda db: _rate_change(db, approved=False)),
    "leave_approved_range": (
        {},
        lambda db: _leave(
            db, approved=True, date_from="2024-06-20", date_to="2024-06-24"
        ),
    ),
    "leave_approved_single_day": (
        {},
        lambda db: _leave(
            db, approved=True, date_from="2024-06-20", date_to="2024-06-20"
        ),
    ),
    "leave_approved_no_dates": ({}, lambda db: _leave(db, approved=True)),
    "leave_rejected_with_notes": (
        {},
        lambda db: _leave(
            db,
            approved=False,
            date_from="2024-06-20",
            date_to="2024-06-24",
            admin_notes="Clinic is short-staffed",
        ),
    ),
    "leave_rejected_no_notes": (
        {},
        lambda db: _leave(db, approved=False, date_from="2024-06-20"),
    ),
    "report_with_title": (
        {},
        lambda db: _report(
            db, title="Week 3 exercise plan", therapist_name="Anisha Shrestha"
        ),
    ),
    "report_without_title": (
        {},
        lambda db: _report(db, therapist_name="Anisha Shrestha"),
    ),
    "report_without_therapist_name": ({}, lambda db: _report(db, title="Week 3 plan")),
    "referral_joined_patient": (
        {},
        lambda db: _referral_joined(db, PATIENT_USER_ID, joiner_name="Bishal Karki"),
    ),
    "referral_joined_nameless": (
        {},
        lambda db: _referral_joined(db, PATIENT_USER_ID),
    ),
    "referral_joined_therapist": (
        {},
        lambda db: _referral_joined(db, THERAPIST_USER_ID, joiner_name="Sita Rai"),
    ),
    "referral_rewarded_patient": ({}, lambda db: _referral_rewarded(db, PATIENT_USER_ID)),
    "referral_rewarded_therapist": (
        {},
        lambda db: _referral_rewarded(db, THERAPIST_USER_ID),
    ),
    "points_matured_patient": ({}, lambda db: _points_matured(db, PATIENT_USER_ID)),
    "points_matured_therapist": ({}, lambda db: _points_matured(db, THERAPIST_USER_ID)),
    "package_expired_with_unused": ({}, lambda db: _package_expired(db, 2)),
    "package_expired_one_unused": ({}, lambda db: _package_expired(db, 1)),
    "package_expired_all_used": ({}, lambda db: _package_expired(db, 0)),
    "payout_approved": ({}, lambda db: _payout_decided(db, "APPROVED")),
    "payout_paid": ({}, lambda db: _payout_decided(db, "PAID")),
    "payout_rejected": (
        {},
        lambda db: _payout_decided(
            db, "REJECTED", rejectReason="The eSewa name did not match your profile name."
        ),
    ),
}


async def capture(mock_db, name: str) -> list[dict]:
    """Run one scenario and return every notification row it wrote."""
    arrangement, call = SCENARIOS[name]
    _arrange(mock_db, **arrangement)
    await call(mock_db)
    return [
        {
            "type": row["type"],
            "recipientRole": ROLE_BY_USER_ID[row["userId"]],
            "title": row["title"],
            "body": row["body"],
            "refType": row["refType"],
            "refId": row["refId"],
        }
        for row in written(mock_db)
    ]


def _snapshot() -> dict:
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


def test_snapshot_covers_exactly_the_scenarios():
    assert set(_snapshot()) == set(SCENARIOS)


# Raised by the reminder pass, not by an event producer; their copy is covered
# in test_reminder_templates.py.
REMINDER_TYPES = {"SESSION_REMINDER_24H", "SESSION_REMINDER_1H"}


def test_every_notification_type_is_pinned():
    pinned = {row["type"] for rows in _snapshot().values() for row in rows}
    assert pinned | REMINDER_TYPES == {str(member) for member in events.NotificationType}


@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_copy_is_unchanged(mock_db, name):
    assert await capture(mock_db, name) == _snapshot()[name]
