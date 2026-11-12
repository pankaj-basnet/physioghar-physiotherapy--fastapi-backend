"""Admins paying refunds by hand: who pays, what they record, what follows."""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException

from app.services.payments.reconciliation import flag_overdue_refunds
from app.services.payments.refunds import (
    RefundError,
    claim_payout,
    execute_refund,
    mark_refund_completed,
    mark_refund_failed,
    release_payout,
)
from app.services.payments.revenue import fully_refunded_sessions, net_amount
from app.services.refund import claim_windows, next_action, patient_case_view, set_payout_details
from app.services.refund_policy import (
    get_refund_policy,
    is_late_patient_cancellation,
    late_cancellation_amount,
)
from app.services.session_lifecycle import open_refund_cases_for_paid_session

from .payment_fakes import FakeDB

ADMIN = "admin-1"
OTHER_ADMIN = "admin-2"
PATIENT = "patient-1"


@pytest.fixture
def db():
    return FakeDB()


async def payment(db, *, amount="1050", fee="50", refunded="0", status="COMPLETED", pid="pay1"):
    return await db.payment.create(data={
        "id": pid, "userId": PATIENT, "amount": Decimal(amount), "platformFee": Decimal(fee),
        "amountRefunded": Decimal(refunded), "method": "ESEWA", "status": status,
        "sessionId": "sess-1", "paidAt": datetime.now(timezone.utc),
    })


async def case(db, *, amount="1050", wallet=True, status="PENDING", pid="pay1", cid="case1"):
    details = (
        {"refundMethod": "KHALTI", "refundWalletMobile": "9812345678",
         "refundAccountName": "A Patient"}
        if wallet
        else {"refundMethod": None, "refundWalletMobile": None, "refundAccountName": None}
    )
    return await db.refund.create(data={
        "id": cid, "patientId": PATIENT, "bookingId": "sess-1", "paymentId": pid,
        "amount": Decimal(amount), "reason": "CANCELLATION", "status": status,
        "refundBankName": None, "refundAccountNumber": None, **details,
    })


async def processing(db, **kwargs):
    await payment(db)
    refund = await case(db, **kwargs)
    await execute_refund(db, refund.id, actor_id=ADMIN)
    return refund


async def record(db, cid="case1", actor=ADMIN, **overrides):
    return await mark_refund_completed(db, cid, **{
        "actor_id": actor, "provider_refund_id": "REF-1", "paid_via": "KHALTI",
        "payee_name_confirmed": True, **overrides,
    })


class TestApprovedRefundWaitsForAnAdmin:
    async def test_it_queues_without_calling_any_provider(self, db):
        refund = await processing(db)
        assert db.refund.rows[refund.id].status == "PROCESSING"
        assert db.payment.rows["pay1"].status == "REFUND_PENDING"
        assert next_action(db.refund.rows[refund.id]) == "SEND_PAYOUT"

    async def test_the_destination_is_kept_on_the_payout(self, db):
        await processing(db)
        txn = next(iter(db.refundtransaction.rows.values()))
        assert (txn.destinationMethod, txn.destinationMobile, txn.destinationName) == (
            "KHALTI", "9812345678", "A Patient",
        )

    async def test_it_cannot_start_without_a_wallet(self, db):
        await payment(db)
        refund = await case(db, wallet=False)
        with pytest.raises(RefundError):
            await execute_refund(db, refund.id)
        assert db.payment.rows["pay1"].status == "COMPLETED"
        assert not db.refundtransaction.rows


