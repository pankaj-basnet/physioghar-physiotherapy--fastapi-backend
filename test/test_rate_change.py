"""SCRUM-152: a therapist asks for a new session rate and an admin decides.

The rate is the therapist's price, charged to patients from the next booking.
An approved therapist can no longer write it through the profile routes.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prisma.errors import UniqueViolationError

from app import get_current_user, get_current_user_lenient
from app.services.rate_change import MAX_RATE, MIN_RATE

from .conftest import (
    MOCK_ADMIN,
    MOCK_THERAPIST_PROFILE,
    MOCK_THERAPIST_USER,
    NOW,
    _test_app,
)

PATH = "/api/v1/rate-change"
USER = SimpleNamespace(email="anita@example.com")
THERAPIST = SimpleNamespace(
    **{
        **vars(MOCK_THERAPIST_PROFILE),
        "price": 1500.0,
        "user": USER,
        "licenseNumber": "NMC-1",
        "mediaUrls": None,
        "listingType": "BOOKABLE",
        "latitude": None,
        "longitude": None,
        "serviceRadiusKm": None,
    }
)


def request_row(rid="rc-1", status="PENDING", rate_from=1500.0, rate_to=2000.0, **over):
    values = {
        "id": rid,
        "therapistId": "therapist-1",
        "therapist": THERAPIST,
        "rateFrom": rate_from,
        "rateTo": rate_to,
        "reason": "More experience",
        "reasonCode": "MORE_EXPERIENCE",
        "details": None,
        "status": status,
        "adminNotes": None,
        "createdAt": NOW,
        "updatedAt": NOW,
        "decidedAt": None,
        "decidedBy": None,
    }
    return SimpleNamespace(**{**values, **over})


@pytest.fixture(autouse=True)
def _database(mock_db):
    mock_db.therapist.find_unique.return_value = THERAPIST
    mock_db.ratechangerequest.find_first.return_value = None
    mock_db.ratechangerequest.create.side_effect = lambda data: request_row(
        rate_to=data["rateTo"], reason=data["reason"],
        reasonCode=data["reasonCode"], details=data["details"],
    )
    mock_db.ratechangerequest.find_many.return_value = []
    mock_db.notificationtemplate.find_many.return_value = []
    mock_db.notificationtypesetting.find_many.return_value = []


def body(rate_to=2000, **over):
    return {"rate_to": rate_to, "reasonCode": "MORE_EXPERIENCE", **over}


def detail(response):
    return response.json()["detail"]


class TestCreate:
    def test_a_request_is_stored_pending_with_the_current_rate(
        self, therapist_client, mock_db
    ):
        response = therapist_client.post(PATH, json=body(2000))

        assert response.status_code == 201
        data = mock_db.ratechangerequest.create.call_args.kwargs["data"]
        assert data["rateFrom"] == 1500.0
        assert data["rateTo"] == 2000.0
        assert data["status"] == "PENDING"
        assert data["therapistId"] == "therapist-1"
        assert response.json()["status"] == "PENDING"

    def test_the_reason_chip_and_details_are_kept_and_summarised(
        self, therapist_client, mock_db
    ):
        therapist_client.post(
            PATH, json=body(2000, reasonCode="NEW_CERTIFICATION", details="  Added ESP  ")
        )

        data = mock_db.ratechangerequest.create.call_args.kwargs["data"]
        assert data["reasonCode"] == "NEW_CERTIFICATION"
        assert data["details"] == "Added ESP"
        assert data["reason"] == "New certification: Added ESP"

    def test_a_lower_rate_is_allowed(self, therapist_client):
        assert therapist_client.post(PATH, json=body(1200)).status_code == 201

    def test_the_same_rate_is_refused(self, therapist_client, mock_db):
        response = therapist_client.post(PATH, json=body(1500))

        assert response.status_code == 400
        assert detail(response)["code"] == "RATE_UNCHANGED"
        mock_db.ratechangerequest.create.assert_not_awaited()

    @pytest.mark.parametrize("rate", [MIN_RATE - 1, MAX_RATE + 1, 0, -500])
    def test_a_rate_outside_the_bounds_is_refused_with_them(
        self, therapist_client, mock_db, rate
    ):
        response = therapist_client.post(PATH, json=body(rate))

        assert response.status_code == 422
        assert detail(response)["code"] == "RATE_OUT_OF_RANGE"
        assert (detail(response)["min"], detail(response)["max"]) == (MIN_RATE, MAX_RATE)
        mock_db.ratechangerequest.create.assert_not_awaited()

    def test_the_bounds_themselves_are_accepted(self, therapist_client):
        assert therapist_client.post(PATH, json=body(MIN_RATE)).status_code == 201

    def test_a_rate_with_paise_is_refused(self, therapist_client):
        response = therapist_client.post(PATH, json=body(1750.5))

        assert response.status_code == 422
        assert detail(response)["code"] == "RATE_NOT_WHOLE"

    def test_details_of_300_characters_pass_and_301_do_not(
        self, therapist_client, mock_db
    ):
        assert therapist_client.post(PATH, json=body(2000, details="a" * 300)).status_code == 201

        response = therapist_client.post(PATH, json=body(2100, details="a" * 301))

        assert response.status_code == 422
        assert detail(response)["code"] == "DETAILS_TOO_LONG"

    def test_control_characters_are_stripped_from_details(
        self, therapist_client, mock_db
    ):
        therapist_client.post(PATH, json=body(2000, details="Ten\x00 years\x07 now\nsolid"))

        data = mock_db.ratechangerequest.create.call_args.kwargs["data"]
        assert data["details"] == "Ten years now\nsolid"

    def test_other_needs_details(self, therapist_client, mock_db):
        response = therapist_client.post(PATH, json=body(2000, reasonCode="OTHER", details="short"))

        assert response.status_code == 422
        assert detail(response)["code"] == "DETAILS_REQUIRED"

    def test_other_with_details_is_accepted(self, therapist_client):
        response = therapist_client.post(
            PATH, json=body(2000, reasonCode="OTHER", details="Moved to a larger clinic")
        )

        assert response.status_code == 201

    def test_an_unknown_reason_code_is_refused(self, therapist_client):
        assert therapist_client.post(PATH, json=body(2000, reasonCode="BECAUSE")).status_code == 422

    def test_legacy_free_text_is_accepted_without_a_code(self, therapist_client, mock_db):
        response = therapist_client.post(
            PATH, json={"rate_to": 2000, "reason": "Ten years of experience now"}
        )

        assert response.status_code == 201
        data = mock_db.ratechangerequest.create.call_args.kwargs["data"]
        assert data["reasonCode"] is None
        assert data["reason"] == "Ten years of experience now"

    def test_neither_a_code_nor_enough_free_text_is_refused(self, therapist_client):
        response = therapist_client.post(PATH, json={"rate_to": 2000, "reason": "too short"})

        assert response.status_code == 422
        assert detail(response)["code"] == "REASON_REQUIRED"

    def test_a_second_open_request_is_refused_with_the_first_id(
        self, therapist_client, mock_db
    ):
        mock_db.ratechangerequest.find_first.return_value = request_row("rc-open")

        response = therapist_client.post(PATH, json=body(2000))

        assert response.status_code == 409
        assert detail(response)["code"] == "REQUEST_ALREADY_PENDING"
        assert detail(response)["requestId"] == "rc-open"
        mock_db.ratechangerequest.create.assert_not_awaited()

    def test_a_race_lost_to_the_unique_index_is_the_same_conflict(
        self, therapist_client, mock_db
    ):
        mock_db.ratechangerequest.create.side_effect = UniqueViolationError(
            {"user_facing_error": {"meta": {}}}
        )

        response = therapist_client.post(PATH, json=body(2000))

        assert response.status_code == 409
        assert detail(response)["code"] == "REQUEST_ALREADY_PENDING"

    def test_admins_are_told_about_a_new_request(self, therapist_client, mock_db):
        therapist_client.post(PATH, json=body(2000))

        note = mock_db.adminnotification.create.call_args.kwargs["data"]
        assert note["category"] == "rate"
        assert "Rs 1,500 -> Rs 2,000" in note["message"]
        assert note["actionId"] == "rc-1"

    def test_a_patient_cannot_ask(self, patient_client):
        assert patient_client.post(PATH, json=body(2000)).status_code == 403

    def test_a_therapist_without_a_profile_row_gets_404(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        assert therapist_client.post(PATH, json=body(2000)).status_code == 404


class TestCurrent:
    def test_returns_the_rate_the_bounds_and_nothing_open(self, therapist_client):
        response = therapist_client.get(f"{PATH}/current")

        assert response.status_code == 200
        assert response.json() == {
            "currentRate": 1500.0,
            "minRate": MIN_RATE,
            "maxRate": MAX_RATE,
            "pending": None,
            "lastDecision": None,
        }

    def test_returns_the_open_request(self, therapist_client, mock_db):
        mock_db.ratechangerequest.find_first.side_effect = [request_row("rc-open"), None]

        pending = therapist_client.get(f"{PATH}/current").json()["pending"]

        assert pending["id"] == "rc-open"
        assert pending["rateTo"] == 2000.0

    def test_returns_a_recent_decision_with_the_admin_note(self, therapist_client, mock_db):
        decided = request_row(
            "rc-old", status="REJECTED", adminNotes="Too steep",
            decidedAt=datetime.now(UTC) - timedelta(days=2), updatedAt=datetime.now(UTC),
        )
        mock_db.ratechangerequest.find_first.side_effect = [None, decided]

        last = therapist_client.get(f"{PATH}/current").json()["lastDecision"]

        assert (last["status"], last["adminNotes"]) == ("REJECTED", "Too steep")

    def test_an_old_decision_is_not_news(self, therapist_client, mock_db):
        decided = request_row(
            status="APPROVED", decidedAt=datetime.now(UTC) - timedelta(days=30),
            updatedAt=datetime.now(UTC) - timedelta(days=30),
        )
        mock_db.ratechangerequest.find_first.side_effect = [None, decided]

        assert therapist_client.get(f"{PATH}/current").json()["lastDecision"] is None

    def test_a_patient_gets_403(self, patient_client):
        assert patient_client.get(f"{PATH}/current").status_code == 403


class TestListing:
    def test_a_therapist_lists_their_own_requests_only(self, therapist_client, mock_db):
        mock_db.ratechangerequest.find_many.return_value = [request_row()]

        response = therapist_client.get(PATH)

        assert response.status_code == 200
        where = mock_db.ratechangerequest.find_many.call_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1"}

    def test_the_admin_queue_carries_the_review_fields(self, admin_client, mock_db):
        mock_db.ratechangerequest.count.return_value = 1
        mock_db.ratechangerequest.find_many.return_value = [request_row()]

        response = admin_client.get(f"{PATH}?status=pending")

        item = response.json()["items"][0]
        assert response.json()["total"] == 1
        assert mock_db.ratechangerequest.find_many.call_args.kwargs["where"] == {"status": "PENDING"}
        assert item["therapistName"] == "Dr. Therapist"
        assert item["therapistEmail"] == "anita@example.com"
        assert item["percentChange"] == 33.3
        assert item["currentRate"] == 1500.0
        assert item["reasonCode"] == "MORE_EXPERIENCE"


class TestDecide:
    @pytest.fixture(autouse=True)
    def _pending(self, mock_db):
        mock_db.ratechangerequest.find_unique.return_value = request_row()

    def test_approving_sets_the_price_and_records_who_and_when(
        self, admin_client, mock_db
    ):
        response = admin_client.put(f"{PATH}/rc-1/approve", json={"adminNotes": "Fair"})

        assert response.status_code == 200
        flip = mock_db.ratechangerequest.update_many.call_args.kwargs
        assert flip["where"] == {"id": "rc-1", "status": "PENDING"}
        assert flip["data"]["status"] == "APPROVED"
        assert flip["data"]["adminNotes"] == "Fair"
        assert flip["data"]["decidedBy"] == MOCK_ADMIN.id
        assert flip["data"]["decidedAt"] is not None
        price = mock_db.therapist.update_many.call_args.kwargs
        assert price["where"] == {"id": "therapist-1", "price": 1500.0}
        assert price["data"] == {"price": 2000.0}

    def test_approving_audits_the_money_change(self, admin_client, mock_db):
        admin_client.put(f"{PATH}/rc-1/approve")

        entry = mock_db.activitylog.create.call_args.kwargs["data"]
        assert entry["action"] == "APPROVE_RATE_CHANGE"
        assert entry["targetId"] == "rc-1"
        assert entry["adminId"] == MOCK_ADMIN.id

    def test_approving_never_touches_booked_sessions(self, admin_client, mock_db):
        admin_client.put(f"{PATH}/rc-1/approve")

        mock_db.session.update.assert_not_awaited()
        mock_db.session.update_many.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_booking_after_approval_is_priced_at_the_new_rate(self, mock_db):
        from app.routers.payments import _session_price_npr

        mock_db.therapist.find_unique.return_value = SimpleNamespace(price=2000.0)

        assert await _session_price_npr(mock_db, "therapist-1", 1500.0) == 2000.0

    def test_a_second_approval_loses_the_compare_and_set(self, admin_client, mock_db):
        mock_db.ratechangerequest.update_many.return_value = 0

        response = admin_client.put(f"{PATH}/rc-1/approve")

        assert response.status_code == 409
        assert detail(response)["code"] == "REQUEST_ALREADY_DECIDED"
        mock_db.therapist.update_many.assert_not_awaited()
        mock_db.activitylog.create.assert_not_awaited()

    def test_an_already_decided_request_is_409(self, admin_client, mock_db):
        mock_db.ratechangerequest.find_unique.return_value = request_row(status="REJECTED")

        response = admin_client.put(f"{PATH}/rc-1/approve")

        assert response.status_code == 409
        mock_db.ratechangerequest.update_many.assert_not_awaited()

    def test_a_rate_that_moved_since_filing_is_rate_stale(self, admin_client, mock_db):
        mock_db.therapist.update_many.return_value = 0

        response = admin_client.put(f"{PATH}/rc-1/approve")

        assert response.status_code == 409
        assert detail(response)["code"] == "RATE_STALE"
        mock_db.activitylog.create.assert_not_awaited()

    def test_an_unknown_request_is_404(self, admin_client, mock_db):
        mock_db.ratechangerequest.find_unique.return_value = None

        assert admin_client.put(f"{PATH}/nope/approve").status_code == 404

    def test_rejecting_keeps_the_price(self, admin_client, mock_db):
        response = admin_client.put(f"{PATH}/rc-1/reject", json={"adminNotes": "Too steep"})

        assert response.status_code == 200
        assert mock_db.ratechangerequest.update_many.call_args.kwargs["data"]["status"] == "REJECTED"
        mock_db.therapist.update_many.assert_not_awaited()
        mock_db.therapist.update.assert_not_awaited()
        assert mock_db.activitylog.create.call_args.kwargs["data"]["action"] == "REJECT_RATE_CHANGE"

    def test_a_note_over_500_characters_is_refused(self, admin_client):
        response = admin_client.put(f"{PATH}/rc-1/reject", json={"adminNotes": "x" * 501})

        assert response.status_code == 422

    def test_the_therapist_hears_about_the_decision(self, admin_client, mock_db, monkeypatch):
        sent = AsyncMock()
        monkeypatch.setattr("app.routers.rate_change.notify_rate_change_decided", sent)

        admin_client.put(f"{PATH}/rc-1/approve")

        sent.assert_awaited_once()
        assert sent.await_args.kwargs["approved"] is True
        assert sent.await_args.kwargs["new_rate"] == 2000.0

    def test_a_therapist_cannot_decide(self, therapist_client, mock_db):
        response = therapist_client.put(f"{PATH}/rc-1/approve")

        assert response.status_code in (401, 403)
        mock_db.ratechangerequest.update_many.assert_not_awaited()


class TestAdminAwareness:
    def test_the_nav_badge_counts_open_requests(self, admin_client, mock_db):
        mock_db.ratechangerequest.count.return_value = 3

        body = admin_client.get("/api/v1/admin/nav-badges").json()

        assert body["pendingRateChanges"] == 3
        assert mock_db.ratechangerequest.count.await_args.kwargs["where"] == {"status": "PENDING"}

    def test_the_notification_links_to_the_queue(self):
        from app.services.notification import ACTION_MAP

        assert ACTION_MAP["rate"][1] == "/admin/rate-requests"


class TestDirectPriceWrite:
    """The profile routes no longer move an approved therapist's rate."""

    PROFILE = "/api/v1/therapists/me/profile"

    @pytest.fixture(autouse=True)
    def _profile(self, mock_db):
        mock_db.therapist.find_unique.return_value = THERAPIST
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER
        mock_db.verification.find_many.return_value = []

    def as_user(self, client, user):
        _test_app.dependency_overrides[get_current_user] = lambda: user
        _test_app.dependency_overrides[get_current_user_lenient] = lambda: user
        return client

    def test_a_changed_price_is_refused_for_an_approved_therapist(
        self, therapist_client, mock_db
    ):
        response = therapist_client.put(self.PROFILE, json={"price": 2500})

        assert response.status_code == 409
        assert detail(response)["code"] == "RATE_CHANGE_REQUIRED"
        assert "request" in detail(response)["message"].lower()
        mock_db.therapist.update.assert_not_awaited()

    def test_the_same_price_is_accepted_so_old_builds_keep_saving(
        self, therapist_client, mock_db
    ):
        response = therapist_client.put(self.PROFILE, json={"price": 1500, "bio": "New bio"})

        assert response.status_code == 200
        assert mock_db.therapist.update.call_args.kwargs["data"]["bio"] == "New bio"

    def test_a_save_without_a_price_is_untouched(self, therapist_client):
        assert therapist_client.put(self.PROFILE, json={"bio": "New bio"}).status_code == 200

    def test_a_pending_therapist_may_set_their_price_in_bounds(self, client, mock_db):
        pending = SimpleNamespace(**{**vars(MOCK_THERAPIST_USER), "status": "PENDING"})
        self.as_user(client, pending)
        try:
            response = client.put(self.PROFILE, json={"price": 2500})
        finally:
            _test_app.dependency_overrides.pop(get_current_user, None)
            _test_app.dependency_overrides.pop(get_current_user_lenient, None)

        assert response.status_code == 200
        assert mock_db.therapist.update.call_args.kwargs["data"]["price"] == 2500

    def test_a_pending_therapist_cannot_set_a_price_out_of_bounds(self, client, mock_db):
        pending = SimpleNamespace(**{**vars(MOCK_THERAPIST_USER), "status": "PENDING"})
        self.as_user(client, pending)
        try:
            response = client.put(self.PROFILE, json={"price": 5})
        finally:
            _test_app.dependency_overrides.pop(get_current_user, None)
            _test_app.dependency_overrides.pop(get_current_user_lenient, None)

        assert response.status_code == 422
        assert detail(response)["code"] == "RATE_OUT_OF_RANGE"
        mock_db.therapist.update.assert_not_awaited()

    def test_the_by_id_route_refuses_the_owner_a_changed_price(
        self, therapist_client, mock_db
    ):
        response = therapist_client.put("/api/v1/therapists/therapist-1", json={"price": 2500})

        assert response.status_code == 409
        assert detail(response)["code"] == "RATE_CHANGE_REQUIRED"
        mock_db.therapist.update.assert_not_awaited()

    def test_the_by_id_route_accepts_the_owner_s_unchanged_price(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.update.return_value = THERAPIST

        response = therapist_client.put(
            "/api/v1/therapists/therapist-1", json={"price": 1500, "bio": "Bio"}
        )

        assert response.status_code == 200

    def test_an_admin_may_change_the_price_and_the_old_and_new_are_logged(
        self, admin_client, mock_db
    ):
        mock_db.therapist.update.return_value = SimpleNamespace(
            **{**vars(THERAPIST), "price": 2500.0}
        )

        response = admin_client.put("/api/v1/therapists/therapist-1", json={"price": 2500})

        assert response.status_code == 200
        entry = mock_db.activitylog.create.call_args.kwargs["data"]
        assert entry["adminId"] == MOCK_ADMIN.id
        assert dict(entry["metadata"].data) == {
            "name": "Dr. Therapist", "priceFrom": 1500.0, "priceTo": 2500.0,
        }

    def test_an_admin_edit_through_the_admin_route_logs_old_and_new_too(
        self, admin_client, mock_db
    ):
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER

        admin_client.put("/api/v1/admin/therapists/therapist-1", json={"price": 2500})

        entry = mock_db.activitylog.create.call_args.kwargs["data"]
        assert entry["action"] == "UPDATE_THERAPIST"
        assert dict(entry["metadata"].data)["priceFrom"] == 1500.0
        assert dict(entry["metadata"].data)["priceTo"] == 2500.0
