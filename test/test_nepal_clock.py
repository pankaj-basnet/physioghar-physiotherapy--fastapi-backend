"""Nepal time on a server that is not in Nepal, and visits that stay finished.

The API runs in UTC. Every calendar the app shows -- today's visits, this
week, this month's earnings -- is Nepal's, 5h45m ahead.
"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.clock import nepal_midnight_utc, to_nepal

from .conftest import MOCK_SESSION, MOCK_THERAPIST_PROFILE


def _session(**over):
    return SimpleNamespace(**{**vars(MOCK_SESSION), **over})


class TestClock:
    def test_a_payment_just_after_midnight_in_nepal_is_on_that_day(self):
        # 18:30 UTC on 31 Oct is 00:15 on 1 Nov in Kathmandu.
        paid = datetime(2026, 10, 31, 18, 30, tzinfo=timezone.utc)
        assert to_nepal(paid) == datetime(2026, 11, 1, 0, 15)

    def test_a_naive_stored_instant_is_read_as_utc(self):
        assert to_nepal(datetime(2026, 10, 31, 18, 30)) == datetime(2026, 11, 1, 0, 15)

    def test_a_nepal_month_starts_the_evening_before_in_utc(self):
        assert nepal_midnight_utc(date(2026, 11, 1)) == datetime(
            2026, 10, 31, 18, 15, tzinfo=timezone.utc
        )


class TestFinishedVisitsStayFinished:
    """Cancelling a completed visit took the earning off the therapist, gave
    the patient their points back and left the cash "received"."""

    def test_a_patient_cannot_cancel_a_completed_visit(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session(status="COMPLETED")
        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )
        assert response.status_code == 409
        assert "support" in response.json()["detail"]
        mock_db.session.update.assert_not_awaited()

    @pytest.mark.parametrize(
        "current,new",
        [("COMPLETED", "CANCELLED"), ("COMPLETED", "SCHEDULED"), ("CANCELLED", "SCHEDULED")],
    )
    def test_nor_can_the_therapist(self, therapist_client, mock_db, current, new):
        mock_db.session.find_unique.return_value = _session(status=current)
        with patch(
            "app.routers.sessions.get_therapist_by_user",
            new=AsyncMock(return_value=MOCK_THERAPIST_PROFILE),
        ):
            response = therapist_client.put(
                "/api/v1/sessions/session-1", json={"status": new}
            )
        assert response.status_code == 409
        mock_db.session.update.assert_not_awaited()

    def test_an_admin_still_can(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = _session(status="COMPLETED")
        mock_db.session.update.return_value = _session(status="CANCELLED")
        response = admin_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )
        assert response.status_code == 200