class TestPatientSuppliesDetails:
    async def test_an_approved_case_asks_the_patient(self, db):
        await payment(db)
        refund = await case(db, wallet=False, status="APPROVED")
        assert next_action(refund) == "COLLECT_DETAILS"
        assert patient_case_view(refund)["needsPayoutDetails"] is True

    async def test_the_details_are_saved(self, db):
        await payment(db)
        await case(db, wallet=False, status="APPROVED")
        updated = await set_payout_details(db, "case1", {
            "refundMethod": "FONEPAY", "walletMobile": "9801234567", "accountHolder": "A Patient",
        }, patient_id=PATIENT)
        assert updated.refundMethod == "FONEPAY"
        assert (await execute_refund(db, "case1"))["status"] == "PROCESSING"

    @pytest.mark.parametrize("wallet,status,who,code", [
        (False, "APPROVED", "somebody-else", 404),
        (False, "PENDING", PATIENT, 409),
        (True, "APPROVED", PATIENT, 409),
    ])
    async def test_who_can_fill_them_in(self, db, wallet, status, who, code):
        await payment(db)
        await case(db, wallet=wallet, status=status)
        with pytest.raises(HTTPException) as err:
            await set_payout_details(db, "case1", {
                "refundMethod": "ESEWA", "walletMobile": "9801234567", "accountHolder": "A",
            }, patient_id=who)
        assert err.value.status_code == code


class TestOnlyOneAdminPays:
    async def test_a_second_admin_is_refused(self, db):
        await processing(db)
        await claim_payout(db, "case1", actor_id=ADMIN)
        with pytest.raises(RefundError):
            await claim_payout(db, "case1", actor_id=OTHER_ADMIN)

    async def test_claiming_twice_is_harmless(self, db):
        await processing(db)
        await claim_payout(db, "case1", actor_id=ADMIN)
        assert (await claim_payout(db, "case1", actor_id=ADMIN))["claimedBy"] == ADMIN

    async def test_it_can_be_recorded_only_by_whoever_claimed_it(self, db):
        await processing(db)
        with pytest.raises(RefundError):
            await record(db)
        await claim_payout(db, "case1", actor_id=ADMIN)
        with pytest.raises(RefundError):
            await record(db, actor=OTHER_ADMIN)

    async def test_a_released_payout_can_be_taken_by_someone_else(self, db):
        await processing(db)
        await claim_payout(db, "case1", actor_id=ADMIN)
        await release_payout(db, "case1")
        assert (await claim_payout(db, "case1", actor_id=OTHER_ADMIN))["claimedBy"] == OTHER_ADMIN


