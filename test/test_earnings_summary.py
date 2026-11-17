from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.clock import to_nepal

PATH = "/api/v1/therapist/earnings/summary"
THERAPIST = SimpleNamespace(id="therapist-1")


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def completed(sid, fee, ended_at):
    return SimpleNamespace(
        id=sid, therapistId="therapist-1", status="COMPLETED", fee=fee, endedAt=ended_at, date=ended_at
    )


def online_payment(sid, amount, status="COMPLETED", refunded="0"):
    return SimpleNamespace(
        sessionId=sid,
        status=status,
        method="ESEWA",
        provider="esewa",
        amount=Decimal(amount),
        amountRefunded=Decimal(refunded),
        paidAt=ago(days=30),
    )


def payout(pid, amount, status, requested_at, reference="PO-0001"):
    return SimpleNamespace(
        id=pid,
        reference=reference,
        therapistId="therapist-1",
        accountId="acc-1",
        accountType="ESEWA",
        accountLabel="eSewa",
        accountNumber="9841234210",
        accountBankName=None,
        amount=Decimal(amount),
        status=status,
        idempotencyKey=f"key-{pid}",
        requestedAt=requested_at,
        approvedAt=None,
        paidAt=None,
        rejectedAt=None,
        rejectReason=None,
        paidReference=None,
    )


def setup(mock_db, sessions=(), payments=(), requests=()):
    mock_db.therapist.find_unique.return_value = THERAPIST
    mock_db.session.find_many.return_value = list(sessions)
    mock_db.payment.find_many.return_value = list(payments)
    mock_db.payoutrequest.find_many.return_value = list(requests)


class TestSummary:
    def test_no_activity_is_all_zero_with_the_limits_and_six_months(self, therapist_client, mock_db):
        setup(mock_db)

        response = therapist_client.get(PATH)

        assert response.status_code == 200
        data = response.json()
        assert data["available"] == data["totalEarned"] == data["withdrawn"] == 0
        assert data["inProgress"] == data["onHold"] == 0
        assert data["holdDays"] == 7
        assert data["limits"] == {"min": 1000, "max": 30000}
        assert len(data["monthly"]) == 6
        assert data["monthly"][-1]["partial"] is True
        assert all(m["partial"] is False for m in data["monthly"][:-1])
        assert data["recentPayouts"] == []

    def test_balance_from_sessions_payments_and_requests(self, therapist_client, mock_db):
        sessions = [
            completed("s1", 10000.0, ago(days=20)),
            completed("s2", 5000.0, ago(days=15)),
            completed("s3", 2000.0, ago(days=2)),
            completed("s4", 3000.0, ago(days=12)),
        ]
        payments = [
            online_payment("s1", "10000"),
            online_payment("s2", "5000"),
            online_payment("s3", "2000"),
        ]
        requests = [
            payout("p1", "4000", "PAID", ago(days=9)),
            payout("p2", "1500", "REQUESTED", ago(days=1)),
            payout("p3", "800", "REJECTED", ago(days=5)),
        ]
        setup(mock_db, sessions, payments, requests)

        data = therapist_client.get(PATH).json()

        # s4 has no online payment: collected in hand, counted but never withdrawable.
        assert data["cashEarned"] == 3000
        assert data["totalEarned"] == 18000
        assert data["onHold"] == 2000
        assert data["withdrawn"] == 4000
        assert data["inProgress"] == 1500
        assert data["available"] == 9500
        assert (
            data["totalEarned"] - data["cashEarned"]
            == data["withdrawn"] + data["inProgress"] + data["available"]
        )

    def test_the_chart_counts_released_and_held_money_by_nepal_month(self, therapist_client, mock_db):
        now = datetime.now(UTC)
        setup(
            mock_db,
            [completed("s1", 1000.0, now - timedelta(hours=1))],
            [online_payment("s1", "1000")],
        )

        monthly = therapist_client.get(PATH).json()["monthly"]

        this_month = to_nepal(now).strftime("%Y-%m")
        assert monthly[-1] == {
            "month": this_month, "amount": 1000, "partial": True, "bonus": 0, "cash": 0
        }

    def test_amounts_are_json_numbers_with_two_decimals_at_most(self, therapist_client, mock_db):
        setup(
            mock_db,
            [completed("s1", 1234.56, ago(days=20))],
            [online_payment("s1", "1234.56")],
            [payout("p1", "100.10", "PAID", ago(days=9))],
        )

        data = therapist_client.get(PATH).json()

        assert data["totalEarned"] == 1234.56
        assert data["withdrawn"] == 100.1
        assert data["available"] == 1134.46
        assert data["recentPayouts"][0]["amount"] == 100.1

    def test_recent_payouts_are_the_newest_three_in_the_contract_shape(self, therapist_client, mock_db):
        requests = [payout(f"p{i}", "1000", "PAID", ago(days=i), reference=f"PO-000{i}") for i in range(1, 6)]
        setup(mock_db, requests=requests)

        recent = therapist_client.get(PATH).json()["recentPayouts"]

        assert [p["id"] for p in recent] == ["p1", "p2", "p3"]
        assert set(recent[0]) == {
            "id", "reference", "amount", "status", "displayStatus", "account",
            "requestedAt", "approvedAt", "paidAt", "rejectedAt", "rejectReason", "paidReference",
        }
        assert recent[0]["account"] == {"type": "ESEWA", "label": "eSewa", "maskedNumber": "98•••••210"}

    def test_requested_and_approved_both_display_as_in_progress(self, therapist_client, mock_db):
        requests = [
            payout("p1", "1000", "REQUESTED", ago(days=1)),
            payout("p2", "1000", "APPROVED", ago(days=2)),
            payout("p3", "1000", "PAID", ago(days=3)),
            payout("p4", "1000", "REJECTED", ago(days=4)),
        ]
        setup(mock_db, requests=requests)

        recent = therapist_client.get(PATH).json()["recentPayouts"]
        assert [(p["status"], p["displayStatus"]) for p in recent] == [
            ("REQUESTED", "IN_PROGRESS"),
            ("APPROVED", "IN_PROGRESS"),
            ("PAID", "PAID"),
        ]

    def test_the_full_account_number_is_never_returned(self, therapist_client, mock_db):
        setup(mock_db, requests=[payout("p1", "1000", "PAID", ago(days=1))])
        assert "9841234210" not in therapist_client.get(PATH).text

    def test_every_query_is_scoped_to_the_caller(self, therapist_client, mock_db):
        setup(mock_db, [completed("s1", 1000.0, ago(days=20))], [online_payment("s1", "1000")])

        therapist_client.get(PATH)

        assert mock_db.session.find_many.call_args.kwargs["where"] == {
            "therapistId": "therapist-1",
            "status": "COMPLETED",
        }
        assert mock_db.payment.find_many.call_args.kwargs["where"]["OR"] == [
            {"sessionId": {"in": ["s1"]}}
        ]
        assert mock_db.payoutrequest.find_many.call_args.kwargs["where"] == {"therapistId": "therapist-1"}

    def test_no_session_means_no_payment_query(self, therapist_client, mock_db):
        setup(mock_db)
        therapist_client.get(PATH)
        mock_db.payment.find_many.assert_not_called()

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.get(PATH).status_code == 403
