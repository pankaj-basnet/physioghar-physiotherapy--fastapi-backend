from datetime import datetime
from types import SimpleNamespace

LEGACY = "/api/v1/therapist/earnings/payouts"


def test_the_legacy_derived_payout_list_still_answers(therapist_client, mock_db):
    mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
    mock_db.session.find_many.return_value = [
        SimpleNamespace(id="s1", fee=1500.0, date=datetime(2026, 9, 3), status="COMPLETED"),
        SimpleNamespace(id="s2", fee=1000.0, date=datetime(2026, 9, 9), status="COMPLETED"),
    ]
    mock_db.payment.find_many.return_value = []

    response = therapist_client.get(LEGACY)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    assert data["payouts"][0]["month"] == "2026-09"
    assert data["payouts"][0]["earnings"] == 2500
    assert data["payouts"][0]["sessions"] == 2


def test_the_legacy_list_is_marked_deprecated_and_the_new_ones_are_not(therapist_client):
    paths = therapist_client.get("/openapi.json").json()["paths"]

    assert paths[LEGACY]["get"]["deprecated"] is True
    for path, method in (
        ("/api/v1/therapist/payouts", "get"),
        ("/api/v1/therapist/payouts", "post"),
        ("/api/v1/therapist/earnings/summary", "get"),
    ):
        assert not paths[path][method].get("deprecated")