class TestRecordingThePayout:
    async def claimed(self, db):
        await processing(db)
        await claim_payout(db, "case1", actor_id=ADMIN)

    async def test_it_completes_every_record(self, db):
        await self.claimed(db)
        await record(db, proof_url="/api/v1/uploads/evidence/s/a.png", paid_on=date(2026, 11, 9))
        assert db.refund.rows["case1"].status == "COMPLETED"
        assert db.payment.rows["pay1"].status == "REFUNDED"
        assert db.payment.rows["pay1"].amountRefunded == Decimal("1050.00")
        txn = next(iter(db.refundtransaction.rows.values()))
        assert (txn.status, txn.providerRefundId, txn.paidVia) == ("COMPLETED", "REF-1", "KHALTI")
        assert txn.paidAt.date() == date(2026, 11, 9)

    async def test_the_patient_sees_the_reference(self, db):
        await self.claimed(db)
        await record(db)
        refund = db.refund.rows["case1"]
        refund.transactions = list(db.refundtransaction.rows.values())
        view = patient_case_view(refund)
        assert view["paymentReference"] == "REF-1" and view["paidVia"] == "KHALTI"
        assert "refundWalletMobile" not in view

    @pytest.mark.parametrize("overrides", [
        {"provider_refund_id": "  "},
        {"payee_name_confirmed": False},
        {"paid_via": "CHEQUE"},
        {"proof_url": "https://example.com/a.png"},
        {"paid_on": date(2099, 1, 1)},
        {"paid_via": "CASH", "admin_note": ""},
    ])
    async def test_incomplete_records_are_refused(self, db, overrides):
        await self.claimed(db)
        with pytest.raises(RefundError):
            await record(db, **overrides)
        assert db.refund.rows["case1"].status == "PROCESSING"

    async def test_cash_needs_a_note_instead_of_a_reference(self, db):
        await self.claimed(db)
        await record(db, paid_via="CASH", provider_refund_id=None, payee_name_confirmed=False,
                     admin_note="Handed to the patient at the clinic")
        assert db.refund.rows["case1"].status == "COMPLETED"

    async def test_a_reference_cannot_record_two_refunds(self, db):
        await self.claimed(db)
        await record(db)
        await payment(db, pid="pay2")
        await case(db, pid="pay2", cid="case2")
        await execute_refund(db, "case2", actor_id=ADMIN)
        await claim_payout(db, "case2", actor_id=ADMIN)
        with pytest.raises(RefundError):
            await record(db, cid="case2")
        assert db.refund.rows["case2"].status == "PROCESSING"

    async def test_it_cannot_be_recorded_twice(self, db):
        await self.claimed(db)
        await record(db)
        with pytest.raises(RefundError):
            await record(db)
        assert db.payment.rows["pay1"].amountRefunded == Decimal("1050.00")

    async def test_a_partial_refund_leaves_the_rest_held(self, db):
        await payment(db)
        await case(db, amount="400")
        await execute_refund(db, "case1", actor_id=ADMIN)
        await claim_payout(db, "case1", actor_id=ADMIN)
        await record(db)
        assert db.payment.rows["pay1"].status == "PARTIALLY_REFUNDED"

    async def test_a_full_refund_takes_the_referral_award_back(self, db):
        await self.claimed(db)
        award = await db.pointtransaction.create(data={
            "refType": "SESSION", "refId": "sess-1", "type": "REFERRAL_EARN",
            "status": "AVAILABLE", "userId": "referrer", "delta": 100,
        })
        await record(db)
        assert db.pointtransaction.rows[award.id].status == "REVERSED"


class TestCouldNotSend:
    async def claimed(self, db):
        await processing(db)
        await claim_payout(db, "case1", actor_id=ADMIN)

    async def test_the_payment_goes_back_and_it_can_be_retried(self, db):
        await self.claimed(db)
        await mark_refund_failed(db, "case1", actor_id=ADMIN, reason="Wallet is down")
        assert db.refund.rows["case1"].status == "FAILED"
        assert db.payment.rows["pay1"].status == "COMPLETED"
        assert next_action(db.refund.rows["case1"]) == "RETRY"
        assert (await execute_refund(db, "case1", actor_id=ADMIN))["status"] == "PROCESSING"

    async def test_wrong_details_ask_the_patient_again(self, db):
        await self.claimed(db)
        await mark_refund_failed(
            db, "case1", actor_id=ADMIN, reason="Number not found", details_wrong=True
        )
        refund = db.refund.rows["case1"]
        assert refund.refundWalletMobile is None
        assert next_action(refund) == "COLLECT_DETAILS"
        await set_payout_details(db, "case1", {
            "refundMethod": "ESEWA", "walletMobile": "9801234567", "accountHolder": "A Patient",
        }, patient_id=PATIENT)
        assert (await execute_refund(db, "case1"))["status"] == "PROCESSING"


class TestOverdueAlerts:
    async def test_each_late_payout_is_flagged_once(self, db):
        await processing(db)
        txn = next(iter(db.refundtransaction.rows.values()))
        txn.overdueAlertedAt = None
        txn.createdAt = datetime.now(timezone.utc) - timedelta(hours=49)
        assert await flag_overdue_refunds(db) == 1
        assert await flag_overdue_refunds(db) == 0
        assert len(db.adminnotification.rows) == 1

    async def test_a_recent_payout_is_left_alone(self, db):
        await processing(db)
        next(iter(db.refundtransaction.rows.values())).overdueAlertedAt = None
        assert await flag_overdue_refunds(db) == 0


