import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.payments.gateway import GatewayVerification

from .conftest import MOCK_PAYMENT, MOCK_SESSION

PAYMENT_CREATE_DATA = {
    "amount": 1000.0,
    "method": "CASH",
}

BOOKING_PROCESS_DATA = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "Test Address",
    "fee": 1500.0,
    "currency": "NPR",
    "paymentMethod": "CASH",
    "platformFee": 75.0,
}

ESEWA_BOOKING_DATA = {
    **BOOKING_PROCESS_DATA,
    "paymentMethod": "esewa",
}


class TestProcessBooking:
    def test_process_conflict_returns_409(self, patient_client, mock_db):
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 1

        response = patient_client.post(
            "/api/v1/payments/process", json=BOOKING_PROCESS_DATA
        )

        assert response.status_code == 409
        assert "booked" in response.json()["detail"].lower()
        mock_db.session.create.assert_not_awaited()


class TestCreatePayment:
    def test_create_payment(self, admin_client, mock_db):
        mock_db.payment.create.return_value = MOCK_PAYMENT

        response = admin_client.post("/api/v1/payments", json=PAYMENT_CREATE_DATA)

        assert response.status_code == 201
        assert response.json()["id"] == "payment-1"
        assert response.json()["amount"] == 1000.0
        created = mock_db.payment.create.await_args.kwargs["data"]
        assert created["status"] == "PENDING"

    def test_a_patient_cannot_create_payment_rows(self, patient_client, mock_db):
        # A patient-made "cash" row on their own booking became revenue when
        # the visit completed. Patients pay through /payments/process only.
        response = patient_client.post("/api/v1/payments", json=PAYMENT_CREATE_DATA)

        assert response.status_code == 403
        mock_db.payment.create.assert_not_awaited()


class TestListPayments:
    def test_list_as_patient(self, patient_client, mock_db):
        mock_db.payment.find_many.return_value = [MOCK_PAYMENT]
        mock_db.payment.count.return_value = 1

        response = patient_client.get("/api/v1/payments")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["payments"][0]["id"] == "payment-1"

    def test_list_as_admin(self, admin_client, mock_db):
        mock_db.payment.find_many.return_value = [MOCK_PAYMENT]
        mock_db.payment.count.return_value = 1

        response = admin_client.get("/api/v1/payments")

        assert response.status_code == 200
        assert response.json()["total"] == 1

    def test_list_empty(self, patient_client, mock_db):
        mock_db.payment.find_many.return_value = []
        mock_db.payment.count.return_value = 0

        response = patient_client.get("/api/v1/payments")

        assert response.status_code == 200
        assert response.json()["total"] == 0


class TestGetPayment:
    def test_get_by_id(self, patient_client, mock_db):
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT

        response = patient_client.get("/api/v1/payments/payment-1")

        assert response.status_code == 200
        assert response.json()["id"] == "payment-1"

    def test_get_not_found(self, patient_client, mock_db):
        mock_db.payment.find_unique.return_value = None

        response = patient_client.get("/api/v1/payments/unknown")

        assert response.status_code == 404


class TestUpdatePaymentStatus:
    def test_update_status_by_admin(self, admin_client, mock_db):
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        mock_db.payment.update.return_value = MOCK_PAYMENT

        response = admin_client.put(
            "/api/v1/payments/payment-1/status?new_status=COMPLETED"
        )

        assert response.status_code == 200
        assert response.json()["id"] == "payment-1"

    def test_update_status_by_non_admin_forbidden(self, patient_client):
        response = patient_client.put(
            "/api/v1/payments/payment-1/status?new_status=COMPLETED"
        )

        assert response.status_code == 403

    def test_update_status_not_found(self, admin_client, mock_db):
        mock_db.payment.find_unique.return_value = None

        response = admin_client.put(
            "/api/v1/payments/unknown/status?new_status=COMPLETED"
        )

        assert response.status_code == 404


# ─── eSewa signature (pure, no DB/network) ──────────────────────────────────


