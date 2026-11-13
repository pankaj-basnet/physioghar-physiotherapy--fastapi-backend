from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import get_current_user
from .conftest import MOCK_THERAPIST_USER, _test_app

PATH = "/api/v1/therapist/payouts"
THERAPIST = SimpleNamespace(id="therapist-1", name="Dr. Therapist")
ACCOUNT = SimpleNamespace(
    id="acc-1",
    therapistId="therapist-1",
    type="ESEWA",
    number="9841234210",
    bankName=None,
    deletedAt=None,
)
REQUESTED_AT = datetime(2026, 11, 12, 10, 10, tzinfo=UTC)


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def body(amount=10000, **overrides):
    return {"amount": amount, "accountId": "acc-1", "idempotencyKey": "key-0001", **overrides}


def earn(mock_db, fee=50000.0, ended_at=None):
    """The therapist has one released online-paid visit worth `fee`."""
    session = SimpleNamespace(
        id="s1", therapistId="therapist-1", status="COMPLETED", fee=fee,
        endedAt=ended_at or ago(days=30), date=ago(days=30),
    )
    payment = SimpleNamespace(
        sessionId="s1", status="COMPLETED", method="ESEWA", provider="esewa",
        amount=Decimal(str(fee)), amountRefunded=Decimal(0), paidAt=ago(days=30),
    )
    mock_db.session.find_many.return_value = [session]
    mock_db.payment.find_many.return_value = [payment]


def request_row(**overrides):
    row = {
        "id": "po-1",
        "reference": "PO-0419",
        "therapistId": "therapist-1",
        "accountId": "acc-1",
        "accountType": "ESEWA",
        "accountLabel": "eSewa",
        "accountNumber": "9841234210",
        "accountBankName": None,
        "amount": Decimal("10000.00"),
        "status": "REQUESTED",
        "idempotencyKey": "key-0001",
        "requestedAt": REQUESTED_AT,
        "approvedAt": None,
        "paidAt": None,
        "rejectedAt": None,
        "rejectReason": None,
        "paidReference": None,
    }
    return SimpleNamespace(**{**row, **overrides})


@pytest.fixture(autouse=True)
def _database(mock_db):
    mock_db.therapist.find_unique.return_value = THERAPIST
    mock_db.payoutaccount.find_first.return_value = ACCOUNT
    mock_db.payoutrequest.find_first.return_value = None
    mock_db.payoutrequest.find_many.return_value = []
    mock_db.payoutrequest.create.return_value = request_row()

    async def query_raw(query, *args):
        return [{"n": 419}] if "nextval" in query else []

    mock_db.query_raw = AsyncMock(side_effect=query_raw)
    earn(mock_db)


