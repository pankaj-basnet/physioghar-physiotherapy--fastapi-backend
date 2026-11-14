"""GET /admin/sms/status and /admin/sms/messages."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from app import get_db
from app.config import settings
from app.services.sms import send

from .conftest import _test_app
from .phone_otp_fakes import PHONE, phone_otp_db
from .sms_fakes import FakeSmsProvider

STATUS = "/api/v1/admin/sms/status"
MESSAGES = "/api/v1/admin/sms/messages"
NOW = datetime.now(UTC)


@pytest.fixture
def sms():
    """A fake provider and an in-memory SmsMessage table behind the test app."""
    provider = FakeSmsProvider(credits=812.0)
    db = phone_otp_db()
    _test_app.dependency_overrides[get_db] = lambda: db
    with patch.object(send, "get_provider", return_value=provider):
        yield db, provider


class TestAccess:
    @pytest.mark.parametrize("path", [STATUS, MESSAGES])
    def test_patients_and_therapists_are_refused(self, patient_client, therapist_client, path):
        assert patient_client.get(path).status_code == 403
        assert therapist_client.get(path).status_code == 403

    @pytest.mark.parametrize("path", [STATUS, MESSAGES])
    def test_anonymous_callers_are_refused(self, client, path):
        assert client.get(path).status_code in (401, 403)


class TestStatus:
    def test_reports_provider_credits_and_month_spend(self, admin_client, sms):
        db, _ = sms
        db.smsmessage.add(costNpr=2.0)
        db.smsmessage.add(costNpr=4.0)
        db.smsmessage.add(costNpr=0, status="failed")

        response = admin_client.get(STATUS)

        assert response.status_code == 200
        assert response.json() == {
            "provider": "fake",
            "enabled": True,
            "creditsAvailable": 812.0,
            "sentThisMonth": 2,
            "spendThisMonthNpr": 6.0,
            "monthlyCapNpr": settings.sms_monthly_cap_npr,
            "dailyCapCount": settings.sms_daily_cap_count,
            "sentToday": 2,
            "capReached": False,
        }

    def test_the_cap_is_reached_at_the_limit(self, admin_client, sms):
        db, _ = sms
        db.smsmessage.add(costNpr=settings.sms_monthly_cap_npr)

        assert admin_client.get(STATUS).json()["capReached"] is True

    def test_the_monthly_cap_is_reached_when_the_next_message_would_not_fit(self, admin_client, sms, monkeypatch):
        db, _ = sms
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 5001)
        monkeypatch.setattr(settings, "sms_cost_per_sms_npr", 2.0)
        db.smsmessage.add(costNpr=4998.0)
        assert admin_client.get(STATUS).json()["capReached"] is False

        db.smsmessage.add(costNpr=2.0)

        assert admin_client.get(STATUS).json()["capReached"] is True

    def test_the_daily_cap_counts_too(self, admin_client, sms, monkeypatch):
        db, _ = sms
        monkeypatch.setattr(settings, "sms_daily_cap_count", 2)
        db.smsmessage.add(costNpr=2.0)
        assert admin_client.get(STATUS).json()["capReached"] is False

        db.smsmessage.add(costNpr=2.0)

        body = admin_client.get(STATUS).json()
        assert (body["sentToday"], body["dailyCapCount"], body["capReached"]) == (2, 2, True)

    def test_timed_out_sends_count_toward_the_day_and_the_flag(self, admin_client, sms, monkeypatch):
        db, _ = sms
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        db.smsmessage.add(status="failed", providerCode="network", costNpr=0)

        body = admin_client.get(STATUS).json()

        assert (body["sentToday"], body["capReached"]) == (1, True)

    @pytest.mark.parametrize(
        ("daily_cap", "monthly_cap", "spend"),
        [(500, 5000, 0), (500, 5000, 4998), (500, 5000, 4999), (500, 5001, 5000), (1, 5000, 2), (2, 5000, 2)],
    )
    def test_the_flag_agrees_with_what_sending_does(self, admin_client, sms, monkeypatch, daily_cap, monthly_cap, spend):
        db, _ = sms
        monkeypatch.setattr(settings, "sms_daily_cap_count", daily_cap)
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", monthly_cap)
        monkeypatch.setattr(settings, "sms_cost_per_sms_npr", 2.0)
        if spend:
            db.smsmessage.add(costNpr=spend)
        flag = admin_client.get(STATUS).json()["capReached"]

        outcome = asyncio.run(
            send.send_sms(db, phone_e164=PHONE, purpose="login", text=send.render_otp_text("123456", 5), idempotency_key="k")
        )

        assert flag == (outcome.reason in ("daily_cap", "monthly_cap"))

    def test_credits_are_null_when_the_provider_cannot_say(self, admin_client, sms):
        _, provider = sms
        provider.credit_value = None

        assert admin_client.get(STATUS).json()["creditsAvailable"] is None

    def test_a_disabled_provider_is_not_asked_for_credits(self, admin_client, sms):
        _, provider = sms
        provider.enabled = False

        body = admin_client.get(STATUS).json()

        assert body["enabled"] is False and body["creditsAvailable"] is None
        assert provider.credit_calls == 0


class TestMessages:
    def _fill(self, db, count):
        for i in range(count):
            db.smsmessage.add(
                id=f"m{i:02d}",
                phoneE164=f"+977981234{i:04d}",
                createdAt=NOW - timedelta(minutes=i),
                purpose="login",
                status="sent",
                providerCode="200",
                costNpr=2.0,
            )

    def test_lists_newest_first_with_the_phone_masked(self, admin_client, sms):
        db, _ = sms
        self._fill(db, 3)

        body = admin_client.get(MESSAGES).json()

        assert [i["id"] for i in body["items"]] == ["m00", "m01", "m02"]
        assert body["nextCursor"] is None
        first = body["items"][0]
        assert first == {
            "id": "m00",
            "phoneMasked": "98****0000",
            "purpose": "login",
            "status": "sent",
            "providerCode": "200",
            "segments": 1,
            "costNpr": 2.0,
            "createdAt": first["createdAt"],
        }

    def test_no_full_number_and_no_code_or_text_anywhere(self, admin_client, sms):
        db, _ = sms
        self._fill(db, 2)

        text = admin_client.get(MESSAGES).text

        assert "9812340000" not in text and "+977981234" not in text
        for leaked in ("idempotencyKey", "ipHash", "text", "code\""):
            assert leaked not in text

    def test_pages_by_cursor_without_gaps_or_repeats(self, admin_client, sms):
        db, _ = sms
        self._fill(db, 5)

        first = admin_client.get(MESSAGES, params={"limit": 2}).json()
        second = admin_client.get(MESSAGES, params={"limit": 2, "cursor": first["nextCursor"]}).json()
        third = admin_client.get(MESSAGES, params={"limit": 2, "cursor": second["nextCursor"]}).json()

        ids = [i["id"] for page in (first, second, third) for i in page["items"]]
        assert ids == ["m00", "m01", "m02", "m03", "m04"]
        assert first["nextCursor"] and second["nextCursor"] and third["nextCursor"] is None

    def test_rows_with_the_same_timestamp_are_not_skipped(self, admin_client, sms):
        db, _ = sms
        for i in range(4):
            db.smsmessage.add(id=f"s{i}", createdAt=NOW)

        first = admin_client.get(MESSAGES, params={"limit": 2}).json()
        second = admin_client.get(MESSAGES, params={"limit": 2, "cursor": first["nextCursor"]}).json()

        ids = [i["id"] for page in (first, second) for i in page["items"]]
        assert ids == ["s3", "s2", "s1", "s0"]

    def test_the_default_page_is_fifty(self, admin_client, sms):
        db, _ = sms
        self._fill(db, 51)

        body = admin_client.get(MESSAGES).json()

        assert len(body["items"]) == 50 and body["nextCursor"]

    @pytest.mark.parametrize("limit", [0, 201, "x"])
    def test_a_bad_limit_is_a_422(self, admin_client, sms, limit):
        assert admin_client.get(MESSAGES, params={"limit": limit}).status_code == 422

    @pytest.mark.parametrize("cursor", ["!!!", base64.urlsafe_b64encode(b"nonsense").decode()])
    def test_a_bad_cursor_is_a_400(self, admin_client, sms, cursor):
        assert admin_client.get(MESSAGES, params={"cursor": cursor}).status_code == 400