class TestEsewaSignature:
    def test_sign_and_verify(self):
        from app.services.payments.esewa import _sign, _verify_response_signature
        from app import settings

        amount, txn_uuid, product_code, secret = (
            1000,
            "txn-abc-123",
            settings.esewa_product_code or "EPAYTEST",
            settings.esewa_secret_key or "8gBm/:&EnhH.1/q",
        )

        sig = _sign(amount, txn_uuid, product_code, secret)
        assert isinstance(sig, str) and len(sig) > 10

        # A valid response should have signed_field_names + matching signature.
        fields = "total_amount,transaction_uuid,product_code,status,signed_field_names"
        data = {
            "total_amount": str(amount),
            "transaction_uuid": txn_uuid,
            "product_code": product_code,
            "status": "COMPLETE",
            "signed_field_names": fields,
        }
        # Re-compute the signature using the canonical callback ordering.
        import base64, hashlib, hmac

        message = ",".join(f"{f}={data.get(f, '')}" for f in fields.split(","))
        data["signature"] = base64.b64encode(
            hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
        ).decode()
        assert _verify_response_signature(data, secret)

    def test_verify_rejects_bad_signature(self):
        from app.services.payments.esewa import _verify_response_signature

        data = {
            "total_amount": "1000",
            "transaction_uuid": "x",
            "product_code": "EPAYTEST",
            "status": "COMPLETE",
            "signed_field_names": "total_amount,transaction_uuid,product_code,status,signed_field_names",
            "signature": "AAAA",
        }
        assert not _verify_response_signature(data, "wrong-secret")


# ─── process_booking with eSewa returns PENDING + initiation ────────────────


class TestProcessBookingEsewa:
    @patch("app.services.payments.esewa.httpx")
    def test_process_esewa_returns_pending_initiation(
        self, mock_httpx, patient_client, mock_db, monkeypatch
    ):
        from app import settings
        from app.routers import payments as payments_router

        monkeypatch.setattr(settings, "esewa_secret_key", "8gBm/:&EnhH.1/q")
        monkeypatch.setattr(settings, "esewa_product_code", "EPAYTEST")
        monkeypatch.setattr(settings, "esewa_env", "uat")
        monkeypatch.setattr(settings, "esewa_success_url", "http://localhost:3000/api/webhooks/payments/esewa")
        monkeypatch.setattr(settings, "esewa_failure_url", "http://localhost:3000/api/webhooks/payments/esewa?status=failed")

        # Stub create_session to return an enrichment-shaped dict (as the real
        # service does).
        enriched_session = {
            "id": "session-1",
            "therapistId": "therapist-1",
            "therapistName": "Dr. Therapist",
            "patientId": "patient-1",
            "patientPhone": "9800000001",
            "familyMemberId": None,
            "familyMemberName": None,
            "date": MOCK_SESSION.date,
            "time": "10:00",
            "type": "HOME_VISIT",
            "status": "SCHEDULED",
            "address": "Test Address",
            "fee": 1500.0,
            "notes": None,
            "createdAt": MOCK_SESSION.createdAt,
            "updatedAt": MOCK_SESSION.updatedAt,
        }
        mock_create_session = AsyncMock(return_value=enriched_session)
        monkeypatch.setattr(payments_router, "create_session", mock_create_session)

        payment_obj = SimpleNamespace(
            id="pymt-esewa-1",
            userId="patient-1",
            amount=1575.0,
            status="PENDING",
            method="ESEWA",
            sessionId="session-1",
            currency="NPR",
            platformFee=75.0,
            paymentType="nepal",
            transactionRef=None,
            cardLast4=None,
            walletMobile=None,
            billingCountry=None,
            createdAt=MOCK_PAYMENT.createdAt,
            updatedAt=MOCK_PAYMENT.updatedAt,
        )
        mock_db.payment.create.return_value = payment_obj
        # Gateway.initiate may call payment.update to store refs; mock that.
        mock_db.payment.update.return_value = payment_obj
        # Router re-reads the payment after initiate to reflect stored refs.
        mock_db.payment.find_unique.return_value = payment_obj

        response = patient_client.post(
            "/api/v1/payments/process", json=ESEWA_BOOKING_DATA
        )

        assert response.status_code == 201
        body = response.json()
        assert body["payment"]["status"] == "PENDING"
        init = body.get("initiation")
        assert init is not None
        assert init["type"] == "form"
        assert "esewa" in (init["url"] or "").lower()
        assert init["formFields"] is not None


# ─── confirm endpoint ────────────────────────────────────────────────────────