class TestCreate:
    def test_creates_a_request_and_answers_201(self, therapist_client, mock_db):
        response = therapist_client.post(PATH, json=body())

        assert response.status_code == 201
        data = response.json()
        assert data["reference"] == "PO-0419"
        assert data["amount"] == 10000
        assert data["status"] == "REQUESTED"
        assert data["displayStatus"] == "IN_PROGRESS"
        assert data["account"] == {"type": "ESEWA", "label": "eSewa", "maskedNumber": "98•••••210"}
        assert "9841234210" not in response.text

    def test_stores_the_snapshot_of_the_account_and_the_reference(self, therapist_client, mock_db):
        therapist_client.post(PATH, json=body(12500))

        data = mock_db.payoutrequest.create.call_args.kwargs["data"]
        assert data == {
            "reference": "PO-0419",
            "therapistId": "therapist-1",
            "accountId": "acc-1",
            "accountType": "ESEWA",
            "accountLabel": "eSewa",
            "accountNumber": "9841234210",
            "accountBankName": None,
            "amount": Decimal(12500),
            "idempotencyKey": "key-0001",
        }

    def test_a_bank_snapshot_carries_the_bank_name(self, therapist_client, mock_db):
        mock_db.payoutaccount.find_first.return_value = SimpleNamespace(
            **{**vars(ACCOUNT), "type": "BANK", "number": "001234563921", "bankName": "NIC Asia"}
        )

        therapist_client.post(PATH, json=body())

        data = mock_db.payoutrequest.create.call_args.kwargs["data"]
        assert (data["accountType"], data["accountLabel"], data["accountBankName"]) == (
            "BANK", "NIC Asia", "NIC Asia",
        )

    @pytest.mark.parametrize("number, reference", [(5, "PO-0005"), (419, "PO-0419"), (12345, "PO-12345")])
    def test_the_reference_is_the_sequence_value_padded_to_four_digits(
        self, therapist_client, mock_db, number, reference
    ):
        async def query_raw(query, *args):
            return [{"n": number}] if "nextval" in query else []

        mock_db.query_raw = AsyncMock(side_effect=query_raw)

        therapist_client.post(PATH, json=body())

        assert mock_db.payoutrequest.create.call_args.kwargs["data"]["reference"] == reference

    def test_the_sequence_is_read_in_the_database(self, therapist_client, mock_db):
        therapist_client.post(PATH, json=body())

        queries = [call.args[0] for call in mock_db.query_raw.call_args_list]
        assert any("nextval('payout_reference_seq')" in q for q in queries)

    def test_takes_the_therapists_lock_before_reading_the_balance(self, therapist_client, mock_db):
        order = []

        async def query_raw(query, *args):
            order.append("lock" if "pg_advisory_xact_lock" in query else "sequence")
            return [{"n": 419}] if "nextval" in query else []

        mock_db.query_raw = AsyncMock(side_effect=query_raw)
        mock_db.session.find_many.side_effect = lambda **k: order.append("balance") or mock_db.session.find_many.return_value
        mock_db.payoutrequest.create.side_effect = lambda **k: order.append("insert") or request_row()

        therapist_client.post(PATH, json=body())

        assert order == ["lock", "balance", "sequence", "insert"]

    def test_tells_the_payout_team(self, therapist_client, mock_db):
        therapist_client.post(PATH, json=body())

        created = mock_db.adminnotification.create.call_args.kwargs["data"]
        assert created["category"] == "payout"
        assert "PO-0419" in created["message"] and "Rs 10,000" in created["message"]
        assert "Dr. Therapist" in created["message"]
        assert created["actionId"] == "po-1"

    def test_a_failed_admin_notice_does_not_fail_the_request(self, therapist_client, mock_db):
        mock_db.adminnotification.create.side_effect = RuntimeError("down")

        assert therapist_client.post(PATH, json=body()).status_code == 201


class TestLimitsAndBalance:
    @pytest.mark.parametrize("amount, ok", [(999, False), (999.99, False), (1000, True), (30000, True), (30001, False)])
    def test_min_and_max_boundaries(self, therapist_client, mock_db, amount, ok):
        earn(mock_db, fee=100000.0)

        response = therapist_client.post(PATH, json=body(amount))

        assert response.status_code == (201 if ok else 400)
        assert mock_db.payoutrequest.create.called is ok

    def test_below_min_names_the_minimum(self, therapist_client):
        assert "1,000" in therapist_client.post(PATH, json=body(500)).json()["detail"]

    def test_above_max_names_the_maximum(self, therapist_client, mock_db):
        earn(mock_db, fee=100000.0)
        assert "30,000" in therapist_client.post(PATH, json=body(40000)).json()["detail"]

    def test_more_than_available_is_refused(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0)

        response = therapist_client.post(PATH, json=body(5001))

        assert response.status_code == 400
        assert response.json()["detail"] == "Insufficient balance"
        mock_db.payoutrequest.create.assert_not_called()

    def test_exactly_the_available_balance_is_allowed(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0)
        assert therapist_client.post(PATH, json=body(5000)).status_code == 201

    def test_money_on_hold_is_not_available(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0, ended_at=ago(days=2))
        assert therapist_client.post(PATH, json=body(1000)).status_code == 400

    def test_requests_in_flight_reduce_what_can_be_asked(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0)
        mock_db.payoutrequest.find_many.return_value = [request_row(amount=Decimal(4500))]

        assert therapist_client.post(PATH, json=body(1000)).status_code == 400

    def test_a_rejected_request_frees_the_money_again(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0)
        mock_db.payoutrequest.find_many.return_value = [
            request_row(amount=Decimal(4500), status="REJECTED")
        ]

        assert therapist_client.post(PATH, json=body(5000)).status_code == 201

    def test_cash_sessions_never_count(self, therapist_client, mock_db):
        earn(mock_db, fee=50000.0)
        mock_db.payment.find_many.return_value = []

        assert therapist_client.post(PATH, json=body(1000)).status_code == 400


