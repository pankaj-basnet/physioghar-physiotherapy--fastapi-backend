from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.payouts import payout_timeline

LIST = "/api/v1/therapist/payouts"
THERAPIST = SimpleNamespace(id="therapist-1", name="Dr. Therapist")
BASE = datetime(2026, 11, 5, 10, 10, tzinfo=UTC)


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def row(pid, status="REQUESTED", amount="1000", days=1, **overrides):
    values = {
        "id": pid,
        "reference": f"PO-{pid[-4:].zfill(4)}",
        "therapistId": "therapist-1",
        "accountId": "acc-1",
        "accountType": "ESEWA",
        "accountLabel": "eSewa",
        "accountNumber": "9841234210",
        "accountBankName": None,
        "amount": Decimal(amount),
        "status": status,
        "idempotencyKey": f"key-{pid}",
        "requestedAt": ago(days=days),
        "approvedAt": None,
        "paidAt": None,
        "rejectedAt": None,
        "rejectReason": None,
        "paidReference": None,
    }
    return SimpleNamespace(**{**values, **overrides})


def earn(mock_db, fee):
    session = SimpleNamespace(
        id="s1", therapistId="therapist-1", status="COMPLETED", fee=fee, endedAt=ago(days=40), date=ago(days=40)
    )
    payment = SimpleNamespace(
        sessionId="s1", status="COMPLETED", method="ESEWA", provider="esewa",
        amount=Decimal(str(fee)), amountRefunded=Decimal(0), paidAt=ago(days=40),
    )
    mock_db.session.find_many.return_value = [session]
    mock_db.payment.find_many.return_value = [payment]


@pytest.fixture(autouse=True)
def _therapist(mock_db):
    mock_db.therapist.find_unique.return_value = THERAPIST
    mock_db.payoutrequest.find_many.return_value = []


class TestTimeline:
    def steps(self, request):
        return [(t["step"], t["state"]) for t in payout_timeline(request)]

    def test_requested_waits_for_the_payout_team(self):
        request = row("p1", "REQUESTED", requestedAt=BASE)

        assert self.steps(request) == [
            ("REQUESTED", "done"),
            ("APPROVED", "waiting"),
            ("SENDING", "waiting"),
            ("PAID", "waiting"),
        ]
        assert payout_timeline(request)[0]["at"] == BASE
        assert [t["at"] for t in payout_timeline(request)[1:]] == [None, None, None]

    def test_approved_is_being_sent(self):
        approved = BASE + timedelta(hours=1)
        request = row("p1", "APPROVED", requestedAt=BASE, approvedAt=approved)

        assert self.steps(request) == [
            ("REQUESTED", "done"),
            ("APPROVED", "done"),
            ("SENDING", "current"),
            ("PAID", "waiting"),
        ]
        assert payout_timeline(request)[1]["at"] == approved

    def test_paid_is_all_done(self):
        paid = BASE + timedelta(days=1)
        request = row("p1", "PAID", requestedAt=BASE, approvedAt=BASE + timedelta(hours=1), paidAt=paid)

        assert self.steps(request) == [
            ("REQUESTED", "done"),
            ("APPROVED", "done"),
            ("SENDING", "done"),
            ("PAID", "done"),
        ]
        assert payout_timeline(request)[3]["at"] == paid

    def test_rejected_before_approval_has_no_approval_or_sending(self):
        rejected = BASE + timedelta(hours=2)
        request = row("p1", "REJECTED", requestedAt=BASE, rejectedAt=rejected)

        assert self.steps(request) == [("REQUESTED", "done"), ("REJECTED", "done")]
        assert payout_timeline(request)[1]["at"] == rejected

    def test_rejected_after_approval_keeps_the_approval(self):
        request = row(
            "p1", "REJECTED", requestedAt=BASE, approvedAt=BASE + timedelta(hours=1),
            rejectedAt=BASE + timedelta(hours=3),
        )

        assert self.steps(request) == [
            ("REQUESTED", "done"),
            ("APPROVED", "done"),
            ("REJECTED", "done"),
        ]