class TestGatewaySelection:
    def test_gateway_methods(self):
        from app.services.payments import GATEWAY_METHODS, is_gateway_method

        assert "esewa" in GATEWAY_METHODS
        assert "khalti" in GATEWAY_METHODS
        assert is_gateway_method("esewa")
        assert is_gateway_method("khalti")
        assert is_gateway_method("ESEWA")
        # Not implemented yet — never a gateway, never payable.
        assert not is_gateway_method("connectips")
        assert not is_gateway_method("cash")
        # Fonepay has a registry slot but refuses until onboarding.
        assert is_gateway_method("fonepay")

    def test_imepay_aliases_to_khalti(self):
        from app.services.payments import is_gateway_method, normalize_method

        assert normalize_method("imepay") == "khalti"
        assert normalize_method("ImePay") == "khalti"
        assert is_gateway_method("imepay")

    def test_methods_without_a_rail_are_refused_not_settled(self):
        # "card" and "connectips" used to resolve to the manual gateway, whose
        # verify says COMPLETED: bookings were confirmed with nothing charged.
        from app.services.payments import get_gateway, is_payable_method

        for method in ("connectips", "card", "paypal", "googlepay", "applepay", "bogus"):
            assert get_gateway(method).name == "unsupported", method
            assert not is_payable_method(method), method
        assert get_gateway("cash").name == "manual"
        assert is_payable_method("cash")

    def test_unconfigured_gateways_are_not_payable(self, monkeypatch):
        from app import settings
        from app.services.payments import is_payable_method

        monkeypatch.setattr(settings, "khalti_secret_key", "")
        assert not is_payable_method("khalti")
        assert not is_payable_method("fonepay")
        assert not is_payable_method("stripe")


class TestConfirmPayment:
    def test_a_patient_cannot_confirm_their_own_cash(self, patient_client, mock_db):
        """Cash is settled by the visit being completed, not by the payer."""
        cash_payment = SimpleNamespace(
            id="pymt-cash-1",
            userId="patient-1",
            amount=1500.0,
            status="PENDING",
            method="CASH",
            sessionId=None,
            currency="NPR",
            platformFee=75.0,
            paymentType=None,
            transactionRef=None,
            cardLast4=None,
            walletMobile=None,
            billingCountry=None,
            createdAt=MOCK_PAYMENT.createdAt,
            updatedAt=MOCK_PAYMENT.updatedAt,
        )
        mock_db.payment.find_unique.return_value = cash_payment
        mock_db.payment.update.return_value = cash_payment

        response = patient_client.post(
            "/api/v1/payments/pymt-cash-1/confirm",
            json={"params": {}},
        )

        assert response.status_code == 409
        mock_db.payment.update.assert_not_awaited()

    def test_confirm_gateway_not_found(self, patient_client, mock_db):
        mock_db.payment.find_unique.return_value = None
        response = patient_client.post(
            "/api/v1/payments/unknown/confirm",
            json={"params": {}},
        )
        assert response.status_code == 404

    def test_confirm_wrong_owner(self, patient_client, mock_db):
        other_payment = SimpleNamespace(id="pymt-other", userId="someone-else", status="PENDING", method="ESEWA")
        mock_db.payment.find_unique.return_value = other_payment

        response = patient_client.post(
            "/api/v1/payments/pymt-other/confirm",
            json={"params": {}},
        )
        assert response.status_code == 404


# ─── confirm: the success path ───────────────────────────────────────────────


