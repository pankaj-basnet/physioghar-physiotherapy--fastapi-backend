"""Referral attribution rules, codes and links (app.services.referrals)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prisma.enums import Role

from app.config import settings
from app.services.referrals import (
    can_refer,
    ensure_referral_code,
    referral_link,
    resolve_referrer,
)

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER, THERAPIST_SIGNUP_REQUIRED

NOW = datetime.now(timezone.utc)


def _db(referrer=None):
    db = MagicMock()
    db.user.find_first = AsyncMock(return_value=referrer)
    db.user.update = AsyncMock()
    return db


class UniqueViolationError(Exception):
    """Same name as Prisma's, which is all ensure_referral_code checks."""


class TestWhoMayReferWhom:
    @pytest.mark.parametrize(
        "referrer, referee, allowed",
        [
            ("PATIENT", "PATIENT", True),
            ("THERAPIST", "THERAPIST", True),
            ("THERAPIST", "PATIENT", True),
            ("PATIENT", "THERAPIST", False),
            ("ADMIN", "PATIENT", False),
            ("PATIENT", "ADMIN", False),
        ],
    )
    def test_pairings(self, referrer, referee, allowed):
        assert can_refer(referrer, referee) is allowed

    def test_enum_and_lowercase_roles_are_understood(self):
        assert can_refer(Role.THERAPIST, "patient") is True


class TestResolveReferrer:
    async def test_blank_code_looks_nothing_up(self):
        db = _db(MOCK_PATIENT)
        assert await resolve_referrer(db, "  ", referee_role="PATIENT", referee_email="a@b.c") is None
        db.user.find_first.assert_not_awaited()

    async def test_code_is_trimmed_and_upper_cased(self):
        db = _db(MOCK_PATIENT)
        found = await resolve_referrer(
            db, " saha-test1234 ", referee_role="PATIENT", referee_email="new@test.com"
        )
        assert found is MOCK_PATIENT
        db.user.find_first.assert_awaited_once_with(where={"referralCode": "SAHA-TEST1234"})

    async def test_unknown_code(self):
        assert await resolve_referrer(_db(None), "X", referee_role="PATIENT", referee_email="n@t.c") is None

    async def test_same_email_is_self_referral(self):
        found = await resolve_referrer(
            _db(MOCK_PATIENT), "X", referee_role="PATIENT", referee_email="PATIENT@test.com"
        )
        assert found is None

    async def test_same_phone_is_self_referral(self):
        found = await resolve_referrer(
            _db(MOCK_PATIENT),
            "X",
            referee_role="PATIENT",
            referee_email="other@test.com",
            referee_phone="+977 980-0000001",
        )
        assert found is None

    async def test_a_patient_cannot_refer_a_therapist(self):
        found = await resolve_referrer(
            _db(MOCK_PATIENT), "X", referee_role=Role.THERAPIST, referee_email="t@test.com"
        )
        assert found is None

    async def test_a_therapist_can_refer_a_patient(self):
        found = await resolve_referrer(
            _db(MOCK_THERAPIST_USER), "X", referee_role=Role.PATIENT, referee_email="p@test.com"
        )
        assert found is MOCK_THERAPIST_USER


class TestEnsureReferralCode:
    async def test_existing_code_is_kept(self):
        db = _db()
        assert await ensure_referral_code(db, MOCK_PATIENT) == "SAHA-TEST1234"
        db.user.update.assert_not_awaited()

    async def test_missing_code_is_created(self):
        db = _db()
        with patch("app.services.patient.generate_referral_code", return_value="SAHA-NEW"):
            code = await ensure_referral_code(db, MOCK_THERAPIST_USER)
        assert code == "SAHA-NEW"
        db.user.update.assert_awaited_once_with(
            where={"id": MOCK_THERAPIST_USER.id}, data={"referralCode": "SAHA-NEW"}
        )

    async def test_a_collision_is_retried_with_a_new_code(self):
        db = _db()
        db.user.update.side_effect = [UniqueViolationError(), None]
        with patch("app.services.patient.generate_referral_code", side_effect=["SAHA-DUP", "SAHA-OK"]):
            code = await ensure_referral_code(db, MOCK_THERAPIST_USER)
        assert code == "SAHA-OK"

    async def test_other_errors_are_not_swallowed(self):
        db = _db()
        db.user.update.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            await ensure_referral_code(db, MOCK_THERAPIST_USER)


