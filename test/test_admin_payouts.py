from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

PATH = "/api/v1/admin/payout-requests"
REQUESTED_AT = datetime(2026, 11, 12, 10, 10, tzinfo=UTC)
THERAPIST_USER = SimpleNamespace(
    id="therapist-user-1", name="Anita Sharma", email="anita@example.com", phone="9801112223"
)
THERAPIST = SimpleNamespace(
    id="therapist-1", userId="therapist-user-1", name="Dr. Anita Sharma", user=THERAPIST_USER
)


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def row(pid="po-1", status="REQUESTED", amount="10000", **overrides):
    values = {
        "id": pid,
        "reference": "PO-0419",
        "therapistId": "therapist-1",
        "therapist": THERAPIST,
        "accountId": "acc-1",
        "accountType": "ESEWA",
        "accountLabel": "eSewa",
        "accountNumber": "9841234210",
        "accountBankName": None,
        "amount": Decimal(amount),
        "status": status,
        "idempotencyKey": f"key-{pid}",
        "requestedAt": REQUESTED_AT,
        "approvedAt": None,
        "approvedBy": None,
        "paidAt": None,
        "paidBy": None,
        "paidReference": None,
        "rejectedAt": None,
        "rejectedBy": None,
        "rejectReason": None,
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
def _database(mock_db):
    mock_db.payoutrequest.find_many.return_value = []
    mock_db.payoutrequest.find_unique.return_value = row()
    mock_db.user.find_many.return_value = []
    mock_db.session.find_many.return_value = []
    mock_db.payment.find_many.return_value = []
    mock_db.notificationtemplate.find_many.return_value = []
    mock_db.notificationtypesetting.find_many.return_value = []


class TestQueue:
    def test_lists_requests_in_the_contract_shape(self, admin_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row()]

        response = admin_client.get(PATH)

        assert response.status_code == 200
        item = response.json()["items"][0]
        assert item == {
            "id": "po-1",
            "reference": "PO-0419",
            "therapist": {"id": "therapist-1", "name": "Anita Sharma", "email": "anita@example.com"},
            "amount": 10000,
            "status": "REQUESTED",
            "accountType": "ESEWA",
            "accountLabel": "eSewa",
            "maskedNumber": "98•••••210",
            "requestedAt": "2026-11-12T10:10:00Z",
        }
        assert response.json()["nextCursor"] is None

    def test_the_list_never_carries_the_full_number(self, admin_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row()]
        assert "9841234210" not in admin_client.get(PATH).text

    def test_counts_per_status(self, admin_client, mock_db):
        totals = {"REQUESTED": 3, "APPROVED": 2, "PAID": 7, "REJECTED": 1}

        async def count(where=None):
            status = (where or {}).get("status")
            return totals[status] if status else sum(totals.values())

        mock_db.payoutrequest.count.side_effect = count

        counts = admin_client.get(PATH).json()["counts"]

        assert counts == {"all": 13, "requested": 3, "approved": 2, "paid": 7, "rejected": 1}

    def test_status_filter(self, admin_client, mock_db):
        admin_client.get(PATH, params={"status": "APPROVED"})

        where = mock_db.payoutrequest.find_many.call_args.kwargs["where"]
        assert where == {"status": "APPROVED"}

    def test_all_is_no_filter(self, admin_client, mock_db):
        admin_client.get(PATH, params={"status": "ALL"})
        assert mock_db.payoutrequest.find_many.call_args.kwargs["where"] == {}

    def test_unknown_status_is_422(self, admin_client):
        assert admin_client.get(PATH, params={"status": "DONE"}).status_code == 422

    def test_search_matches_reference_or_therapist_name(self, admin_client, mock_db):
        admin_client.get(PATH, params={"search": " anita "})

        where = mock_db.payoutrequest.find_many.call_args.kwargs["where"]
        assert where == {
            "OR": [
                {"reference": {"contains": "anita", "mode": "insensitive"}},
                {"therapist": {"is": {"name": {"contains": "anita", "mode": "insensitive"}}}},
                {"therapist": {"is": {"user": {"is": {"name": {"contains": "anita", "mode": "insensitive"}}}}}},
            ]
        }

    def test_search_applies_to_the_counts_too(self, admin_client, mock_db):
        admin_client.get(PATH, params={"search": "PO-04"})

        wheres = [c.kwargs["where"] for c in mock_db.payoutrequest.count.call_args_list]
        assert len(wheres) == 5
        assert all("OR" in w for w in wheres)

    def test_pages_with_a_cursor_newest_first(self, admin_client, mock_db):
        mock_db.payoutrequest.find_many.return_value = [row("a"), row("b"), row("c")]

        data = admin_client.get(PATH, params={"limit": 2}).json()

        assert [i["id"] for i in data["items"]] == ["a", "b"]
        assert data["nextCursor"] == "b"
        kwargs = mock_db.payoutrequest.find_many.call_args.kwargs
        assert kwargs["take"] == 3
        assert kwargs["order"] == [{"requestedAt": "desc"}, {"id": "desc"}]
        assert "cursor" not in kwargs

        admin_client.get(PATH, params={"limit": 2, "cursor": "b"})
        kwargs = mock_db.payoutrequest.find_many.call_args.kwargs
        assert kwargs["cursor"] == {"id": "b"} and kwargs["skip"] == 1

    def test_the_therapist_is_loaded_with_the_page(self, admin_client, mock_db):
        admin_client.get(PATH)
        assert mock_db.payoutrequest.find_many.call_args.kwargs["include"] == {
            "therapist": {"include": {"user": True}}
        }

    def test_a_therapist_is_refused(self, therapist_client):
        assert therapist_client.get(PATH).status_code == 403

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.get(PATH).status_code == 403


class TestDetail:
    def test_carries_the_full_account_the_therapist_and_her_balance(self, admin_client, mock_db):
        earn(mock_db, 20000.0)
        mock_db.payoutrequest.find_unique.return_value = row(amount="3000")
        mock_db.payoutrequest.find_many.return_value = [
            row(amount="3000"),
            row("po-0", "PAID", "5000"),
        ]

        response = admin_client.get(f"{PATH}/po-1")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "po-1" and data["reference"] == "PO-0419"
        assert data["amount"] == 3000
        assert data["displayStatus"] == "IN_PROGRESS"
        assert data["account"] == {
            "type": "ESEWA", "label": "eSewa", "number": "9841234210", "bankName": None,
        }
        assert data["therapist"] == {
            "id": "therapist-1",
            "name": "Anita Sharma",
            "email": "anita@example.com",
            "phone": "9801112223",
            "profileName": "Dr. Anita Sharma",
        }
        assert data["therapistBalance"] == {
            "available": 12000, "totalEarned": 20000, "withdrawn": 5000, "inProgress": 3000,
        }

    def test_a_bank_account_shows_its_bank(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = row(
            accountType="BANK", accountLabel="NIC Asia", accountNumber="001234563921",
            accountBankName="NIC Asia",
        )

        account = admin_client.get(f"{PATH}/po-1").json()["account"]

        assert account == {
            "type": "BANK", "label": "NIC Asia", "number": "001234563921", "bankName": "NIC Asia",
        }

    def test_names_the_admins_who_acted(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = row(
            status="PAID", approvedBy="admin-1", approvedAt=REQUESTED_AT,
            paidBy="admin-2", paidAt=REQUESTED_AT, paidReference="TXN-778",
        )
        mock_db.user.find_many.return_value = [
            SimpleNamespace(id="admin-1", name="Test Admin"),
            SimpleNamespace(id="admin-2", name="Second Admin"),
        ]

        data = admin_client.get(f"{PATH}/po-1").json()

        assert data["approvedBy"] == {"id": "admin-1", "name": "Test Admin"}
        assert data["paidBy"] == {"id": "admin-2", "name": "Second Admin"}
        assert data["rejectedBy"] is None
        assert data["paidReference"] == "TXN-778"

    def test_unknown_request_is_404(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = None
        assert admin_client.get(f"{PATH}/nope").status_code == 404

    def test_a_therapist_is_refused(self, therapist_client):
        assert therapist_client.get(f"{PATH}/po-1").status_code == 403


class TestApprove:
    def test_moves_requested_to_approved_and_audits(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.side_effect = [
            row(), row(status="APPROVED", approvedBy="admin-1", approvedAt=REQUESTED_AT),
        ]

        response = admin_client.post(f"{PATH}/po-1/approve")

        assert response.status_code == 200
        assert response.json()["status"] == "APPROVED"
        call = mock_db.payoutrequest.update_many.call_args.kwargs
        assert call["where"] == {"id": "po-1", "status": "REQUESTED"}
        assert call["data"]["status"] == "APPROVED"
        assert call["data"]["approvedBy"] == "admin-1"
        assert call["data"]["approvedAt"] is not None
        audit = mock_db.activitylog.create.call_args.kwargs["data"]
        assert (audit["adminId"], audit["action"], audit["targetType"], audit["targetId"]) == (
            "admin-1", "APPROVE_PAYOUT", "PayoutRequest", "po-1",
        )

    def test_an_already_decided_request_is_a_conflict_and_not_audited(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.return_value = 0

        response = admin_client.post(f"{PATH}/po-1/approve")

        assert response.status_code == 409
        assert response.json()["detail"] == "Payout is no longer requested"
        mock_db.activitylog.create.assert_not_called()

    def test_two_admins_cannot_both_win(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.side_effect = [1, 0]

        first = admin_client.post(f"{PATH}/po-1/approve")
        second = admin_client.post(f"{PATH}/po-1/approve")

        assert (first.status_code, second.status_code) == (200, 409)
        assert mock_db.activitylog.create.call_count == 1

    def test_unknown_request_is_404(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = None

        assert admin_client.post(f"{PATH}/nope/approve").status_code == 404
        mock_db.payoutrequest.update_many.assert_not_called()

    def test_a_therapist_is_refused(self, therapist_client, mock_db):
        assert therapist_client.post(f"{PATH}/po-1/approve").status_code == 403
        mock_db.payoutrequest.update_many.assert_not_called()


class TestMarkPaid:
    def test_moves_approved_to_paid_with_the_reference(self, admin_client, mock_db):
        response = admin_client.post(f"{PATH}/po-1/mark-paid", json={"paidReference": "  TXN-778 "})

        assert response.status_code == 200
        call = mock_db.payoutrequest.update_many.call_args.kwargs
        assert call["where"] == {"id": "po-1", "status": "APPROVED"}
        assert call["data"]["status"] == "PAID"
        assert call["data"]["paidReference"] == "TXN-778"
        assert call["data"]["paidBy"] == "admin-1"
        assert call["data"]["paidAt"] is not None
        audit = mock_db.activitylog.create.call_args.kwargs["data"]
        assert audit["action"] == "MARK_PAYOUT_PAID"

    @pytest.mark.parametrize("payload", [None, {}, {"paidReference": ""}, {"paidReference": "   "}])
    def test_the_reference_is_optional(self, admin_client, mock_db, payload):
        response = admin_client.post(f"{PATH}/po-1/mark-paid", json=payload)

        assert response.status_code == 200
        assert mock_db.payoutrequest.update_many.call_args.kwargs["data"]["paidReference"] is None

    def test_a_hundred_characters_is_the_limit(self, admin_client, mock_db):
        assert admin_client.post(f"{PATH}/po-1/mark-paid", json={"paidReference": "x" * 100}).status_code == 200
        assert admin_client.post(f"{PATH}/po-1/mark-paid", json={"paidReference": "x" * 101}).status_code == 422

    def test_a_request_not_yet_approved_is_a_conflict(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.return_value = 0

        response = admin_client.post(f"{PATH}/po-1/mark-paid", json={})

        assert response.status_code == 409
        assert response.json()["detail"] == "Payout must be approved first"
        mock_db.activitylog.create.assert_not_called()

    def test_unknown_request_is_404(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = None
        assert admin_client.post(f"{PATH}/nope/mark-paid", json={}).status_code == 404

    def test_a_therapist_is_refused(self, therapist_client):
        assert therapist_client.post(f"{PATH}/po-1/mark-paid", json={}).status_code == 403


class TestReject:
    def test_rejects_a_requested_or_approved_request_with_a_reason(self, admin_client, mock_db):
        response = admin_client.post(f"{PATH}/po-1/reject", json={"reason": "  Name did not match  "})

        assert response.status_code == 200
        call = mock_db.payoutrequest.update_many.call_args.kwargs
        assert call["where"] == {"id": "po-1", "status": {"in": ["REQUESTED", "APPROVED"]}}
        assert call["data"]["status"] == "REJECTED"
        assert call["data"]["rejectReason"] == "Name did not match"
        assert call["data"]["rejectedBy"] == "admin-1"
        assert call["data"]["rejectedAt"] is not None
        audit = mock_db.activitylog.create.call_args.kwargs["data"]
        assert audit["action"] == "REJECT_PAYOUT"

    @pytest.mark.parametrize(
        "payload", [None, {}, {"reason": ""}, {"reason": "nope"}, {"reason": "    "}, {"reason": "x" * 301}]
    )
    def test_a_reason_of_five_to_three_hundred_characters_is_required(self, admin_client, mock_db, payload):
        assert admin_client.post(f"{PATH}/po-1/reject", json=payload).status_code == 422
        mock_db.payoutrequest.update_many.assert_not_called()

    def test_the_limits_of_the_reason(self, admin_client):
        assert admin_client.post(f"{PATH}/po-1/reject", json={"reason": "x" * 5}).status_code == 200
        assert admin_client.post(f"{PATH}/po-1/reject", json={"reason": "x" * 300}).status_code == 200

    def test_a_paid_or_rejected_request_cannot_be_rejected(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.return_value = 0

        response = admin_client.post(f"{PATH}/po-1/reject", json={"reason": "Too late for that"})

        assert response.status_code == 409
        mock_db.activitylog.create.assert_not_called()

    def test_the_audit_entry_never_holds_an_account_number(self, admin_client, mock_db):
        admin_client.post(f"{PATH}/po-1/reject", json={"reason": "Name did not match"})

        assert "9841234210" not in str(mock_db.activitylog.create.call_args.kwargs["data"])

    def test_unknown_request_is_404(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = None
        assert admin_client.post(f"{PATH}/nope/reject", json={"reason": "No such request"}).status_code == 404

    def test_a_therapist_is_refused(self, therapist_client):
        assert therapist_client.post(f"{PATH}/po-1/reject", json={"reason": "Trying my luck"}).status_code == 403


def feed(mock_db):
    return [c.kwargs["data"] for c in mock_db.notification.create.call_args_list]


class TestTherapistIsTold:
    def test_approval_writes_the_feed_notice(self, admin_client, mock_db):
        admin_client.post(f"{PATH}/po-1/approve")

        (notice,) = feed(mock_db)
        assert notice["userId"] == "therapist-user-1"
        assert notice["type"] == "PAYOUT_APPROVED"
        assert notice["refType"] == "PAYOUT" and notice["refId"] == "po-1"
        assert "PO-0419" in notice["body"] and "Rs 10,000" in notice["body"]

    def test_marking_paid_writes_the_feed_notice(self, admin_client, mock_db):
        admin_client.post(f"{PATH}/po-1/mark-paid", json={})

        assert [n["type"] for n in feed(mock_db)] == ["PAYOUT_PAID"]

    def test_rejection_carries_the_reason(self, admin_client, mock_db):
        mock_db.payoutrequest.find_unique.return_value = row(
            status="REJECTED", rejectReason="Name did not match"
        )

        admin_client.post(f"{PATH}/po-1/reject", json={"reason": "Name did not match"})

        (notice,) = feed(mock_db)
        assert notice["type"] == "PAYOUT_REJECTED"
        assert "Name did not match" in notice["body"]

    def test_a_lost_race_tells_nobody(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.return_value = 0

        admin_client.post(f"{PATH}/po-1/approve")
        admin_client.post(f"{PATH}/po-1/mark-paid", json={})
        admin_client.post(f"{PATH}/po-1/reject", json={"reason": "Too late for that"})

        assert feed(mock_db) == []

    def test_two_admins_approving_tell_the_therapist_once(self, admin_client, mock_db):
        mock_db.payoutrequest.update_many.side_effect = [1, 0]

        admin_client.post(f"{PATH}/po-1/approve")
        admin_client.post(f"{PATH}/po-1/approve")

        assert len(feed(mock_db)) == 1

    def test_a_feed_failure_does_not_fail_the_decision(self, admin_client, mock_db):
        mock_db.notification.create.side_effect = RuntimeError("down")

        assert admin_client.post(f"{PATH}/po-1/approve").status_code == 200


class _Transaction:
    """A `db.tx()` with its own handle that remembers how the block ended."""

    def __init__(self):
        self.handle = MagicMock()
        self.handle.payoutrequest.update_many = AsyncMock(return_value=1)
        self.handle.activitylog.create = AsyncMock()
        self.ended_with = "still open"

    async def __aenter__(self):
        return self.handle

    async def __aexit__(self, exc_type, *_):
        self.ended_with = exc_type
        return False


class TestTransitionAndAuditAreOneTransaction:
    @pytest.fixture
    def tx(self, mock_db):
        mock_db.payoutrequest.find_unique.side_effect = [
            row(), row(status="APPROVED", approvedBy="admin-1", approvedAt=REQUESTED_AT),
        ]
        transaction = _Transaction()
        mock_db.tx = MagicMock(return_value=transaction)
        return transaction

    def test_the_status_change_and_the_audit_row_share_the_transaction(self, admin_client, mock_db, tx):
        response = admin_client.post(f"{PATH}/po-1/approve")

        assert response.status_code == 200
        tx.handle.payoutrequest.update_many.assert_awaited_once()
        tx.handle.activitylog.create.assert_awaited_once()
        mock_db.payoutrequest.update_many.assert_not_awaited()
        mock_db.activitylog.create.assert_not_awaited()
        assert tx.ended_with is None

    def test_a_failed_audit_write_rolls_the_transition_back(self, admin_client, mock_db, tx):
        tx.handle.activitylog.create.side_effect = RuntimeError("audit down")

        with pytest.raises(RuntimeError, match="audit down"):
            admin_client.post(f"{PATH}/po-1/approve")

        assert tx.ended_with is RuntimeError
        mock_db.payoutrequest.update_many.assert_not_awaited()

    def test_a_lost_race_writes_nothing(self, admin_client, mock_db, tx):
        tx.handle.payoutrequest.update_many.return_value = 0

        response = admin_client.post(f"{PATH}/po-1/approve")

        assert response.status_code == 409
        tx.handle.activitylog.create.assert_not_awaited()