class TestConfirmPromotesTheHold:
    """The one moment a gateway booking becomes a real booking.

    A gateway session is created as PENDING_HOLD and the slot is deliberately
    left unlocked until the money settles; `confirm` is what lifts it to
    SCHEDULED. Every existing confirm test covers a path that returns early —
    already completed, not found, wrong owner — so the only branch that
    actually matters had no coverage at all, and it raised `NameError` on
    `background_tasks` (the promote helper takes it; `confirm_payment` never
    declared it).

    The consequence is the worst shape a payment bug can take: the money is
    taken and marked COMPLETED, the patient sees a 500, and the hold is left
    to be swept to CANCELLED twenty minutes later. Paid, and no booking.
    """

    @staticmethod
    def _pending_gateway_payment(**over):
        base = dict(
            id="pymt-hold-1",
            userId="patient-1",
            amount=1575.0,
            status="PENDING",
            method="ESEWA",
            sessionId="sess-hold-1",
            currency="NPR",
            platformFee=75.0,
            paymentType=None,
            transactionRef=None,
            cardLast4=None,
            walletMobile=None,
            billingCountry=None,
            createdAt=MOCK_PAYMENT.createdAt,
            updatedAt=MOCK_PAYMENT.updatedAt,
        )
        base.update(over)
        return SimpleNamespace(**base)

    @staticmethod
    def _held_session(status="PENDING_HOLD"):
        return SimpleNamespace(
            id="sess-hold-1",
            therapistId="therapist-1",
            patientId="patient-1",
            date=MOCK_SESSION.date,
            time="10:00",
            status=status,
            type="HOME_VISIT",
            address="Test Address",
            fee=1500.0,
            notes=None,
            familyMemberId=None,
            createdAt=MOCK_SESSION.createdAt,
            updatedAt=MOCK_SESSION.updatedAt,
            therapist=None,
            patient=None,
            review=None,
        )

    def _arrange(self, mock_db, *, slot_taken=False):
        pending = self._pending_gateway_payment()
        settled = self._pending_gateway_payment(status="COMPLETED", transactionRef="TXN1")
        mock_db.payment.find_unique.return_value = pending
        mock_db.payment.update.return_value = settled
        mock_db.session.find_unique.return_value = self._held_session()
        mock_db.session.update.return_value = self._held_session(status="SCHEDULED")
        # is_slot_booked counts rows; 0 means the slot is still free.
        mock_db.session.count.return_value = 1 if slot_taken else 0
        mock_db.session.find_many.return_value = []
        return settled

    def test_a_settled_payment_promotes_the_hold_to_scheduled(
        self, patient_client, mock_db
    ):
        self._arrange(mock_db)

        with patch(
            "app.routers.payments.get_gateway"
        ) as get_gw:
            gw = MagicMock()
            gw.verify = AsyncMock(
                return_value=GatewayVerification("COMPLETED", ref="TXN1")
            )
            get_gw.return_value = gw

            response = patient_client.post(
                "/api/v1/payments/pymt-hold-1/confirm",
                json={"params": {"data": "signed-callback"}},
            )

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "COMPLETED"

        promoted = [
            c for c in mock_db.session.update.call_args_list
            if c.kwargs.get("data", {}).get("status") == "SCHEDULED"
        ]
        assert promoted, (
            "the hold must become a real booking — the slot was never locked "
            "while the payment was pending"
        )

    def test_a_slot_taken_during_the_hold_cancels_and_flags_a_refund(
        self, patient_client, mock_db
    ):
        self._arrange(mock_db, slot_taken=True)

        with patch("app.routers.payments.get_gateway") as get_gw:
            gw = MagicMock()
            gw.verify = AsyncMock(
                return_value=GatewayVerification("COMPLETED", ref="TXN1")
            )
            get_gw.return_value = gw

            response = patient_client.post(
                "/api/v1/payments/pymt-hold-1/confirm",
                json={"params": {"data": "signed-callback"}},
            )

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "CONFLICT"

        cancelled = [
            c for c in mock_db.session.update.call_args_list
            if c.kwargs.get("data", {}).get("status") == "CANCELLED"
        ]
        assert cancelled, "the losing hold must not stay open"

        refund_flags = [
            c for c in mock_db.adminnotification.create.call_args_list
            if c.kwargs.get("data", {}).get("category") == "refund"
        ]
        assert refund_flags, "somebody paid for a slot they did not get"

        refund_cases = [
            c for c in mock_db.refund.create.call_args_list
            if c.kwargs.get("data", {}).get("paymentId") == "pymt-hold-1"
        ]
        assert refund_cases, "the admin notice promised a refund case — one must exist"

    def test_a_failed_verification_leaves_the_hold_alone(
        self, patient_client, mock_db
    ):
        self._arrange(mock_db)
        mock_db.payment.update.return_value = self._pending_gateway_payment(
            status="FAILED"
        )

        with patch("app.routers.payments.get_gateway") as get_gw:
            gw = MagicMock()
            gw.verify = AsyncMock(
                return_value=GatewayVerification("FAILED", detail="nope")
            )
            get_gw.return_value = gw

            response = patient_client.post(
                "/api/v1/payments/pymt-hold-1/confirm",
                json={"params": {"data": "bad"}},
            )

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "FAILED"
        promoted = [
            c for c in mock_db.session.update.call_args_list
            if c.kwargs.get("data", {}).get("status") == "SCHEDULED"
        ]
        assert not promoted, "an unpaid booking must never become SCHEDULED"


