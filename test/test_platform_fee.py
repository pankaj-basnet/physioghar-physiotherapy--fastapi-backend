"""FIN-02: one platform fee, set by the admin, charged the same everywhere.

Admin settings said 15% (never saved), the web added 5% (hardcoded), the app
added nothing, and the API took whatever the client sent. The percentage is
now a stored setting; the booking route works out the fee itself and checks
the session price against the therapist's.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.platform_fee import (
    DEFAULT_PERCENT,
    get_platform_fee_percent,
    platform_fee_for,
)

from .conftest import MOCK_PAYMENT, MOCK_SESSION

BOOKING = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "House 12, Baneshwor, Kathmandu",
    "fee": 1300.0,
    "paymentMethod": "CASH",
}


def _setting(value):
    return SimpleNamespace(key="k", jsonValue=json.dumps(value))


class TestTheSetting:
    async def test_defaults_to_what_the_web_charged(self, mock_db):
        mock_db.setting.find_unique.return_value = None
        assert await get_platform_fee_percent(mock_db) == DEFAULT_PERCENT == 5.0

    async def test_reads_the_stored_percent(self, mock_db):
        mock_db.setting.find_unique.return_value = _setting({"percent": 15})
        assert await get_platform_fee_percent(mock_db) == 15.0

    async def test_a_broken_row_falls_back_rather_than_failing_checkout(self, mock_db):
        mock_db.setting.find_unique.return_value = SimpleNamespace(jsonValue="{oops")
        assert await get_platform_fee_percent(mock_db) == DEFAULT_PERCENT

    def test_whole_rupees_rounded_half_up(self):
        assert platform_fee_for(1300, 5) == 65.0
        assert platform_fee_for(1500, 15) == 225.0
        assert platform_fee_for(1010, 5) == 51.0  # 50.5 -> 51
        assert platform_fee_for(1500, 0) == 0.0

    def test_cents_for_another_currency(self):
        assert platform_fee_for(9.75, 5, "USD") == 0.49  # 0.4875
        assert platform_fee_for(10, 15, "usd") == 1.5


class TestEndpoints:
    def test_anyone_can_read_it(self, client, mock_db):
        mock_db.setting.find_unique.return_value = _setting({"percent": 7.5})
        response = client.get("/api/v1/settings/platform-fee")
        assert response.status_code == 200
        assert response.json() == {"percent": 7.5}

    def test_only_an_admin_can_change_it(self, patient_client):
        response = patient_client.put(
            "/api/v1/settings/platform-fee", json={"percent": 0}
        )
        assert response.status_code in (401, 403)

    def test_an_admin_sets_it(self, admin_client, mock_db):
        mock_db.setting.upsert = AsyncMock()
        response = admin_client.put(
            "/api/v1/settings/platform-fee", json={"percent": 12}
        )
        assert response.status_code == 200
        args = mock_db.setting.upsert.await_args.kwargs
        assert json.loads(args["data"]["create"]["jsonValue"]) == {"percent": 12}

    @pytest.mark.parametrize("percent", [-1, 51])
    def test_out_of_range_is_refused(self, admin_client, percent):
        response = admin_client.put(
            "/api/v1/settings/platform-fee", json={"percent": percent}
        )
        assert response.status_code == 422


class TestBooking:
    def _book(self, patient_client, mock_db, *, price=1300.0, percent=5, **over):
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", price=price, listingType="BOOKABLE"
        )
        mock_db.setting.find_unique.return_value = _setting({"percent": percent})
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        return patient_client.post(
            "/api/v1/payments/process", json={**BOOKING, **over}
        )

    def test_the_fee_comes_from_the_setting_not_the_request(
        self, patient_client, mock_db
    ):
        response = self._book(
            patient_client, mock_db, percent=15, platformFee=0
        )

        assert response.status_code in (200, 201), response.text
        data = mock_db.payment.create.call_args.kwargs["data"]
        assert data["platformFee"] == 195.0
        assert data["amount"] == 1300.0 + 195.0

    def test_a_session_fee_that_is_not_the_therapists_price_is_refused(
        self, patient_client, mock_db
    ):
        response = self._book(patient_client, mock_db, price=1300.0, fee=1.0)

        assert response.status_code == 400
        assert "price" in response.json()["detail"]
        mock_db.session.create.assert_not_awaited()

    def test_another_currency_is_checked_at_its_rate(
        self, patient_client, mock_db
    ):
        rates = [{"code": "USD", "name": "Dollar", "flag": "", "symbol": "$", "rate": 0.0075}]

        def setting(where):
            if where["key"] == "currencies":
                return _setting(rates)
            return _setting({"percent": 5})

        mock_db.setting.find_unique.side_effect = setting
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", price=1300.0, listingType="BOOKABLE"
        )
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT

        ok = patient_client.post(
            "/api/v1/payments/process",
            json={**BOOKING, "fee": 9.75, "currency": "USD"},
        )
        assert ok.status_code in (200, 201), ok.text

        wrong = patient_client.post(
            "/api/v1/payments/process",
            json={**BOOKING, "fee": 1300.0, "currency": "USD"},
        )
        assert wrong.status_code == 400