class TestList:
    def test_items_counts_totals_and_cursor_in_the_contract_shape(self, therapist_client, mock_db):
        earn(mock_db, 20000.0)
        mock_db.payoutrequest.find_many.return_value = [
            row("p4", "REQUESTED", "1500", days=1),
            row("p3", "APPROVED", "1000", days=2),
            row("p2", "PAID", "4000", days=3),
            row("p1", "REJECTED", "2000", days=4),
        ]

        data = therapist_client.get(LIST).json()

        assert [i["id"] for i in data["items"]] == ["p4", "p3", "p2", "p1"]
        assert data["counts"] == {"all": 4, "inProgress": 2, "paid": 1, "rejected": 1}
        assert data["totalPaidOut"] == 4000
        assert data["available"] == 20000 - 4000 - 2500
        assert data["nextCursor"] is None
        assert data["items"][0]["account"] == {"type": "ESEWA", "label": "eSewa", "maskedNumber": "98•••••210"}

    def test_the_full_number_is_never_returned(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row("p1")]
        assert "9841234210" not in therapist_client.get(LIST).text

    @pytest.mark.parametrize(
        "status, ids",
        [
            ("ALL", ["p4", "p3", "p2", "p1"]),
            ("IN_PROGRESS", ["p4", "p3"]),
            ("PAID", ["p2"]),
            ("REJECTED", ["p1"]),
        ],
    )
    def test_filters_by_display_status(self, therapist_client, mock_db, status, ids):
        mock_db.payoutrequest.find_many.return_value = [
            row("p4", "REQUESTED", days=1),
            row("p3", "APPROVED", days=2),
            row("p2", "PAID", days=3),
            row("p1", "REJECTED", days=4),
        ]

        data = therapist_client.get(LIST, params={"status": status}).json()

        assert [i["id"] for i in data["items"]] == ids
        assert data["counts"]["all"] == 4

    def test_an_unknown_status_is_422(self, therapist_client):
        assert therapist_client.get(LIST, params={"status": "DONE"}).status_code == 422

    def test_pages_with_a_cursor(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row(f"p{i}", "PAID", days=i) for i in range(1, 6)]

        first = therapist_client.get(LIST, params={"limit": 2}).json()
        second = therapist_client.get(LIST, params={"limit": 2, "cursor": first["nextCursor"]}).json()
        third = therapist_client.get(LIST, params={"limit": 2, "cursor": second["nextCursor"]}).json()

        assert [i["id"] for i in first["items"]] == ["p1", "p2"]
        assert [i["id"] for i in second["items"]] == ["p3", "p4"]
        assert [i["id"] for i in third["items"]] == ["p5"]
        assert third["nextCursor"] is None
        assert first["counts"]["all"] == 5

    def test_the_cursor_works_inside_a_filter(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [
            row("p5", "PAID", days=1), row("p4", "REJECTED", days=2),
            row("p3", "PAID", days=3), row("p2", "REJECTED", days=4), row("p1", "PAID", days=5),
        ]

        first = therapist_client.get(LIST, params={"status": "PAID", "limit": 2}).json()
        second = therapist_client.get(
            LIST, params={"status": "PAID", "limit": 2, "cursor": first["nextCursor"]}
        ).json()

        assert [i["id"] for i in first["items"]] == ["p5", "p3"]
        assert [i["id"] for i in second["items"]] == ["p1"]

    def test_an_unknown_cursor_is_400(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row("p1")]
        assert therapist_client.get(LIST, params={"cursor": "nope"}).status_code == 400

    @pytest.mark.parametrize("limit", [0, 101])
    def test_limit_is_bounded(self, therapist_client, limit):
        assert therapist_client.get(LIST, params={"limit": limit}).status_code == 422

    def test_only_the_callers_requests_are_read(self, therapist_client, mock_db):
        therapist_client.get(LIST)
        where = mock_db.payoutrequest.find_many.call_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1"}

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.get(LIST).status_code == 403


class TestDetail:
    def test_returns_the_request_with_its_timeline(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = row(
            "p1", "APPROVED", requestedAt=BASE, approvedAt=BASE + timedelta(hours=1)
        )

        response = therapist_client.get(f"{LIST}/p1")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "p1"
        assert data["displayStatus"] == "IN_PROGRESS"
        assert [(t["step"], t["state"]) for t in data["timeline"]] == [
            ("REQUESTED", "done"),
            ("APPROVED", "done"),
            ("SENDING", "current"),
            ("PAID", "waiting"),
        ]
        assert data["timeline"][0]["at"] == "2026-11-05T10:10:00Z"
        assert data["timeline"][2]["at"] is None
        assert "9841234210" not in response.text

    def test_a_rejection_shows_its_reason(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = row(
            "p1", "REJECTED", rejectedAt=BASE, rejectReason="The eSewa name did not match"
        )

        data = therapist_client.get(f"{LIST}/p1").json()

        assert data["rejectReason"] == "The eSewa name did not match"
        assert data["timeline"][-1]["step"] == "REJECTED"

    def test_a_paid_request_carries_its_reference(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = row(
            "p1", "PAID", approvedAt=BASE, paidAt=BASE, paidReference="TXN-778"
        )

        assert therapist_client.get(f"{LIST}/p1").json()["paidReference"] == "TXN-778"

    def test_only_the_owner_can_read_it(self, therapist_client, mock_db):
        mock_db.payoutrequest.find_first.return_value = None

        response = therapist_client.get(f"{LIST}/someone-elses")

        assert response.status_code == 404
        where = mock_db.payoutrequest.find_first.call_args.kwargs["where"]
        assert where == {"id": "someone-elses", "therapistId": "therapist-1"}

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.get(f"{LIST}/p1").status_code == 403