def test_one_link_format_for_everyone():
    assert referral_link("SAHA-1") == f"{settings.app_public_url.rstrip('/')}/r/SAHA-1"


def _verified(email):
    return SimpleNamespace(
        id="otp-1", email=email, code="123456", purpose="signup",
        used=True, attempts=0, createdAt=NOW,
        # From now, not from import time: a full run outlasts five minutes.
        expiresAt=datetime.now(timezone.utc) + timedelta(minutes=5),
    )


def _pending_therapist():
    return SimpleNamespace(
        id="therapist-new-1", name="New Therapist", email="newtherapist@test.com",
        password="x", role="THERAPIST", city=None, phone=None, specialty="Physiotherapy",
        status="PENDING", referralCode="SAHA-T", tokenVersion=0, createdAt=NOW, updatedAt=NOW,
        mustChangePassword=False,
    )


THERAPIST_SIGNUP = {
    "name": "New Therapist",
    "email": "newtherapist@test.com",
    "password": "Secret123!",
    "role": "THERAPIST",
    "specialty": "Physiotherapy",
    **THERAPIST_SIGNUP_REQUIRED,
}


@patch("app.routers.auth.create_therapist_signup", new_callable=AsyncMock)
@patch("app.routers.auth.send_application_received_email", new_callable=AsyncMock, return_value=True)
class TestSignupAttribution:
    def test_a_therapist_gets_a_code_at_signup(self, _email, _cts, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = _pending_therapist()
        mock_db.emailverification.find_first.return_value = _verified("newtherapist@test.com")

        response = client.post("/api/v1/auth/signup", json=THERAPIST_SIGNUP)

        assert response.status_code == 201
        assert mock_db.user.create.call_args.kwargs["data"]["referralCode"].startswith("SAHA-")

    def test_a_therapist_referred_by_a_therapist_is_attributed(self, _email, _cts, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_THERAPIST_USER
        mock_db.user.create.return_value = _pending_therapist()
        mock_db.emailverification.find_first.return_value = _verified("newtherapist@test.com")

        response = client.post(
            "/api/v1/auth/signup", json={**THERAPIST_SIGNUP, "referralCode": "saha-ther"}
        )

        assert response.status_code == 201
        data = mock_db.user.create.call_args.kwargs["data"]
        assert data["referredById"] == MOCK_THERAPIST_USER.id
        assert data["referredByCode"] == "SAHA-THER"

    def test_a_patient_code_does_not_attribute_a_therapist(self, _email, _cts, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_PATIENT
        mock_db.user.create.return_value = _pending_therapist()
        mock_db.emailverification.find_first.return_value = _verified("newtherapist@test.com")

        response = client.post(
            "/api/v1/auth/signup", json={**THERAPIST_SIGNUP, "referralCode": "SAHA-TEST1234"}
        )

        assert response.status_code == 201
        assert "referredById" not in mock_db.user.create.call_args.kwargs["data"]

    @patch("app.routers.auth.issue_welcome_voucher", new_callable=AsyncMock)
    @patch("app.routers.auth.create_access_token", return_value="tok")
    def test_a_patient_referred_by_a_therapist_is_attributed(
        self, _tok, welcome, _email, _cts, client, mock_db
    ):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_THERAPIST_USER
        mock_db.user.create.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = _verified("new@test.com")

        response = client.post(
            "/api/v1/auth/signup",
            json={
                "name": "New User", "email": "new@test.com", "password": "Secret123!",
                "role": "PATIENT", "referralCode": "SAHA-THER",
            },
        )

        assert response.status_code == 201
        assert mock_db.user.create.call_args.kwargs["data"]["referredById"] == MOCK_THERAPIST_USER.id
        welcome.assert_awaited_once()


class TestCodeCheckReasons:
    async def test_a_suspended_referrer_is_refused(self):
        from app.services.referrals import check_referral_code

        suspended = SimpleNamespace(**{**vars(MOCK_PATIENT), "status": "REJECTED"})
        referrer, reason = await check_referral_code(_db(suspended), "X", referee_role="PATIENT")
        assert referrer is None and reason == "INACTIVE_REFERRER"

    async def test_a_therapist_awaiting_approval_cannot_refer_yet(self):
        from app.services.referrals import check_referral_code

        pending = SimpleNamespace(**{**vars(MOCK_THERAPIST_USER), "status": "PENDING"})
        referrer, reason = await check_referral_code(_db(pending), "X", referee_role="PATIENT")
        assert referrer is None and reason == "INACTIVE_REFERRER"

    async def test_reasons_for_unknown_and_wrong_role(self):
        from app.services.referrals import check_referral_code

        assert (await check_referral_code(_db(None), "X", referee_role="PATIENT"))[1] == "NOT_FOUND"
        assert (
            await check_referral_code(_db(MOCK_PATIENT), "X", referee_role="THERAPIST")
        )[1] == "ROLE_NOT_ALLOWED"


class TestValidateEndpoint:
    URL = "/api/v1/referrals/validate/{}"

    def test_needs_no_login_and_shows_a_short_name_and_the_benefit(self, client, mock_db):
        referrer = SimpleNamespace(**{**vars(MOCK_PATIENT), "name": "Asha Rai"})
        mock_db.user.find_first.return_value = referrer
        mock_db.setting.find_unique.return_value = None

        response = client.get(self.URL.format("saha-test1234"))

        assert response.status_code == 200
        assert response.json() == {
            "valid": True,
            "reason": None,
            "referrerName": "Asha R.",
            "referrerRole": "PATIENT",
            "benefitAmount": 200,
            "benefit": "Rs 200 off your first visit",
        }
        assert mock_db.user.find_first.await_args.kwargs["where"] == {"referralCode": "SAHA-TEST1234"}

    def test_a_therapist_signup_gets_no_patient_benefit(self, client, mock_db):
        mock_db.user.find_first.return_value = MOCK_THERAPIST_USER

        body = client.get(self.URL.format("X"), params={"role": "THERAPIST"}).json()

        assert body["valid"] is True
        assert body["referrerRole"] == "THERAPIST"
        assert body["benefitAmount"] is None

    def test_refusals_are_200_with_a_reason(self, client, mock_db):
        mock_db.user.find_first.return_value = MOCK_PATIENT

        response = client.get(self.URL.format("X"), params={"role": "THERAPIST"})

        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert response.json()["reason"] == "ROLE_NOT_ALLOWED"
        assert response.json()["referrerName"] is None

    def test_an_unknown_role_is_rejected(self, client, mock_db):
        assert client.get(self.URL.format("X"), params={"role": "ADMIN"}).status_code == 422


class TestShareMessage:
    def test_defaults_fill_in_code_link_and_discount(self):
        from app.services.points import DEFAULT_CONFIG
        from app.services.referrals import share_message

        text = share_message(DEFAULT_CONFIG, "PATIENT", code="SAHA-1", link="https://x/r/SAHA-1")
        assert "Rs 200" in text and "SAHA-1" in text and "https://x/r/SAHA-1" in text

    def test_therapists_get_their_own_template(self):
        from app.services.referrals import share_message

        config = {"referralShareMessageTherapist": "T {code}", "referralShareMessagePatient": "P {code}"}
        assert share_message(config, "THERAPIST", code="C", link="L") == "T C"

    def test_a_bad_admin_template_does_not_break_the_screen(self):
        from app.services.referrals import share_message

        config = {"referralShareMessagePatient": "Use {code} {typo} {"}
        assert share_message(config, "PATIENT", code="C", link="L") == "Use {code} {typo} {"
        config = {"referralShareMessagePatient": "Use {code} {typo}"}
        assert share_message(config, "PATIENT", code="C", link="L") == "Use C {typo}"


class TestMyReferralsAsPatient:
    def test_states_share_message_and_roles(self, patient_client, mock_db):
        joined = SimpleNamespace(id="u1", name="A", role="PATIENT", status="APPROVED", createdAt=NOW)
        inactive = SimpleNamespace(id="u2", name="B", role="PATIENT", status="REJECTED", createdAt=NOW)
        held = SimpleNamespace(id="u3", name="C", role="PATIENT", status="APPROVED", createdAt=NOW)
        mock_db.user.find_many.return_value = [joined, inactive, held]
        mock_db.setting.find_unique.return_value = None
        row = SimpleNamespace(idempotencyKey="referral:u3:referrer", status="PENDING", delta=250)
        mock_db.pointtransaction.find_many.return_value = [row]

        body = patient_client.get("/api/v1/points/me/referrals").json()

        assert body["rewardType"] == "POINTS"
        assert body["awards"] == {"PATIENT": 250}
        assert body["refereeDiscount"] == 200
        assert "SAHA-TEST1234" in body["shareMessage"]
        assert {r["id"]: r["state"] for r in body["referrals"]} == {
            "u1": "JOINED", "u2": "INACTIVE", "u3": "PENDING",
        }


def test_a_referred_therapist_awaiting_approval_shows_as_applied():
    from app.routers.points import _entry

    pending = SimpleNamespace(id="u", name="T", role="THERAPIST", status="PENDING", createdAt=NOW)
    assert _entry(pending, None).state == "APPLIED"


class TestReferredTherapistStatus:
    """SCRUM-142: a referral must not read "Pending" once the therapist is verified."""

    @staticmethod
    def _therapist(status):
        return SimpleNamespace(id="t2", name="T2", role="THERAPIST", status=status, createdAt=NOW)

    @staticmethod
    def _row(status, delta=1000):
        return SimpleNamespace(
            idempotencyKey="referral:t2:referrer", status=status, delta=delta, refType="VERIFICATION"
        )

    def test_awaiting_approval_is_applied(self):
        from app.routers.points import _entry

        assert _entry(self._therapist("PENDING"), None).state == "APPLIED"

    def test_approved_with_the_award_still_held_is_verified(self):
        from app.routers.points import _entry

        entry = _entry(self._therapist("APPROVED"), self._row("PENDING"))
        assert (entry.state, entry.points) == ("VERIFIED", 1000)

    def test_approved_with_no_award_row_is_verified_not_joined(self):
        from app.routers.points import _entry

        assert _entry(self._therapist("APPROVED"), None).state == "VERIFIED"

    def test_reward_earned_is_rewarded(self):
        from app.routers.points import _entry

        entry = _entry(self._therapist("APPROVED"), self._row("AVAILABLE"))
        assert (entry.state, entry.points) == ("REWARDED", 1000)

    def test_rejected_referee_is_inactive(self):
        from app.routers.points import _entry

        assert _entry(self._therapist("REJECTED"), None).state == "INACTIVE"

    def test_a_suspended_referee_whose_award_was_taken_back_is_reversed(self):
        from app.routers.points import _entry

        entry = _entry(self._therapist("SUSPENDED"), self._row("REVERSED"))
        assert (entry.state, entry.points) == ("REVERSED", None)

    def test_a_referred_patient_is_unaffected(self):
        from app.routers.points import _entry

        patient = SimpleNamespace(id="p", name="P", role="PATIENT", status="APPROVED", createdAt=NOW)
        held = SimpleNamespace(idempotencyKey="referral:p:referrer", status="PENDING", delta=500, refType="BOOKING")
        assert _entry(patient, None).state == "JOINED"
        assert _entry(patient, held).state == "PENDING"
        assert _entry(patient, SimpleNamespace(status="AVAILABLE", delta=500)).state == "REWARDED"

    def test_the_list_matures_held_awards_before_reading(self, therapist_client, mock_db):
        """Past the hold the row is AVAILABLE; the list must not read it before maturing."""
        mock_db.user.find_many.return_value = [self._therapist("APPROVED")]
        mock_db.setting.find_unique.return_value = None
        mock_db.pointtransaction.find_unique.return_value = SimpleNamespace(id="x")  # already paid
        mock_db.pointtransaction.find_many.return_value = [self._row("AVAILABLE")]

        with patch("app.routers.points.mature_pending", new=AsyncMock(return_value=1)) as mature:
            body = therapist_client.get("/api/v1/points/me/referrals").json()

        mature.assert_awaited_once()
        assert [(r["state"], r["points"]) for r in body["referrals"]] == [("REWARDED", 1000)]


def test_admin_can_now_set_the_referral_tiers():
    from app.models.points import PointsConfig

    data = PointsConfig(
        referralAwardTherapistRefersTherapist=1500, refereeDiscountNpr=300
    ).model_dump(exclude_unset=True)
    assert data == {"referralAwardTherapistRefersTherapist": 1500, "refereeDiscountNpr": 300}


class TestAdminPointsConfig:
    """PUT /points/admin/config: what the admin portal's rewards screen saves."""

    def _saved(self, mock_db) -> dict:
        import json

        call = mock_db.setting.upsert.call_args
        return json.loads(call.kwargs["data"]["update"]["jsonValue"])

    def test_saves_referral_tiers_and_share_text(self, admin_client, mock_db):
        mock_db.setting.find_unique.return_value = None
        mock_db.setting.upsert = AsyncMock()

        res = admin_client.put(
            "/api/v1/points/admin/config",
            json={
                "referralAwardPatientReferrer": 300,
                "referralAwardTherapistRefersTherapist": 1500,
                "referralAwardTherapistRefersPatient": 600,
                "refereeDiscountNpr": 250,
                "referralShareMessagePatient": "Use {code}",
            },
        )

        assert res.status_code == 200
        saved = self._saved(mock_db)
        assert saved["referralAwardPatientReferrer"] == 300
        assert saved["referralAwardTherapistRefersTherapist"] == 1500
        assert saved["referralAwardTherapistRefersPatient"] == 600
        assert saved["refereeDiscountNpr"] == 250
        assert saved["referralShareMessagePatient"] == "Use {code}"
        # Untouched keys keep their value.
        assert saved["holdDays"] == 7

    def test_expiry_can_be_switched_off_but_other_nulls_are_ignored(self, admin_client, mock_db):
        import json

        mock_db.setting.find_unique.return_value = SimpleNamespace(
            jsonValue=json.dumps({"expiryDays": 365, "pointToNpr": 1})
        )
        mock_db.setting.upsert = AsyncMock()

        res = admin_client.put(
            "/api/v1/points/admin/config",
            json={"expiryDays": None, "pointToNpr": None},
        )

        assert res.status_code == 200
        saved = self._saved(mock_db)
        assert saved["expiryDays"] is None
        assert saved["pointToNpr"] == 1

    def test_rejects_negative_amounts(self, admin_client, mock_db):
        res = admin_client.put(
            "/api/v1/points/admin/config",
            json={"referralAwardTherapistRefersPatient": -5},
        )
        assert res.status_code == 422

    def test_patient_cannot_change_config(self, patient_client):
        res = patient_client.put(
            "/api/v1/points/admin/config",
            json={"referralAwardPatientReferrer": 1},
        )
        assert res.status_code in (401, 403)


class TestAdminRewardsCatalog:
    """PUT /points/admin/rewards: the admin portal's catalogue editor."""

    def _reward(self, **over):
        item = {
            "id": "session-200",
            "title": "Rs 200 off a session",
            "category": "DISCOUNTS",
            "scope": "SESSION",
            "kind": "AMOUNT",
            "value": 200,
            "points": 300,
        }
        item.update(over)
        return item

    def test_saves_the_catalogue(self, admin_client, mock_db):
        mock_db.setting.upsert = AsyncMock()
        res = admin_client.put(
            "/api/v1/points/admin/rewards",
            json={"rewards": [self._reward(), self._reward(id="pkg-10", kind="PERCENT", value=10)]},
        )
        assert res.status_code == 200
        assert [r["id"] for r in res.json()["rewards"]] == ["session-200", "pkg-10"]

    def test_rejects_duplicate_ids(self, admin_client):
        res = admin_client.put(
            "/api/v1/points/admin/rewards",
            json={"rewards": [self._reward(), self._reward(title="Other")]},
        )
        assert res.status_code == 422

    def test_rejects_a_percentage_over_100(self, admin_client):
        res = admin_client.put(
            "/api/v1/points/admin/rewards",
            json={"rewards": [self._reward(kind="PERCENT", value=150)]},
        )
        assert res.status_code == 422

    def test_rejects_a_zero_amount(self, admin_client):
        res = admin_client.put(
            "/api/v1/points/admin/rewards",
            json={"rewards": [self._reward(value=0)]},
        )
        assert res.status_code == 422
