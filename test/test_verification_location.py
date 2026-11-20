"""SCRUM-136: the admin verification row carries the therapist's city and address."""

from datetime import datetime
from types import SimpleNamespace

from app.models.verification import VerificationResponse
from app.services.verification import _build_verification_response

NOW = datetime(2026, 11, 1, 9, 0)


def _row(*, therapist_city="Pokhara", user_city="Kathmandu", address="Lakeside 4", phone="9812345678"):
    user = SimpleNamespace(phone="9800000000", city=user_city, address=address)
    therapist = SimpleNamespace(name="Dr T", city=therapist_city, user=user)
    return SimpleNamespace(
        id="v1", therapistId="t1", therapist=therapist, documentType="NMC license",
        documentUrl="/u/1", fileName="1.pdf", fileSize=10, uploaded=NOW, expires=None,
        status="Pending review", note=None, severity=None, reportedBy="Self-signup",
        phone=phone, createdAt=NOW, updatedAt=NOW,
    )


def test_the_therapist_city_and_user_address_are_included():
    out = _build_verification_response(_row())
    assert out["city"] == "Pokhara"
    assert out["address"] == "Lakeside 4"
    assert out["phone"] == "9812345678"
    VerificationResponse(**out)


def test_the_user_city_is_the_fallback_when_the_profile_has_none():
    out = _build_verification_response(_row(therapist_city=""))
    assert out["city"] == "Kathmandu"


def test_no_user_means_no_location_not_an_error():
    row = _row()
    row.therapist.user = None
    out = _build_verification_response(row)
    assert out["city"] == "Pokhara"
    assert out["address"] is None


def test_no_therapist_at_all():
    row = _row()
    row.therapist = None
    out = _build_verification_response(row)
    assert out["city"] is None and out["address"] is None
