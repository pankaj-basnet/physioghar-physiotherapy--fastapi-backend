"""Payment gateway core: state machine, callbacks, retries, refunds, reconciliation.

Provider HTTP is always mocked -- no real transaction is ever attempted.
Rows live in a stateful fake (payment_fakes.FakeDB) so replays, races and
refund draw-downs are tested against real state rather than canned answers.
"""

import asyncio
import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import get_admin_user, get_current_user, get_db, settings
from app.services.payment_methods import is_method_enabled, merge_catalog
from app.services.payments import events as payment_events
from app.services.payments.gateway import (
    CANCELLED,
    COMPLETED,
    FAILED,
    PENDING,
    GatewayError,
    GatewayInitiation,
    GatewayVerification,
)
from app.services.payments.money import (
    format_amount,
    gateway_total,
    quantize,
    to_decimal,
    to_minor_units,
)
from app.services.payments.registry import get_gateway
from app.services.payments.state import InvalidTransition, can_transition, transition_payment

from .conftest import MOCK_ADMIN, MOCK_PATIENT, _test_app
from .payment_fakes import FakeDB, UniqueViolationError

ESEWA_SECRET = "8gBm/:&EnhH.1/q"
FUTURE = datetime(2099, 7, 1, 10, 0)


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def gateways_configured(monkeypatch):
    monkeypatch.setattr(settings, "esewa_secret_key", ESEWA_SECRET)
    monkeypatch.setattr(settings, "esewa_product_code", "EPAYTEST")
    monkeypatch.setattr(settings, "esewa_env", "uat")
    monkeypatch.setattr(settings, "khalti_secret_key", "test_secret_key_abc")
    monkeypatch.setattr(settings, "khalti_env", "test")


@pytest.fixture
def api(db, gateways_configured):
    _test_app.dependency_overrides[get_db] = lambda: db
    with patch("app.routers.payments.notify_session_booked", new=AsyncMock()), patch(
        "app.routers.payments.notify_payment_received", new=AsyncMock()
    ), TestClient(_test_app) as client:
        yield client
    _test_app.dependency_overrides.clear()


def as_patient(user=MOCK_PATIENT):
    _test_app.dependency_overrides[get_current_user] = lambda: user


def as_admin():
    _test_app.dependency_overrides[get_current_user] = lambda: MOCK_ADMIN
    _test_app.dependency_overrides[get_admin_user] = lambda: MOCK_ADMIN


async def make_hold(db, *, status="PENDING_HOLD", session_id="sess-1"):
    return await db.session.create(data={
        "id": session_id, "therapistId": "therapist-1", "patientId": "patient-1",
        "date": FUTURE, "time": "10:00", "status": status,
    })


async def make_payment(db, *, method="ESEWA", status=PENDING, amount="1575",
                       session_id="sess-1", payment_id="pay1", **extra):
    return await db.payment.create(data={
        "id": payment_id, "userId": "patient-1", "amount": Decimal(amount),
        "method": method, "status": status, "sessionId": session_id,
        "provider": get_gateway(method).name, **extra,
    })


async def make_attempt(db, payment, *, provider="esewa", n=1, provider_ref=None):
    ref = payment.id if n == 1 else f"{payment.id}-{n}"
    return await db.paymentattempt.create(data={
        "paymentId": payment.id, "attemptNo": n, "provider": provider,
        "requestRef": ref, "providerRef": provider_ref or ref,
    })


def esewa_signed_callback(data: dict, secret=ESEWA_SECRET):
    """Sign arbitrary callback fields, with whatever signed_field_names says."""
    data = dict(data)
    names = [n.strip() for n in (data.get("signed_field_names") or "").split(",") if n.strip()]
    message = ",".join(f"{n}={data.get(n, '')}" for n in names)
    data["signature"] = base64.b64encode(
        hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    ).decode()
    return {"data": base64.b64encode(json.dumps(data).encode()).decode()}


def esewa_callback(uuid, amount="1575.0", status="COMPLETE", code="000AXYZ", secret=ESEWA_SECRET):
    data = {
        "transaction_code": code, "status": status, "total_amount": amount,
        "transaction_uuid": uuid, "product_code": "EPAYTEST",
        "signed_field_names": "transaction_code,status,total_amount,transaction_uuid,product_code,signed_field_names",
    }
    return esewa_signed_callback(data, secret)


