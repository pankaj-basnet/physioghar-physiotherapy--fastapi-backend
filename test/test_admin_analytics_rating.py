from types import SimpleNamespace

import pytest

URL = "/api/v1/admin/analytics/stats"


@pytest.fixture(autouse=True)
def _empty_tables(mock_db):
    for table in (mock_db.payment, mock_db.session, mock_db.user, mock_db.review):
        table.find_many.return_value = []


def reviews(*ratings):
    return [SimpleNamespace(rating=r) for r in ratings]


def test_the_average_rounds_a_half_up_like_every_other_view(admin_client, mock_db):
    mock_db.review.find_many.return_value = reviews(4, 4, 4, 5)  # 4.25

    response = admin_client.get(URL)

    assert response.status_code == 200, response.text
    assert response.json()["avgSessionRating"] == "4.3"


def test_no_reviews_keeps_the_default(admin_client, mock_db):
    response = admin_client.get(URL)

    assert response.json()["avgSessionRating"] == "4.5"
