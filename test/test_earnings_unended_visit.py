"""A completed, online-paid visit with no `endedAt` (admin-completed, or from before the timer).

Prisma hands DateTime columns back timezone-aware, so the fallback to the
session date has to be compared as an aware value too.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.earnings_balance import compute_earnings

from .test_admin_payouts import PATH as ADMIN_PATH
from .test_admin_payouts import row as admin_row
from .test_payout_requests import PATH as REQUEST_PATH
from .test_payout_requests import _database, body, earn  # noqa: F401

NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)


def unended(mock_db, days_ago=30):
    earn(mock_db)
    visit = mock_db.session.find_many.return_value[0]
    visit.endedAt = None
    visit.date = datetime.now(UTC) - timedelta(days=days_ago)


def test_an_aware_session_date_is_the_fallback_for_a_visit_never_ended():
    session = SimpleNamespace(
        id="s1", fee=1500.0, status="COMPLETED", endedAt=None, date=datetime(2026, 10, 1, tzinfo=UTC)
    )
    payment = SimpleNamespace(
        sessionId="s1", status="COMPLETED", method="ESEWA", provider="esewa",
        amount=Decimal("1500"), amountRefunded=Decimal(0), paidAt=NOW - timedelta(days=20),
    )

    result = compute_earnings([session], [payment], [], NOW, 7)

    assert result.total_earned == Decimal("1500.00")
    assert [m.month for m in result.monthly][-2:] == ["2026-10", "2026-11"]
    assert result.monthly[-2].amount == Decimal("1500.00")


def test_the_summary_answers_for_such_a_visit(therapist_client, mock_db):
    unended(mock_db)

    response = therapist_client.get("/api/v1/therapist/earnings/summary")

    assert response.status_code == 200, response.text
    assert response.json()["totalEarned"] == 50000


def test_a_payout_request_is_checked_against_such_a_visit(therapist_client, mock_db):
    unended(mock_db)

    response = therapist_client.post(REQUEST_PATH, json=body())

    assert response.status_code == 201, response.text


def test_the_payout_list_answers_for_such_a_visit(therapist_client, mock_db):
    unended(mock_db)
    mock_db.payoutrequest.find_many.return_value = []

    response = therapist_client.get(REQUEST_PATH)

    assert response.status_code == 200, response.text
    assert response.json()["available"] == 50000


def test_the_admin_detail_shows_the_balance_for_such_a_visit(admin_client, mock_db):
    unended(mock_db)
    mock_db.payoutrequest.find_unique.return_value = admin_row()

    response = admin_client.get(f"{ADMIN_PATH}/po-1")

    assert response.status_code == 200, response.text
    assert response.json()["therapistBalance"]["totalEarned"] == 50000