class TestEsewaFormCarriesWhatItSigns:
    """eSewa rebuilds the signed message from the fields the form posts.

    `signed_field_names` is `total_amount,transaction_uuid,product_code`, and
    the signature is computed over exactly those. `total_amount` was signed but
    never put in the form, so eSewa had nothing to rebuild the message from and
    answered ES104 "Invalid payload signature" to every checkout. Confirmed
    against eSewa's UAT endpoint from a real device: the form posted, and that
    was the response.

    Nothing caught it because the existing test asserts the form *exists*, not
    that it carries its own signed fields.
    """

    def test_every_signed_field_is_posted(self, patient_client, mock_db):
        from app.services.payments.esewa import SIGNED_FIELD_NAMES

        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT

        with patch("app.config.settings.esewa_secret_key", "test-secret"):
            response = patient_client.post(
                "/api/v1/payments/process", json=ESEWA_BOOKING_DATA
            )

        assert response.status_code == 201, response.text
        fields = response.json()["initiation"]["formFields"]

        for name in SIGNED_FIELD_NAMES.split(","):
            assert name in fields, (
                f"'{name}' is signed but not posted — eSewa cannot rebuild the "
                f"message and rejects the payment with ES104"
            )

    def test_total_amount_matches_what_was_signed(self, patient_client, mock_db):
        import base64
        import hashlib
        import hmac

        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT

        secret = "test-secret"
        with patch("app.config.settings.esewa_secret_key", secret):
            response = patient_client.post(
                "/api/v1/payments/process", json=ESEWA_BOOKING_DATA
            )

        fields = response.json()["initiation"]["formFields"]
        message = ",".join(
            f"{name}={fields[name]}" for name in fields["signed_field_names"].split(",")
        )
        expected = base64.b64encode(
            hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
        ).decode()

        assert fields["signature"] == expected, (
            "the signature must verify against the posted fields, which is the "
            "exact check eSewa performs"
        )


class TestKhaltiVerifyBindsPayment:
    """A completed pidx must not settle a *different* payment, and the settled
    amount must match the payment's amount (Khalti reports paisa)."""

    def _payment(self, amount=1500.0, ref="pidx-abc"):
        return SimpleNamespace(id="payment-1", amount=amount, transactionRef=ref)

    def _resp(self, payload):
        return SimpleNamespace(status_code=200, content=b"ok", json=lambda: payload)

    def _verify(self, payment, params, payload):
        from app.services.payments.khalti import KhaltiGateway

        client = SimpleNamespace(post=AsyncMock(return_value=self._resp(payload)))
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=client)
        ctx.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.services.payments.khalti.settings.khalti_secret_key", "test-key"
        ), patch(
            "app.services.payments.khalti.httpx.AsyncClient", return_value=ctx
        ):
            return asyncio.run(KhaltiGateway().verify(MagicMock(), payment, params))

    def test_a_foreign_pidx_cannot_settle_this_payment(self):
        from app.services.payments.gateway import FAILED

        result = self._verify(
            self._payment(),
            {"pidx": "pidx-of-a-cheap-payment"},
            {"status": "Completed", "total_amount": 150000, "transaction_id": "t1"},
        )
        assert result.status == FAILED
        assert "pidx" in (result.detail or "")

    def test_a_smaller_amount_cannot_confirm_a_larger_payment(self):
        from app.services.payments.gateway import FAILED

        result = self._verify(
            self._payment(amount=1500.0),
            {"pidx": "pidx-abc"},
            {"status": "Completed", "total_amount": 100, "transaction_id": "t1"},
        )
        assert result.status == FAILED

    def test_a_matching_amount_completes(self):
        from app.services.payments.gateway import COMPLETED

        result = self._verify(
            self._payment(amount=1500.0),
            {"pidx": "pidx-abc"},
            {"status": "Completed", "total_amount": 150000, "transaction_id": "t1"},
        )
        assert result.status == COMPLETED
        assert result.ref == "t1"

    def test_a_missing_amount_is_rejected(self):
        from app.services.payments.gateway import FAILED

        result = self._verify(
            self._payment(amount=1500.0),
            {"pidx": "pidx-abc"},
            {"status": "Completed", "transaction_id": "t1"},
        )
        assert result.status == FAILED