class TestRefundPolicy:
    async def test_defaults_apply_until_an_admin_sets_it(self, db):
        assert await get_refund_policy(db) == {
            "claimWindowDays": 30, "lateCancelHours": 24, "lateCancelRefundPercent": 50,
        }

    async def test_a_partial_setting_keeps_the_other_defaults(self, db):
        await db.setting.create(data={
            "key": "refund-policy", "jsonValue": json.dumps({"lateCancelRefundPercent": 75}),
        })
        policy = await get_refund_policy(db)
        assert policy["lateCancelRefundPercent"] == 75 and policy["claimWindowDays"] == 30

    async def test_a_broken_setting_falls_back(self, db):
        await db.setting.create(data={"key": "refund-policy", "jsonValue": "not json"})
        assert (await get_refund_policy(db))["claimWindowDays"] == 30

    async def test_payments_say_whether_they_can_be_claimed(self, db):
        paid = await payment(db)
        windows = await claim_windows(db, [paid])
        assert windows["pay1"]["canClaimRefund"] is True
        await case(db)
        assert (await claim_windows(db, [paid]))["pay1"]["canClaimRefund"] is False


def visit(hours_ahead: float, by="PATIENT"):
    from app.clock import nepal_now

    start = nepal_now() + timedelta(hours=hours_ahead)
    day = datetime(start.year, start.month, start.day)
    return NS(date=day, time=start.strftime("%H:%M"), cancelledBy=by)


POLICY = {"claimWindowDays": 30, "lateCancelHours": 24, "lateCancelRefundPercent": 50}


class TestLateCancellation:
    def test_inside_the_cutoff_is_late(self):
        assert is_late_patient_cancellation(visit(5), POLICY) is True

    def test_well_ahead_is_not(self):
        assert is_late_patient_cancellation(visit(48), POLICY) is False

    @pytest.mark.parametrize("who", ["THERAPIST", "ADMIN", None])
    def test_only_a_patient_can_be_late(self, who):
        assert is_late_patient_cancellation(visit(1, by=who), POLICY) is False

    async def test_the_platform_fee_is_kept(self, db):
        paid = await payment(db)
        assert late_cancellation_amount(paid, POLICY) == Decimal("500.00")

    async def cancelled(self, db, hours, by="PATIENT"):
        await payment(db)
        v = visit(hours, by)
        await db.session.create(data={
            "id": "sess-1", "date": v.date, "time": v.time, "cancelledBy": by,
        })
        await open_refund_cases_for_paid_session(db, "sess-1", PATIENT)
        return next(iter(db.refund.rows.values()), None)

    async def test_a_late_cancellation_opens_a_reduced_case(self, db):
        refund = await self.cancelled(db, 5)
        assert refund.amount == Decimal("500.00")
        assert "Late cancellation" in refund.notes

    async def test_an_early_cancellation_opens_a_full_case(self, db):
        refund = await self.cancelled(db, 48)
        assert refund.amount == Decimal("1050")

    async def test_a_therapist_cancelling_late_refunds_in_full(self, db):
        refund = await self.cancelled(db, 1, by="THERAPIST")
        assert refund.amount == Decimal("1050")

    async def test_zero_percent_opens_no_case(self, db):
        await db.setting.create(data={
            "key": "refund-policy", "jsonValue": json.dumps({"lateCancelRefundPercent": 0}),
        })
        assert await self.cancelled(db, 5) is None


class TestWhatRefundsChange:
    def test_revenue_is_what_was_kept(self):
        assert net_amount(NS(amount=Decimal("1050"), amountRefunded=Decimal("400"))) == 650.0

    def test_a_refunded_duplicate_does_not_cost_the_visit(self):
        duplicate = NS(sessionId="s1", status="REFUNDED")
        real = NS(sessionId="s1", status="COMPLETED")
        assert fully_refunded_sessions([duplicate, real]) == set()

    def test_a_fully_refunded_visit_is_not_earned(self):
        assert fully_refunded_sessions([NS(sessionId="s1", status="REFUNDED")]) == {"s1"}