class FakeHttp:
    """Stands in for httpx.AsyncClient. `responses` are returned in order; an
    exception instance is raised instead."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _next(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body, request=httpx.Request(method, url))

    async def get(self, url, **kwargs):
        return await self._next("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self._next("POST", url, **kwargs)


def esewa_http(*responses):
    return patch("app.services.payments.esewa.httpx.AsyncClient", FakeHttp(*responses))


def khalti_http(*responses):
    fake = FakeHttp(*responses)
    return patch("app.services.payments.khalti.httpx.AsyncClient", fake), fake


# ── money ───────────────────────────────────────────────────────────────────


class TestMoney:
    def test_floats_become_exact_decimals(self):
        assert to_decimal(1575.0) == Decimal("1575.0")
        assert to_decimal("1,575.50") == Decimal("1575.50")  # eSewa formats thousands

    def test_garbage_is_refused(self):
        for bad in (None, "", "abc", "NaN", "Infinity", True):
            with pytest.raises(ValueError):
                to_decimal(bad)

    def test_npr_gateway_totals_are_whole_rupees_rounded_half_up(self):
        assert gateway_total(Decimal("1574.50")) == Decimal("1575")
        assert gateway_total(Decimal("1574.49")) == Decimal("1574")
        assert quantize("10.005") == Decimal("10.01")

    def test_minor_units_refuse_fractions(self):
        assert to_minor_units(Decimal("1575")) == 157500
        assert to_minor_units(1575.0) == 157500
        with pytest.raises(ValueError):
            to_minor_units(Decimal("10.001"))

    def test_form_amounts(self):
        assert format_amount(Decimal("1575.00")) == "1575"
        assert format_amount(Decimal("1575.5")) == "1575.50"


# ── state machine ───────────────────────────────────────────────────────────


class TestStateMachine:
    @pytest.mark.parametrize("src,dst,source", [
        (PENDING, COMPLETED, "callback"),
        (PENDING, FAILED, "callback"),
        (PENDING, CANCELLED, "session"),
        (FAILED, COMPLETED, "reconcile"),       # late settlement, provider-verified
        (CANCELLED, COMPLETED, "callback"),
        (COMPLETED, "REFUND_PENDING", "refund"),
        ("REFUND_PENDING", "PARTIALLY_REFUNDED", "refund"),
        ("REFUND_PENDING", COMPLETED, "refund"),  # refund failed
        (COMPLETED, "REFUNDED", "admin"),         # refunded in a merchant panel
    ])
    def test_allowed(self, src, dst, source):
        assert can_transition(src, dst, source)

    @pytest.mark.parametrize("src,dst,source", [
        (COMPLETED, FAILED, "callback"),          # out-of-order failure after success
        (COMPLETED, PENDING, "admin"),
        (COMPLETED, CANCELLED, "admin"),          # money must be refunded, not cancelled
        ("REFUNDED", COMPLETED, "admin"),
        (CANCELLED, COMPLETED, "session"),        # only the provider can say it paid
        (FAILED, COMPLETED, "session"),
        (COMPLETED, "REFUNDED", "callback"),
        (PENDING, "REFUNDED", "admin"),
    ])
    def test_forbidden(self, src, dst, source):
        assert not can_transition(src, dst, source)

    async def test_transition_is_audited(self, db):
        payment = await make_payment(db)
        updated, changed = await transition_payment(db, payment, COMPLETED, source="callback")
        assert changed and updated.status == COMPLETED and updated.paidAt is not None
        assert db.statuses("pay1") == [(PENDING, COMPLETED, "callback")]

    async def test_a_lost_race_changes_nothing_and_is_not_audited(self, db):
        stale = await make_payment(db)
        snapshot = SimpleNamespace(**vars(stale))
        await transition_payment(db, stale, FAILED, source="callback")
        # The second writer still holds the PENDING copy it read earlier.
        current, changed = await transition_payment(db, snapshot, COMPLETED, source="callback")
        assert not changed
        assert current.status == FAILED
        assert db.statuses("pay1") == [(PENDING, FAILED, "callback")]

    async def test_invalid_edge_raises(self, db):
        payment = await make_payment(db, status=COMPLETED)
        with pytest.raises(InvalidTransition):
            await transition_payment(db, payment, PENDING, source="admin")


# ── eSewa ───────────────────────────────────────────────────────────────────


class TestEsewa:
    async def test_signed_callback_confirmed_by_the_status_api_completes(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http((200, {"status": "COMPLETE", "ref_id": "REF9"})):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1"))
        assert result.status == COMPLETED
        assert result.ref == "000AXYZ"

    async def test_thousands_separator_in_the_amount_is_understood(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http((200, {"status": "COMPLETE"})):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1", amount="1,575.0"))
        assert result.status == COMPLETED

    async def test_wrong_amount_fails(self, db, gateways_configured):
        payment = await make_payment(db)
        result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1", amount="15.0"))
        assert (result.status, result.detail) == (FAILED, "eSewa amount mismatch")

    async def test_a_callback_for_another_payment_fails(self, db, gateways_configured):
        payment = await make_payment(db)
        result = await get_gateway("esewa").verify(db, payment, esewa_callback("someone-else"))
        assert result.status == FAILED

    async def test_a_forged_signature_fails(self, db, gateways_configured):
        payment = await make_payment(db)
        forged = esewa_callback("pay1", secret="not-the-merchant-secret")
        result = await get_gateway("esewa").verify(db, payment, forged)
        assert (result.status, result.detail) == (FAILED, "eSewa callback signature invalid")

    async def test_status_api_timeout_leaves_it_pending_not_completed(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http(httpx.ConnectTimeout("slow")):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1"))
        assert result.status == PENDING

    async def test_status_api_not_found_cancels(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http((200, {"status": "NOT_FOUND"})):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1"))
        assert result.status == CANCELLED

    async def test_a_signature_over_only_some_required_fields_is_rejected(self, db, gateways_configured):
        # The signed-field list is supplied by the callback. Signing only the
        # amount used to pass verification even without the uuid/product code.
        payment = await make_payment(db)
        params = esewa_signed_callback({
            "status": "COMPLETE", "total_amount": "1575.0",
            "transaction_uuid": "pay1", "product_code": "EPAYTEST",
            "signed_field_names": "status,total_amount",
        })
        result = await get_gateway("esewa").verify(db, payment, params)
        assert (result.status, result.detail) == (FAILED, "eSewa callback signature invalid")

    async def test_a_callback_for_another_merchant_code_is_rejected(self, db, gateways_configured):
        payment = await make_payment(db)
        params = esewa_signed_callback({
            "status": "COMPLETE", "total_amount": "1575.0",
            "transaction_uuid": "pay1", "product_code": "SOMEONE-ELSE",
            "signed_field_names": "status,total_amount,transaction_uuid,product_code",
        })
        result = await get_gateway("esewa").verify(db, payment, params)
        assert (result.status, result.detail) == (FAILED, "eSewa product code mismatch")

    async def test_unknown_callback_state_stays_pending_for_reconciliation(self, db, gateways_configured):
        payment = await make_payment(db)
        result = await get_gateway("esewa").verify(
            db, payment, esewa_callback("pay1", status="PROCESSING")
        )
        assert result.status == PENDING

    async def test_a_status_answer_for_another_uuid_does_not_complete(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http((200, {"status": "COMPLETE", "transaction_uuid": "pay2"})):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1"))
        assert (result.status, result.detail) == (PENDING, "eSewa status uuid mismatch")

    async def test_a_status_answer_for_another_amount_does_not_complete(self, db, gateways_configured):
        payment = await make_payment(db)
        with esewa_http((200, {"status": "COMPLETE", "total_amount": "1"})):
            result = await get_gateway("esewa").verify(db, payment, esewa_callback("pay1"))
        assert (result.status, result.detail) == (PENDING, "eSewa status amount mismatch")

    async def test_unconfigured_raises_config_error_not_name_error(self, db, monkeypatch):
        # GatewayConfigError used to be raised without being imported: a
        # missing key answered 500 NameError instead of 503.
        from app.services.payments.gateway import GatewayConfigError

        monkeypatch.setattr(settings, "esewa_secret_key", "")
        payment = await make_payment(db)
        with pytest.raises(GatewayConfigError):
            await get_gateway("esewa").initiate(db, payment, {})

    async def test_each_attempt_signs_its_own_transaction_uuid(self, db, gateways_configured):
        payment = await make_payment(db)
        init = await get_gateway("esewa").initiate(db, payment, {}, request_ref="pay1-2")
        assert init.form_fields["transaction_uuid"] == "pay1-2"
        assert init.form_fields["total_amount"] == "1575"


# ── Khalti ──────────────────────────────────────────────────────────────────


class TestKhalti:
    async def test_lookup_completed_with_matching_amount(self, db, gateways_configured):
        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((200, {"status": "Completed", "total_amount": 157500, "transaction_id": "T1"}))
        with ctx:
            result = await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})
        assert (result.status, result.ref, result.amount) == (COMPLETED, "T1", Decimal("1575"))

    async def test_timeout_is_a_gateway_error(self, db, gateways_configured):
        from app.services.payments.gateway import GatewayError

        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http(httpx.ReadTimeout("slow"))
        with ctx, pytest.raises(GatewayError):
            await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})

    async def test_provider_error_is_a_gateway_error(self, db, gateways_configured):
        from app.services.payments.gateway import GatewayError

        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((500, {"detail": "boom"}))
        with ctx, pytest.raises(GatewayError):
            await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})

    async def test_a_lookup_body_that_is_not_an_object_is_a_gateway_error(self, db, gateways_configured):
        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((200, "<html>maintenance</html>"))
        with ctx, pytest.raises(GatewayError):
            await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})

    async def test_a_completed_lookup_for_another_order_is_refused(self, db, gateways_configured):
        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((200, {
            "status": "Completed", "total_amount": 157500,
            "purchase_order_id": "pymt-someone-else", "transaction_id": "T1",
        }))
        with ctx:
            result = await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})
        assert (result.status, result.detail) == (
            FAILED, "Khalti order id does not match this payment"
        )

    async def test_fractional_paisa_is_not_rounded_into_a_match(self, db, gateways_configured):
        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((200, {
            "status": "Completed", "total_amount": 157500.5, "transaction_id": "T1",
        }))
        with ctx:
            result = await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})
        assert (result.status, result.detail) == (
            FAILED, "Khalti amount does not match the payment amount"
        )

    @pytest.mark.parametrize("status", ["Refunded", "Partially Refunded"])
    async def test_a_refunded_lookup_never_settles_a_booking(self, db, gateways_configured, status):
        # Khalti's docs name only Completed as success. A refund means the
        # money is gone (or partly gone); promoting a hold would book a visit
        # nobody paid for.
        payment = await make_payment(db, method="KHALTI", transactionRef="pidx-1")
        ctx, _ = khalti_http((200, {
            "status": status, "total_amount": 157500, "transaction_id": "T1",
        }))
        with ctx:
            result = await get_gateway("khalti").verify(db, payment, {"pidx": "pidx-1"})
        assert (result.status, result.detail) == (CANCELLED, f"Khalti status: {status}")

    async def test_full_refund_sends_no_amount_partial_sends_paisa(self, db, gateways_configured):
        payment = await make_payment(db, method="KHALTI", status=COMPLETED, providerTxnId="T1")
        ctx, fake = khalti_http((200, {"detail": "Transaction refund successful."}),
                                (200, {"detail": "Transaction refund successful."}))
        with ctx:
            full = await get_gateway("khalti").refund(payment, Decimal("1575"))
            partial = await get_gateway("khalti").refund(payment, Decimal("500"))
        assert full.status == partial.status == COMPLETED
        assert fake.calls[0][2]["json"] is None
        assert fake.calls[1][2]["json"] == {"amount": 50000}
        assert "/merchant-transaction/T1/refund/" in fake.calls[0][1]


# ── booking: POST /payments/process ─────────────────────────────────────────


def _fake_create_session(db):
    async def create(_db, data):
        row = await db.session.create(data={**data, "status": data.get("status", "SCHEDULED")})
        return {**vars(row), "therapistName": "", "patientName": "", "patientPhone": ""}
    return create


BOOKING = {
    "therapistId": "therapist-1", "date": "2099-07-01T10:00:00", "time": "10:00",
    "type": "HOME_VISIT", "address": "Baneshwor", "fee": 1500.0,
}


@pytest.fixture
def booking(db):
    with patch("app.routers.payments.create_session", new=_fake_create_session(db)), patch(
        "app.routers.payments.expire_stale_pending_holds", new=AsyncMock()
    ):
        yield


class TestProcess:
    @pytest.mark.parametrize("method", ["card", "paypal", "googlepay", "applepay", "connectips"])
    def test_methods_without_a_rail_are_refused_before_anything_is_booked(self, api, db, booking, method):
        as_patient()
        response = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": method})
        assert response.status_code == 400
        assert not db.session.rows and not db.payment.rows

    def test_an_unconfigured_gateway_is_refused(self, api, db, booking, monkeypatch):
        monkeypatch.setattr(settings, "khalti_secret_key", "")
        as_patient()
        response = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": "khalti"})
        assert response.status_code == 400
        assert not db.payment.rows

    def test_esewa_booking_is_a_hold_with_one_attempt_and_whole_rupees(self, api, db, booking):
        as_patient()
        response = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": "esewa"})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["session"]["status"] == "PENDING_HOLD"
        assert body["payment"]["status"] == "PENDING"
        payment = next(iter(db.payment.rows.values()))
        assert payment.amount == Decimal("1575")  # 1500 + 5% platform fee
        assert payment.provider == "esewa"
        attempts = list(db.paymentattempt.rows.values())
        assert [a.requestRef for a in attempts] == [payment.id]
        assert body["initiation"]["formFields"]["transaction_uuid"] == payment.id
        assert "signature" in body["initiation"]["formFields"]

    def test_an_idempotent_retry_does_not_book_twice(self, api, db, booking):
        as_patient()
        headers = {"Idempotency-Key": "booking-abc"}
        first = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": "esewa"}, headers=headers)
        second = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": "esewa"}, headers=headers)
        assert first.status_code == 201 and second.status_code == 201
        assert len(db.session.rows) == 1 and len(db.payment.rows) == 1
        assert first.json()["payment"]["id"] == second.json()["payment"]["id"]
        # The retry got a fresh checkout on the same payment.
        assert len(db.paymentattempt.rows) == 2

    def test_a_lost_idempotency_race_reuses_the_winning_payment(self, api, db, booking):
        as_patient()
        asyncio.run(make_hold(db, session_id="sess-winner"))
        winner = asyncio.run(make_payment(
            db, payment_id="pay-winner", session_id="sess-winner",
            idempotencyKey="race-key",
        ))
        asyncio.run(make_attempt(db, winner, provider="esewa"))

        original_create = db.payment.create
        original_find = db.payment.find_first
        creates = 0
        lookups = 0

        async def racing_create(data):
            nonlocal creates
            creates += 1
            if creates == 1:
                raise UniqueViolationError("payment.idempotencyKey")
            return await original_create(data)

        async def racing_find(where=None, order=None, include=None):
            nonlocal lookups
            lookups += 1
            if lookups == 1:
                return None  # both requests saw no payment before the insert
            return await original_find(where=where, order=order, include=include)

        db.payment.create = racing_create
        db.payment.find_first = racing_find

        response = api.post(
            "/api/v1/payments/process",
            json={**BOOKING, "paymentMethod": "esewa"},
            headers={"Idempotency-Key": "race-key"},
        )

        assert response.status_code == 201, response.text
        assert response.json()["payment"]["id"] == "pay-winner"
        assert len(db.payment.rows) == 1
        # Our duplicate session was released; the winner's hold is intact.
        assert sorted(s.status for s in db.session.rows.values()) == [
            "CANCELLED", "PENDING_HOLD"
        ]
        assert len(db.paymentattempt.rows) == 2

    def test_khalti_under_its_minimum_is_refused_and_the_hold_released(self, api, db, booking):
        as_patient()
        with patch("app.routers.payments._session_price_npr", new=AsyncMock(return_value=5.0)):
            response = api.post("/api/v1/payments/process", json={**BOOKING, "fee": 5.0, "paymentMethod": "khalti"})
        assert response.status_code == 400
        assert [s.status for s in db.session.rows.values()] == ["CANCELLED"]
        assert not db.payment.rows

    def test_a_provider_outage_cancels_the_hold_and_never_marks_paid(self, api, db, booking):
        as_patient()
        ctx, _ = khalti_http(httpx.ConnectError("down"))
        with ctx:
            response = api.post("/api/v1/payments/process", json={**BOOKING, "paymentMethod": "khalti"})
        assert response.status_code == 502
        assert [s.status for s in db.session.rows.values()] == ["CANCELLED"]
        assert [p.status for p in db.payment.rows.values()] == [CANCELLED]
        assert [a.status for a in db.paymentattempt.rows.values()] == [FAILED]


# ── callbacks ───────────────────────────────────────────────────────────────


class TestCallback:
    async def _esewa_pending(self, db):
        await make_hold(db)
        payment = await make_payment(db)
        await make_attempt(db, payment)
        return payment

    def test_a_valid_callback_completes_and_books_exactly_once(self, api, db):
        import asyncio

        asyncio.run(self._esewa_pending(db))
        params = esewa_callback("pay1")
        with esewa_http((200, {"status": "COMPLETE"})):
            first = api.post("/api/v1/payments/callback/esewa", json={"params": params})
        # The same callback replayed (browser refresh, provider retry).
        second = api.post("/api/v1/payments/callback/esewa", json={"params": params})

        assert first.status_code == 200, first.text
        assert first.json()["result"] == COMPLETED
        assert second.json()["result"] == "already_completed"
        assert db.payment.rows["pay1"].status == COMPLETED
        assert db.payment.rows["pay1"].providerTxnId == "000AXYZ"
        assert db.session.rows["sess-1"].status == "SCHEDULED"
        assert db.statuses("pay1") == [(PENDING, COMPLETED, "callback")]
        assert len(db.paymentevent.rows) == 1  # the replay was recognised

    def test_works_without_any_login(self, api, db):
        import asyncio

        asyncio.run(self._esewa_pending(db))
        _test_app.dependency_overrides.pop(get_current_user, None)
        with esewa_http((200, {"status": "COMPLETE"})):
            response = api.post("/api/v1/payments/callback/esewa", json={"params": esewa_callback("pay1")})
        assert response.status_code == 200

    def test_a_forged_callback_changes_nothing(self, api, db):
        import asyncio

        asyncio.run(self._esewa_pending(db))
        forged = esewa_callback("pay1", secret="guess")
        response = api.post("/api/v1/payments/callback/esewa", json={"params": forged})
        assert response.status_code == 400
        assert db.payment.rows["pay1"].status == PENDING
        assert db.session.rows["sess-1"].status == "PENDING_HOLD"
        (event,) = db.paymentevent.rows.values()
        assert (event.signatureValid, event.processingStatus) == (False, "IGNORED")
        assert event.payload["data"]  # persisted for the audit trail

    def test_an_unknown_reference_is_404_and_recorded(self, api, db):
        response = api.post("/api/v1/payments/callback/esewa", json={"params": esewa_callback("nope")})
        assert response.status_code == 404
        (event,) = db.paymentevent.rows.values()
        assert event.processingStatus == "IGNORED"

    def test_unknown_and_unconfigured_providers(self, api, db, monkeypatch):
        assert api.post("/api/v1/payments/callback/card", json={"params": {}}).status_code == 404
        assert api.post("/api/v1/payments/callback/cash", json={"params": {}}).status_code == 404
        assert api.post("/api/v1/payments/callback/fonepay", json={"params": {}}).status_code == 503
        monkeypatch.setattr(settings, "khalti_secret_key", "")
        assert api.post("/api/v1/payments/callback/khalti", json={"params": {}}).status_code == 503

    def test_a_cancel_after_success_is_ignored(self, api, db):
        import asyncio

        asyncio.run(self._esewa_pending(db))
        with esewa_http((200, {"status": "COMPLETE"})):
            api.post("/api/v1/payments/callback/esewa", json={"params": esewa_callback("pay1")})
        late_cancel = esewa_callback("pay1", status="CANCELED", code="")
        response = api.post("/api/v1/payments/callback/esewa", json={"params": late_cancel})
        assert response.json()["result"] == "already_completed"
        assert db.payment.rows["pay1"].status == COMPLETED

    def test_a_provider_outage_during_verification_keeps_it_pending(self, api, db):
        import asyncio

        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db, method="KHALTI"))
        asyncio.run(make_attempt(db, payment, provider="khalti", provider_ref="pidx-1"))
        ctx, _ = khalti_http(httpx.ReadTimeout("slow"))
        with ctx:
            response = api.post("/api/v1/payments/callback/khalti", json={"params": {"pidx": "pidx-1"}})
        assert response.status_code == 502
        assert db.payment.rows["pay1"].status == PENDING
        (event,) = db.paymentevent.rows.values()
        assert event.processingStatus == "FAILED"  # reconciliation retries it

    def test_khalti_pidx_from_a_superseded_attempt_still_settles_its_payment(self, api, db):
        import asyncio

        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db, method="KHALTI"))
        asyncio.run(make_attempt(db, payment, provider="khalti", provider_ref="pidx-old"))
        asyncio.run(make_attempt(db, payment, provider="khalti", n=2, provider_ref="pidx-new"))
        ctx, _ = khalti_http((200, {"status": "Completed", "total_amount": 157500, "transaction_id": "T1"}))
        with ctx:
            response = api.post("/api/v1/payments/callback/khalti", json={"params": {"pidx": "pidx-old"}})
        assert response.json()["result"] == COMPLETED


class TestLateAndDuplicateMoney:
    async def test_money_arriving_after_the_hold_expired_opens_a_refund_case(self, db):
        from app.services.payments.service import process_verification

        await make_hold(db, status="CANCELLED")
        payment = await make_payment(db, status=CANCELLED)
        payment, result = await process_verification(
            db, payment, get_gateway("esewa"), GatewayVerification(COMPLETED, ref="T1"), source="reconcile",
        )
        assert result == "REFUND_REQUIRED"
        assert payment.status == COMPLETED
        (refund,) = db.refund.rows.values()
        assert (refund.paymentId, refund.amount, refund.source) == ("pay1", Decimal("1575"), "SYSTEM")

    async def test_one_provider_transaction_cannot_settle_two_payments(self, db):
        from app.services.payments.service import process_verification

        await make_payment(db, payment_id="pay0", status=COMPLETED, providerTxnId="T1")
        payment = await make_payment(db)
        _, result = await process_verification(
            db, payment, get_gateway("esewa"), GatewayVerification(COMPLETED, ref="T1"), source="callback",
        )
        assert result == FAILED
        assert db.payment.rows["pay1"].status == FAILED

    async def test_a_second_paid_attempt_is_flagged_as_a_double_charge(self, db):
        from app.services.payments.service import process_verification

        payment = await make_payment(db, status=COMPLETED, providerTxnId="T1")
        _, result = await process_verification(
            db, payment, get_gateway("khalti"), GatewayVerification(COMPLETED, ref="T2"), source="callback",
        )
        assert result == "already_completed"
        flags = [n for n in db.adminnotification.rows.values() if "paid twice" in n.message]
        assert len(flags) == 1

    async def test_a_provider_amount_that_disagrees_fails_the_payment(self, db):
        from app.services.payments.service import process_verification

        payment = await make_payment(db)
        _, result = await process_verification(
            db, payment, get_gateway("khalti"),
            GatewayVerification(COMPLETED, ref="T1", amount=Decimal("10")), source="callback",
        )
        assert result == FAILED


# ── retry ───────────────────────────────────────────────────────────────────


class TestRetry:
    def test_retry_reuses_the_payment_and_the_hold(self, api, db):
        import asyncio

        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db))
        asyncio.run(make_attempt(db, payment))
        as_patient()
        response = api.post("/api/v1/payments/pay1/retry")
        assert response.status_code == 200, response.text
        assert response.json()["initiation"]["formFields"]["transaction_uuid"] == "pay1-2"
        assert len(db.payment.rows) == 1 and len(db.session.rows) == 1
        statuses = sorted(a.status for a in db.paymentattempt.rows.values())
        assert statuses == ["INITIATED", "SUPERSEDED"]

    def test_someone_elses_payment_is_404(self, api, db):
        import asyncio

        asyncio.run(make_hold(db))
        asyncio.run(make_payment(db))
        as_patient(SimpleNamespace(**{**vars(MOCK_PATIENT), "id": "intruder"}))
        assert api.post("/api/v1/payments/pay1/retry").status_code == 404

    @pytest.mark.parametrize("pay_status,hold_status", [(FAILED, "CANCELLED"), (PENDING, "CANCELLED"), (COMPLETED, "SCHEDULED")])
    def test_only_a_waiting_payment_on_a_live_hold_can_retry(self, api, db, pay_status, hold_status):
        import asyncio

        asyncio.run(make_hold(db, status=hold_status))
        asyncio.run(make_payment(db, status=pay_status))
        as_patient()
        assert api.post("/api/v1/payments/pay1/retry").status_code == 409


# ── refunds ─────────────────────────────────────────────────────────────────


async def _refund_case(db, payment, amount="1575", status="PENDING"):
    return await db.refund.create(data={
        "patientId": "patient-1", "bookingId": payment.sessionId, "paymentId": payment.id,
        "amount": Decimal(amount), "reason": "CANCELLATION", "status": status,
        "refundMethod": str(payment.method).upper(), "refundWalletMobile": "9812345678",
        "refundAccountName": "A Patient",
    })


@pytest.fixture
def automatic_refunds(monkeypatch):
    """The provider API path, which is off while admins pay by hand."""
    monkeypatch.setattr(settings, "refunds_auto_execute", True)


class TestRefunds:
    async def test_khalti_full_refund_completes_both_records(
        self, db, gateways_configured, automatic_refunds
    ):
        from app.services.payments.refunds import execute_refund

        payment = await make_payment(db, method="KHALTI", status=COMPLETED, providerTxnId="T1")
        refund = await _refund_case(db, payment)
        ctx, _ = khalti_http((200, {"detail": "Transaction refund successful."}))
        with ctx:
            result = await execute_refund(db, refund.id, actor_id="admin-1")
        assert result["status"] == "COMPLETED"
        assert db.refund.rows[refund.id].status == "COMPLETED"
        assert db.payment.rows["pay1"].status == "REFUNDED"
        assert db.payment.rows["pay1"].amountRefunded == Decimal("1575.00")
        assert [t.status for t in db.refundtransaction.rows.values()] == ["COMPLETED"]
        assert [s[1] for s in db.statuses("pay1")] == ["REFUND_PENDING", "REFUNDED"]

    async def test_partial_refunds_draw_down_and_cannot_overshoot(
        self, db, gateways_configured, automatic_refunds
    ):
        from app.services.payments.refunds import RefundError, execute_refund

        payment = await make_payment(db, method="KHALTI", status=COMPLETED, providerTxnId="T1")
        first = await _refund_case(db, payment, amount="1000")
        ctx, _ = khalti_http((200, {"detail": "ok"}))
        with ctx:
            await execute_refund(db, first.id)
        assert db.payment.rows["pay1"].status == "PARTIALLY_REFUNDED"
        too_much = await _refund_case(db, db.payment.rows["pay1"], amount="600")
        with pytest.raises(RefundError):
            await execute_refund(db, too_much.id)
        assert db.refund.rows[too_much.id].status == "PENDING"

    async def test_a_provider_refusal_fails_the_refund_and_restores_the_payment(
        self, db, gateways_configured, automatic_refunds
    ):
        from app.services.payments.refunds import execute_refund

        payment = await make_payment(db, method="KHALTI", status=COMPLETED, providerTxnId="T1")
        refund = await _refund_case(db, payment)
        ctx, _ = khalti_http((400, {"detail": "Refund window closed"}))
        with ctx:
            result = await execute_refund(db, refund.id)
        assert result["status"] == "FAILED"
        assert db.refund.rows[refund.id].status == "FAILED"
        assert db.payment.rows["pay1"].status == COMPLETED
        assert [t.status for t in db.refundtransaction.rows.values()] == ["FAILED"]

    async def test_a_timeout_leaves_the_refund_processing_for_a_human(
        self, db, gateways_configured, automatic_refunds
    ):
        from app.services.payments.refunds import execute_refund

        payment = await make_payment(db, method="KHALTI", status=COMPLETED, providerTxnId="T1")
        refund = await _refund_case(db, payment)
        ctx, _ = khalti_http(httpx.ReadTimeout("slow"))
        with ctx:
            result = await execute_refund(db, refund.id)
        assert result["status"] == "PROCESSING"
        assert db.payment.rows["pay1"].status == "REFUND_PENDING"

    async def test_esewa_refunds_wait_for_the_merchant_panel(self, db, gateways_configured):
        from app.services.payments.refunds import (
            claim_payout,
            execute_refund,
            mark_refund_completed,
        )

        payment = await make_payment(db, status=COMPLETED, providerTxnId="T1")
        refund = await _refund_case(db, payment)
        result = await execute_refund(db, refund.id)
        assert result["manual"] and result["status"] == "PROCESSING"
        assert db.refund.rows[refund.id].status == "PROCESSING"  # approved != refunded
        await claim_payout(db, refund.id, actor_id="admin-1")
        await mark_refund_completed(
            db, refund.id, actor_id="admin-1", provider_refund_id="ES-R1",
            payee_name_confirmed=True,
        )
        assert db.refund.rows[refund.id].status == "COMPLETED"
        assert db.payment.rows["pay1"].status == "REFUNDED"

    async def test_a_refund_cannot_be_executed_twice_at_once(self, db, gateways_configured):
        from app.services.payments.refunds import RefundError, execute_refund

        payment = await make_payment(db, status=COMPLETED, providerTxnId="T1")
        refund = await _refund_case(db, payment)
        await execute_refund(db, refund.id)  # eSewa: stays PROCESSING
        with pytest.raises(RefundError):
            await execute_refund(db, refund.id)
        assert len(db.refundtransaction.rows) == 1

    async def test_an_unlinked_refund_must_be_resolved_by_hand(self, db):
        from app.services.payments.refunds import RefundError, execute_refund

        refund = await db.refund.create(data={
            "patientId": "patient-1", "bookingId": "sess-1", "amount": Decimal("100"),
            "reason": "CANCELLATION",
        })
        with pytest.raises(RefundError):
            await execute_refund(db, refund.id)

    async def test_cancelling_a_paid_booking_opens_one_refund_case_but_not_for_uncollected_cash(self, db):
        from app.services.session_lifecycle import after_status_change

        await make_hold(db, status="CANCELLED")
        await make_payment(db, status=COMPLETED, providerTxnId="T1")
        await make_payment(db, payment_id="cash1", method="CASH", status=COMPLETED)
        await make_payment(db, payment_id="cash2", method="CASH", status=PENDING)
        await after_status_change(db, "sess-1", "CANCELLED")
        await after_status_change(db, "sess-1", "CANCELLED")  # repeated: still one case each
        assert sorted(r.paymentId for r in db.refund.rows.values()) == ["cash1", "pay1"]


# ── reconciliation ──────────────────────────────────────────────────────────


class TestReconciliation:
    async def test_a_payment_whose_callback_never_came_is_settled_from_the_provider(self, db, gateways_configured):
        from app.services.payments.reconciliation import reconcile

        await make_hold(db)
        payment = await make_payment(db, method="KHALTI")
        await make_attempt(db, payment, provider="khalti", provider_ref="pidx-1")
        payment.updatedAt = datetime.now(timezone.utc) - timedelta(hours=1)
        notify = AsyncMock()
        ctx, _ = khalti_http((200, {"status": "Completed", "total_amount": 157500, "transaction_id": "T1"}))
        with ctx:
            summary = await reconcile(db, notify=notify)
        assert summary["results"] == {COMPLETED: 1}
        assert db.payment.rows["pay1"].status == COMPLETED
        assert db.session.rows["sess-1"].status == "SCHEDULED"
        notify.assert_awaited_once_with("sess-1")
        assert db.statuses("pay1") == [(PENDING, COMPLETED, "reconcile")]
        recorded = [e for e in db.paymentevent.rows.values() if e.eventType == "reconcile"]
        assert recorded and recorded[0].payload["providerStatus"] == COMPLETED

    async def test_provider_errors_are_recorded_and_change_nothing(self, db, gateways_configured):
        from app.services.payments.reconciliation import reconcile

        payment = await make_payment(db, method="KHALTI")
        await make_attempt(db, payment, provider="khalti", provider_ref="pidx-1")
        payment.updatedAt = datetime.now(timezone.utc) - timedelta(hours=1)
        ctx, _ = khalti_http((503, {"detail": "maintenance"}))
        with ctx:
            summary = await reconcile(db)
        assert summary["results"] == {"error": 1}
        assert db.payment.rows["pay1"].status == PENDING

    async def test_fresh_payments_and_cash_are_left_alone(self, db, gateways_configured):
        from app.services.payments.reconciliation import reconcile

        await make_payment(db, method="KHALTI")  # updated just now
        await make_payment(db, payment_id="cash1", method="CASH")
        summary = await reconcile(db)
        assert summary["checked"] == 0

    def test_only_admins_can_trigger_it(self, api):
        as_patient()
        assert api.post("/api/v1/payments/reconcile").status_code == 403


class TestResumeRecovery:
    """A phone call or an app kill loses the return URL. With no callback
    params, confirm must ask the provider, not treat the empty blob as a
    rejected callback (which used to fail eSewa payments that succeeded)."""

    def test_esewa_confirm_with_no_params_uses_the_status_api(self, api, db):
        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db))
        asyncio.run(make_attempt(db, payment))
        as_patient()
        with esewa_http((200, {
            "status": "COMPLETE", "ref_id": "TXN-9", "transaction_uuid": "pay1",
            "product_code": "EPAYTEST", "total_amount": "1575",
        })) as fake:
            response = api.post("/api/v1/payments/pay1/confirm", json={"params": {}})

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "COMPLETED"
        assert db.session.rows["sess-1"].status == "SCHEDULED"
        assert len(fake.calls) == 1 and fake.calls[0][0] == "GET"

    def test_a_not_found_lookup_does_not_cancel_a_live_checkout(self, api, db):
        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db))
        asyncio.run(make_attempt(db, payment))
        as_patient()
        with esewa_http((200, {"status": "NOT_FOUND"})):
            response = api.post("/api/v1/payments/pay1/confirm", json={"params": {}})

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "PENDING"
        # The wallet may still be settling: only an explicit callback or
        # reconciliation may end this hold.
        assert db.payment.rows["pay1"].status == PENDING
        assert db.session.rows["sess-1"].status == "PENDING_HOLD"

    def test_khalti_confirm_with_no_params_uses_the_stored_pidx(self, api, db):
        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db, method="KHALTI"))
        asyncio.run(make_attempt(db, payment, provider="khalti", provider_ref="pidx-1"))
        as_patient()
        ctx, fake = khalti_http((200, {
            "status": "Completed", "total_amount": 157500,
            "purchase_order_id": "pymt-pay1", "transaction_id": "TXN-K",
        }))
        with ctx:
            response = api.post("/api/v1/payments/pay1/confirm", json={"params": {}})

        assert response.status_code == 200, response.text
        assert response.json()["result"] == "COMPLETED"
        assert [c[2]["json"] for c in fake.calls] == [{"pidx": "pidx-1"}]
        assert db.session.rows["sess-1"].status == "SCHEDULED"


class TestSettlementRecovery:
    async def test_a_captured_payment_with_a_leftover_hold_is_promoted(self, db):
        from app.services.payments.reconciliation import reconcile

        await make_hold(db)
        await make_payment(db, status=COMPLETED, providerTxnId="T1")
        # A crash after the status CAS used to leave exactly this state: money
        # captured, hold still pending, and no provider question to ask.
        notify = AsyncMock()
        summary = await reconcile(db, notify=notify)

        assert summary["completionsRepaired"] == 1
        assert db.session.rows["sess-1"].status == "SCHEDULED"
        notify.assert_awaited_once_with("sess-1")
        assert not db.refund.rows

    async def test_repairing_a_lost_slot_opens_one_refund_case(self, db):
        from app.services.payments.reconciliation import reconcile

        await make_hold(db)
        await make_hold(db, session_id="sess-winner", status="SCHEDULED")
        await make_payment(db, status=COMPLETED, providerTxnId="T1")

        await reconcile(db)
        await reconcile(db)  # repeat: the refund case must not double

        assert db.session.rows["sess-1"].status == "CANCELLED"
        assert db.session.rows["sess-winner"].status == "SCHEDULED"
        assert len(db.refund.rows) == 1
        (refund,) = db.refund.rows.values()
        assert (refund.paymentId, refund.amount) == ("pay1", Decimal("1575"))


class TestAttemptAllocation:
    async def test_an_attempt_number_collision_is_retried(self, db):
        from app.services.payments.service import start_attempt

        class StubGateway:
            name = "esewa"

            async def initiate(self, db, payment, payload, *, request_ref=None):
                return GatewayInitiation(
                    type="form", url="https://example.test/form", provider_ref=request_ref
                )

        payment = await make_payment(db)
        original_create = db.paymentattempt.create
        creates = 0

        async def racing_create(data):
            nonlocal creates
            creates += 1
            if creates == 1:
                raise UniqueViolationError("paymentattempt.paymentId_attemptNo")
            return await original_create(data)

        db.paymentattempt.create = racing_create
        initiation = await start_attempt(db, payment, StubGateway(), {})

        assert creates == 2
        assert initiation.provider_ref == "pay1"
        assert [a.attemptNo for a in db.paymentattempt.rows.values()] == [1]


# ── admin controls ──────────────────────────────────────────────────────────


class TestAdmin:
    def test_a_settled_payment_cannot_be_deleted(self, api, db):
        import asyncio

        asyncio.run(make_payment(db, status=COMPLETED))
        as_admin()
        assert api.delete("/api/v1/admin/payments/pay1").status_code == 409
        assert "pay1" in db.payment.rows

    def test_admin_status_changes_keep_to_the_state_machine(self, api, db):
        import asyncio

        asyncio.run(make_payment(db, status="REFUNDED"))
        as_admin()
        response = api.put("/api/v1/payments/pay1/status?new_status=PENDING")
        assert response.status_code == 409
        assert db.payment.rows["pay1"].status == "REFUNDED"

    def test_marking_cash_received_is_audited_with_the_admin(self, api, db):
        import asyncio

        asyncio.run(make_payment(db, method="CASH", session_id=None))
        as_admin()
        response = api.put("/api/v1/payments/pay1/status?new_status=COMPLETED&reason=collected")
        assert response.status_code == 200, response.text
        (row,) = db.paymentauditlog.rows.values()
        assert (row.source, row.actorId, row.detail) == ("admin", MOCK_ADMIN.id, "collected")

    def test_the_amount_of_a_settled_payment_cannot_be_rewritten(self, api, db):
        import asyncio

        asyncio.run(make_payment(db, status=COMPLETED))
        as_admin()
        response = api.put("/api/v1/admin/payments/pay1", json={"amount": 1})
        assert response.status_code == 409
        assert db.payment.rows["pay1"].amount == Decimal("1575")


# ── events ──────────────────────────────────────────────────────────────────


class TestEvents:
    async def test_the_same_payload_is_one_event(self, db):
        a, new_a = await payment_events.record_event(db, provider="esewa", event_type="callback", payload={"x": "1"})
        b, new_b = await payment_events.record_event(db, provider="esewa", event_type="callback", payload={"x": "1"})
        assert new_a and not new_b and a.id == b.id

    def test_secrets_are_redacted(self):
        clean = payment_events.redact({"signature": "abc", "nested": {"token": "t"}, "pidx": "p"})
        assert clean == {"signature": "[redacted]", "nested": {"token": "[redacted]"}, "pidx": "p"}

    async def test_esewa_signature_inside_base64_data_is_redacted(self, db):
        event, _ = await payment_events.record_event(
            db, provider="esewa", event_type="callback",
            payload=esewa_callback("pay1"), signature_valid=True,
        )
        stored = event.payload
        decoded = json.loads(base64.b64decode(stored["data"]))
        assert decoded["signature"] == "[redacted]"
        # The audit trail keeps the identity fields, only the secret goes.
        assert decoded["transaction_uuid"] == "pay1"

    async def test_pushes_scheduled_during_settlement_wait_for_the_commit(self):
        from app.services.push import dispatch

        notification = object()
        real_schedule = dispatch.schedule_push
        with patch.object(dispatch, "schedule_push") as scheduled:
            async with dispatch.defer_pushes("db"):
                real_schedule("db", notification)
                scheduled.assert_not_called()
            scheduled.assert_called_once_with("db", notification)

    def test_an_unreadable_signed_blob_is_not_stored_at_all(self):
        # A malformed blob cannot be proven secret-free, so none of it is kept.
        secret = "signature=very-secret"
        clean = payment_events.redact(
            {"data": base64.b64encode(secret.encode()).decode(), "pidx": "p"}
        )
        assert secret not in json.dumps(clean)
        assert clean["data"] == "[redacted]"


# ── settings ────────────────────────────────────────────────────────────────


class TestPaymentMethodsSetting:
    def test_patients_only_see_methods_that_can_take_money(self, api, db):
        methods = [
            {"id": "esewa", "label": "eSewa", "icon": "", "type": "nepal"},
            {"id": "khalti", "label": "Khalti", "icon": "", "type": "nepal", "enabled": False},
            {"id": "cash", "label": "Cash", "icon": "", "type": "nepal"},
            {"id": "card", "label": "Card", "icon": "", "type": "international"},
        ]
        db.setting.find_unique = AsyncMock(return_value=SimpleNamespace(jsonValue=json.dumps(methods)))
        ids = [m["id"] for m in api.get("/api/v1/settings/payment-methods").json()["methods"]]
        assert ids == ["esewa", "cash"]

        as_admin()
        status = api.get("/api/v1/settings/payment-gateways").json()
        card = next(m for m in status["methods"] if m["id"] == "card")
        assert card["available"] is False
        assert "secret" not in json.dumps(status).lower()

    @staticmethod
    def _store(db, rows):
        db.setting.find_unique = AsyncMock(
            return_value=SimpleNamespace(jsonValue=json.dumps(rows))
        )
        db.setting.upsert = AsyncMock()

    ROWS = [
        {"id": "esewa", "label": "eSewa", "icon": "", "type": "nepal"},
        {"id": "cash", "label": "Cash", "icon": "", "type": "nepal"},
    ]

    def test_an_admin_save_is_stored_and_logged(self, api, db):
        self._store(db, self.ROWS)
        as_admin()
        body = {"methods": [{**self.ROWS[1], "enabled": False}, self.ROWS[0]]}
        response = api.put("/api/v1/settings/payment-methods", json=body)
        assert response.status_code == 200, response.text
        db.setting.upsert.assert_awaited_once()
        assert [r.action for r in db.activitylog.rows.values()] == ["UPDATE_PAYMENT_METHODS"]

    def test_a_method_cannot_be_removed_only_switched_off(self, api, db):
        self._store(db, self.ROWS)
        as_admin()
        response = api.put("/api/v1/settings/payment-methods", json={"methods": [self.ROWS[0]]})
        assert response.status_code == 400
        assert "cash" in response.json()["detail"]

    def test_retired_rows_may_drop_out_of_the_list(self, api, db):
        self._store(db, [*self.ROWS, {"id": "imepay", "label": "IME", "icon": "", "type": "nepal"}])
        as_admin()
        response = api.put("/api/v1/settings/payment-methods", json={"methods": self.ROWS})
        assert response.status_code == 200, response.text

    def test_an_unknown_id_is_refused(self, api, db):
        self._store(db, self.ROWS)
        as_admin()
        body = {"methods": [*self.ROWS, {"id": "bitcoin", "label": "B", "icon": "", "type": "nepal"}]}
        assert api.put("/api/v1/settings/payment-methods", json=body).status_code == 400

    def test_a_duplicate_is_refused(self, api, db):
        self._store(db, self.ROWS)
        as_admin()
        body = {"methods": [*self.ROWS, {**self.ROWS[0], "id": "ESEWA"}]}
        assert api.put("/api/v1/settings/payment-methods", json=body).status_code == 400

    def test_a_type_the_checkout_cannot_show_is_refused(self, api, db):
        self._store(db, self.ROWS)
        as_admin()
        body = {"methods": [{**self.ROWS[0], "type": "wallet"}, self.ROWS[1]]}
        assert api.put("/api/v1/settings/payment-methods", json=body).status_code == 422

    async def test_a_method_missing_from_a_stored_list_cannot_be_booked(self, db):
        self._store(db, self.ROWS)
        assert await is_method_enabled(db, "ESEWA") is True
        assert await is_method_enabled(db, "khalti") is False

    async def test_with_no_stored_list_booking_is_not_blocked(self, db):
        db.setting.find_unique = AsyncMock(return_value=None)
        assert await is_method_enabled(db, "khalti") is True

    def test_a_switched_off_method_cannot_be_retried(self, api, db):
        import asyncio

        asyncio.run(make_hold(db))
        payment = asyncio.run(make_payment(db))
        asyncio.run(make_attempt(db, payment))
        self._store(db, [{**self.ROWS[0], "enabled": False}, self.ROWS[1]])
        as_patient()
        assert api.post("/api/v1/payments/pay1/retry").status_code == 409

    def test_the_seed_keeps_what_an_admin_set(self):
        stored = [
            {"id": "cash", "label": "Pay in person", "icon": "x", "type": "nepal", "enabled": False},
            {"id": "imepay", "label": "IME", "icon": "", "type": "nepal"},
            {"id": "esewa", "label": "eSewa", "icon": "", "type": "nepal"},
        ]
        merged = merge_catalog(stored)
        ids = [m["id"] for m in merged]
        assert ids[:2] == ["cash", "esewa"]
        assert "imepay" not in ids and "khalti" in ids
        assert merged[0] == stored[0]
        assert merge_catalog(merged) == merged
