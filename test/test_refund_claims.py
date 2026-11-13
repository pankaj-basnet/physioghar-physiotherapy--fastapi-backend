"""A patient claiming a refund: who may, for how much, and where it goes."""

import json
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app import settings
from app.clock import nepal_today
from app.services.payments.refunds import execute_refund
from app.services.payments.registry import get_gateway
from app.services.refund import file_patient_claim

from .payment_fakes import FakeDB

PATIENT = "patient-1"


@pytest.fixture
def db():
    return FakeDB()


async def paid(db, *, method="ESEWA", status="COMPLETED", days_ago=2, amount=1800, user=PATIENT):
    return await db.payment.create(data={
        "id": "pay1", "userId": user, "amount": Decimal(amount), "method": method,
        "status": status, "sessionId": "sess-1", "currency": "NPR",
        "paidAt": datetime.now(timezone.utc) - timedelta(days=days_ago),
    })


def claim(**overrides):
    return {
        "paymentId": "pay1", "reason": "DOUBLE_CHARGE", "note": None, "expectedAmount": None,
        "evidenceUrl": None, "refundMethod": "ESEWA", "walletMobile": "9812345678",
        "accountHolder": "A Patient", **overrides,
    }


async def refused(db, code, **overrides):
    with pytest.raises(HTTPException) as err:
        await file_patient_claim(db, PATIENT, claim(**overrides))
    assert err.value.status_code == code


class TestWhoCanClaim:
    async def test_a_claim_opens_a_pending_case_for_what_was_paid(self, db):
        await paid(db)
        refund = await file_patient_claim(db, PATIENT, claim())
        assert refund.status == "PENDING"
        assert refund.source == "PATIENT_SUBMITTED"
        assert Decimal(refund.amount) == Decimal("1800")

    async def test_someone_elses_payment_looks_like_it_does_not_exist(self, db):
        await paid(db, user="somebody-else")
        await refused(db, 404)

    async def test_an_unsettled_payment_cannot_be_claimed(self, db):
        await paid(db, status="PENDING")
        await refused(db, 409)

    async def test_the_window_closes_after_thirty_days(self, db):
        await paid(db, days_ago=31)
        await refused(db, 409)

    async def test_the_window_counts_from_the_visit_not_the_payment(self, db):
        await paid(db, days_ago=60)
        await db.session.create(data={
            "id": "sess-1", "date": datetime.now(timezone.utc) - timedelta(days=5), "time": "10:00",
        })
        refund = await file_patient_claim(db, PATIENT, claim())
        assert refund.status == "PENDING"

    async def test_the_visit_can_be_claimed_through_its_last_day_but_not_after(self, db):
        await paid(db, days_ago=60)
        visit = await db.session.create(data={
            "id": "sess-1", "date": datetime.combine(nepal_today() - timedelta(days=30), time()),
            "time": "10:00",
        })
        await file_patient_claim(db, PATIENT, claim())
        db.refund.rows.clear()
        visit.date = datetime.combine(nepal_today() - timedelta(days=31), time())
        await refused(db, 409)

    async def test_the_admin_setting_changes_the_window(self, db):
        await db.setting.create(data={
            "key": "refund-policy", "jsonValue": json.dumps({"claimWindowDays": 7}),
        })
        await paid(db, days_ago=8)
        await refused(db, 409)

    async def test_one_open_case_per_payment(self, db):
        await paid(db)
        await file_patient_claim(db, PATIENT, claim())
        await refused(db, 409)


class TestWhatIsClaimed:
    async def test_a_wrong_amount_refunds_only_the_difference(self, db):
        await paid(db)
        refund = await file_patient_claim(
            db, PATIENT, claim(reason="WRONG_AMOUNT", expectedAmount=1500)
        )
        assert Decimal(refund.amount) == Decimal("300")

    async def test_a_wrong_amount_needs_a_lower_figure(self, db):
        await paid(db)
        await refused(db, 400, reason="WRONG_AMOUNT")
        await refused(db, 400, reason="WRONG_AMOUNT", expectedAmount=1800)

    async def test_something_else_needs_an_explanation(self, db):
        await paid(db)
        await refused(db, 400, reason="OTHER", note="   ")

    async def test_a_screenshot_must_be_one_we_stored(self, db):
        await paid(db)
        await refused(db, 400, evidenceUrl="https://example.com/a.png")


class TestWhereItGoes:
    async def test_every_wallet_needs_a_number_and_a_name(self, db):
        await paid(db)
        await refused(db, 400, walletMobile=None)
        await refused(db, 400, accountHolder="  ")

    async def test_a_bank_is_no_longer_offered(self, db):
        await paid(db)
        await refused(db, 400, refundMethod="BANK")

    async def test_fonepay_is_accepted(self, db):
        await paid(db)
        refund = await file_patient_claim(db, PATIENT, claim(refundMethod="FONEPAY"))
        assert refund.refundMethod == "FONEPAY"
        assert refund.refundWalletMobile == "9812345678"
        assert refund.refundAccountName == "A Patient"

    async def test_no_provider_is_called_while_refunds_are_paid_by_hand(self, db, monkeypatch):
        monkeypatch.setattr(settings, "khalti_secret_key", "test_secret_key_abc")
        monkeypatch.setattr(settings, "khalti_env", "test")
        payment = await paid(db, method="KHALTI")
        refund = await file_patient_claim(db, PATIENT, claim(refundMethod="KHALTI"))

        async def must_not_run(*_args, **_kwargs):
            raise AssertionError("the gateway was asked to refund the wrong destination")

        monkeypatch.setattr(type(get_gateway(payment.method)), "refund", must_not_run)
        result = await execute_refund(db, refund.id)
        assert result["manual"] is True
        assert result["status"] == "PROCESSING"