class TestTwoRequestsCannotOverdraw:
    def test_the_second_sees_the_first_and_is_refused(self, therapist_client, mock_db):
        earn(mock_db, fee=5000.0)
        store = []

        def create(**kwargs):
            row = request_row(amount=kwargs["data"]["amount"], idempotencyKey=kwargs["data"]["idempotencyKey"])
            store.append(row)
            return row

        mock_db.payoutrequest.create.side_effect = create
        mock_db.payoutrequest.find_many.side_effect = lambda **k: list(store)

        first = therapist_client.post(PATH, json=body(4000, idempotencyKey="key-first"))
        second = therapist_client.post(PATH, json=body(4000, idempotencyKey="key-second"))
        third = therapist_client.post(PATH, json=body(1000, idempotencyKey="key-third"))

        assert (first.status_code, second.status_code, third.status_code) == (201, 400, 201)
        assert second.json()["detail"] == "Insufficient balance"
        assert sum(r.amount for r in store) == Decimal(5000)


class TestAccount:
    def test_a_foreign_or_removed_account_is_404(self, therapist_client, mock_db):
        mock_db.payoutaccount.find_first.return_value = None

        response = therapist_client.post(PATH, json=body())

        assert response.status_code == 404
        mock_db.payoutrequest.create.assert_not_called()
        where = mock_db.payoutaccount.find_first.call_args.kwargs["where"]
        assert where == {"id": "acc-1", "therapistId": "therapist-1", "deletedAt": None}


class TestIdempotency:
    def test_an_exact_replay_returns_200_and_the_same_body(self, therapist_client, mock_db):
        first = therapist_client.post(PATH, json=body())
        mock_db.payoutrequest.find_first.return_value = request_row()
        mock_db.payoutrequest.create.reset_mock()
        mock_db.adminnotification.create.reset_mock()

        replay = therapist_client.post(PATH, json=body())

        assert first.status_code == 201 and replay.status_code == 200
        assert replay.json() == first.json()
        mock_db.payoutrequest.create.assert_not_called()
        mock_db.adminnotification.create.assert_not_called()
        where = mock_db.payoutrequest.find_first.call_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1", "idempotencyKey": "key-0001"}

    def test_a_replay_still_answers_when_the_balance_has_since_gone(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = request_row()
        mock_db.session.find_many.return_value = []

        assert therapist_client.post(PATH, json=body()).status_code == 200

    def test_the_same_key_with_another_amount_is_a_conflict(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = request_row()

        response = therapist_client.post(PATH, json=body(12000))

        assert response.status_code == 409
        mock_db.payoutrequest.create.assert_not_called()

    def test_the_same_key_with_another_account_is_a_conflict(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = request_row()

        assert therapist_client.post(PATH, json=body(accountId="acc-2")).status_code == 409

    def test_equal_amounts_in_another_spelling_still_replay(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = request_row()

        assert therapist_client.post(PATH, json=body(10000.00)).status_code == 200


class TestValidation:
    @pytest.mark.parametrize(
        "payload",
        [
            body(0),
            body(-5),
            body(1500.123),
            body("abc"),
            body(None),
            {"accountId": "acc-1", "idempotencyKey": "key-0001"},
            {"amount": 5000, "idempotencyKey": "key-0001"},
            {"amount": 5000, "accountId": "acc-1"},
            body(5000, idempotencyKey=""),
            body(5000, idempotencyKey="k" * 101),
        ],
    )
    def test_malformed_bodies_are_422(self, therapist_client, mock_db, payload):
        assert therapist_client.post(PATH, json=payload).status_code == 422
        mock_db.payoutrequest.create.assert_not_called()

    def test_two_decimals_are_fine(self, therapist_client, mock_db):
        assert therapist_client.post(PATH, json=body(1500.25)).status_code == 201
        assert mock_db.payoutrequest.create.call_args.kwargs["data"]["amount"] == Decimal("1500.25")


class TestWho:
    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.post(PATH, json=body()).status_code == 403

    def test_a_therapist_who_is_not_approved_is_refused(self, client, mock_db):
        pending = SimpleNamespace(**{**vars(MOCK_THERAPIST_USER), "status": "PENDING"})
        _test_app.dependency_overrides[get_current_user] = lambda: pending
        try:
            response = client.post(PATH, json=body())
        finally:
            _test_app.dependency_overrides.pop(get_current_user, None)

        assert response.status_code == 403
        mock_db.payoutrequest.create.assert_not_called()
