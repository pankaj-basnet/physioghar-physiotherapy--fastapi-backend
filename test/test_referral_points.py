"""Referral points for both roles, and therapists redeeming them into earnings.

Rules under test:
* A referred patient's confirmed booking gives the referrer (patient or
  therapist) points, PENDING until one of the patient's visits completes;
  cancelling the booking takes them back (and moves them to the next booking).
* A referred therapist's verification gives the referring therapist points,
  held for `holdDays`, reversed if the account is suspended meanwhile.
* Therapists redeem exactly one admin-set level at a time; the rupees land in
  earnings as a released TherapistBonus.
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services import points
from app.services.points import (
    DEFAULT_CONFIG,
    award_referral_for_booking,
    award_referral_for_session,
    award_referral_for_verified_therapist,
    award_verified_referrals_for,
    mature_pending,
    referral_key,
    reverse_booking_award,
    reverse_for_session,
    reverse_referral_for_referee,
)
from app.services.points_cashout import redeem_for_earnings, redemption_levels

NOW = datetime.now(timezone.utc)


class Table:
    """A tiny in-memory Prisma table: enough filters for these rules."""

    def __init__(self, prefix):
        self.rows = []
        self.prefix = prefix

    def _match(self, row, where):
        for key, want in (where or {}).items():
            if key == "OR":
                if not any(self._match(row, w) for w in want):
                    return False
                continue
            got = getattr(row, key, None)
            if isinstance(want, dict):
                if "in" in want and got not in want["in"]:
                    return False
                if "not" in want and got == want["not"]:
                    return False
                if "startswith" in want and not str(got or "").startswith(want["startswith"]):
                    return False
                if "lte" in want and (got is None or got > want["lte"]):
                    return False
                if "gte" in want and (got is None or got < want["gte"]):
                    return False
            elif got != want:
                return False
        return True

    async def find_unique(self, where):
        return next((r for r in self.rows if self._match(r, where)), None)

    async def find_first(self, where=None, **_):
        return next((r for r in self.rows if self._match(r, where)), None)

    async def find_many(self, where=None, **_):
        return [r for r in self.rows if self._match(r, where)]

    async def count(self, where=None):
        return len(await self.find_many(where))

    async def create(self, data):
        if data.get("idempotencyKey") and any(
            getattr(r, "idempotencyKey", None) == data["idempotencyKey"] for r in self.rows
        ):
            raise type("UniqueViolationError", (Exception,), {})()
        row = SimpleNamespace(
            id="%s-%d" % (self.prefix, len(self.rows) + 1),
            createdAt=data.pop("createdAt", datetime.now(timezone.utc)),
            **{"refType": None, "refId": None, "expiresAt": None, **data},
        )
        self.rows.append(row)
        return row

    async def update(self, where, data):
        row = await self.find_unique(where)
        for k, v in data.items():
            setattr(row, k, v)
        return row

    async def update_many(self, where, data):
        hits = await self.find_many(where)
        for row in hits:
            for k, v in data.items():
                setattr(row, k, v)
        return len(hits)


def user(uid, role, referred_by=None, status="APPROVED", name=None):
    return SimpleNamespace(
        id=uid, role=role, referredById=referred_by, status=status,
        name=name or uid, createdAt=NOW,
    )


class FakeDb:
    def __init__(self, *users, config=None):
        self.pointtransaction = Table("pt")
        self.therapistbonus = Table("tb")
        self.session = Table("s")
        self.user = Table("u")
        self.therapist = Table("t")
        self.user.rows = list(users)
        self._config = config
        self.setting = SimpleNamespace(find_unique=AsyncMock(side_effect=self._setting))

    async def _setting(self, where):
        if self._config is None:
            return None
        import json

        return SimpleNamespace(jsonValue=json.dumps(self._config))

    @asynccontextmanager
    async def tx(self):
        yield self

    async def query_raw(self, *_args):
        return [{"locked": ""}]


THER = user("ther-ref", "THERAPIST")
PAT_REF = user("pat-ref", "PATIENT")
PAT_BY_THER = user("pat-9", "PATIENT", referred_by="ther-ref", name="Bishal")
PAT_BY_PAT = user("pat-8", "PATIENT", referred_by="pat-ref", name="Ram")
PLAIN = user("pat-1", "PATIENT")
NEW_THER = user("ther-new", "THERAPIST", referred_by="ther-ref", name="Sita")


def booking(sid, patient_id):
    return SimpleNamespace(id=sid, patientId=patient_id)


def award_row(db, referee_id):
    return next(
        (r for r in db.pointtransaction.rows if r.idempotencyKey == referral_key(referee_id)),
        None,
    )


# -- Booking ----------------------------------------------------------------


class TestBooking:
    async def test_a_therapist_earns_points_held_on_the_booking(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))

        row = award_row(db, "pat-9")
        assert row.userId == "ther-ref"
        assert row.delta == DEFAULT_CONFIG["referralAwardTherapistRefersPatient"]
        assert (row.status, row.refType, row.refId) == ("PENDING", "BOOKING", "s1")

    async def test_a_patient_referrer_earns_on_booking_too(self):
        db = FakeDb(PAT_REF, PAT_BY_PAT)
        await award_referral_for_booking(db, booking("s1", "pat-8"))

        row = award_row(db, "pat-8")
        assert row.userId == "pat-ref"
        assert row.delta == DEFAULT_CONFIG["referralAwardPatientReferrer"]

    async def test_an_unreferred_patient_pays_nobody(self):
        db = FakeDb(PLAIN)
        await award_referral_for_booking(db, booking("s1", "pat-1"))
        assert db.pointtransaction.rows == []

    async def test_only_the_first_booking_pays(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        await award_referral_for_booking(db, booking("s2", "pat-9"))
        assert len(db.pointtransaction.rows) == 1

    async def test_booking_points_wait_for_the_visit_not_the_clock(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        award_row(db, "pat-9").createdAt = NOW - timedelta(days=30)

        with patch("app.services.notification_events.notify_points_matured", new=AsyncMock()):
            await mature_pending(db, "ther-ref")

        assert award_row(db, "pat-9").status == "PENDING"

    async def test_the_monthly_cap_is_respected(self):
        db = FakeDb(THER, PAT_BY_THER, config={"maxRewardedReferralsPerMonth": 1})
        await db.pointtransaction.create(
            {"userId": "ther-ref", "delta": 500, "type": "REFERRAL_EARN", "status": "AVAILABLE",
             "idempotencyKey": "referral:other:referrer"}
        )
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        assert award_row(db, "pat-9") is None

    async def test_never_raises(self):
        db = FakeDb(THER, PAT_BY_THER)
        db.user.find_unique = AsyncMock(side_effect=RuntimeError("db down"))
        assert await award_referral_for_booking(db, booking("s1", "pat-9")) == []


class TestVisitCompleted:
    async def test_a_completed_visit_makes_the_held_points_usable(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))

        awards = await award_referral_for_session(db, booking("s1", "pat-9"))

        row = award_row(db, "pat-9")
        assert row.status == "AVAILABLE"
        assert [(a.user_id, a.amount) for a in awards] == [("ther-ref", row.delta)]

    async def test_any_completed_visit_of_the_patient_releases_them(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))

        await award_referral_for_session(db, booking("s2", "pat-9"))

        row = award_row(db, "pat-9")
        assert (row.status, row.refId) == ("AVAILABLE", "s2")

    async def test_a_booking_from_before_the_rule_pays_on_completion(self):
        db = FakeDb(PAT_REF, PAT_BY_PAT)
        awards = await award_referral_for_session(db, booking("s1", "pat-8"))
        assert award_row(db, "pat-8").status == "AVAILABLE"
        assert len(awards) == 1

    async def test_completing_twice_pays_once(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        await award_referral_for_session(db, booking("s1", "pat-9"))
        assert await award_referral_for_session(db, booking("s1", "pat-9")) == []


class TestBookingCancelled:
    async def test_cancelling_takes_the_points_back(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))

        await reverse_booking_award(db, "s1")

        assert award_row(db, "pat-9") is None  # re-keyed, so a later booking can pay
        (row,) = db.pointtransaction.rows
        assert row.status == "REVERSED"

    async def test_the_points_move_to_the_next_booking(self):
        db = FakeDb(THER, PAT_BY_THER)
        await db.session.create({"patientId": "pat-9", "status": "SCHEDULED"})  # s-1
        await award_referral_for_booking(db, booking("s-old", "pat-9"))

        await reverse_booking_award(db, "s-old")

        live = award_row(db, "pat-9")
        assert (live.status, live.refId) == ("PENDING", "s-1")

    async def test_a_used_award_is_not_touched_by_a_cancellation(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        await award_referral_for_session(db, booking("s1", "pat-9"))

        await reverse_booking_award(db, "s1")

        assert award_row(db, "pat-9").status == "AVAILABLE"

    async def test_a_refunded_visit_reverses_without_double_counting(self):
        db = FakeDb(THER, PAT_BY_THER)
        await award_referral_for_booking(db, booking("s1", "pat-9"))
        await award_referral_for_session(db, booking("s1", "pat-9"))

        await reverse_for_session(db, "s1", "Session refunded")

        (row,) = db.pointtransaction.rows  # no extra negative adjustment
        assert row.status == "REVERSED"
        balance = await points.get_balance(db, "ther-ref")
        assert balance["balance"] == 0


# -- Verification -----------------------------------------------------------


class TestTherapistVerified:
    async def test_verification_pays_the_referring_therapist_held(self):
        db = FakeDb(THER, NEW_THER)
        awards = await award_referral_for_verified_therapist(db, "ther-new")

        row = award_row(db, "ther-new")
        assert row.delta == DEFAULT_CONFIG["referralAwardTherapistRefersTherapist"]
        assert (row.status, row.refType) == ("PENDING", "VERIFICATION")
        assert len(awards) == 1

    async def test_an_unverified_therapist_pays_nothing(self):
        db = FakeDb(THER, user("ther-new", "THERAPIST", referred_by="ther-ref", status="PENDING"))
        assert await award_referral_for_verified_therapist(db, "ther-new") == []

    async def test_a_patient_cannot_be_paid_for_a_therapist(self):
        db = FakeDb(PAT_REF, user("ther-new", "THERAPIST", referred_by="pat-ref"))
        assert await award_referral_for_verified_therapist(db, "ther-new") == []

    async def test_suspension_while_held_reverses_it(self):
        db = FakeDb(THER, NEW_THER)
        await award_referral_for_verified_therapist(db, "ther-new")

        await reverse_referral_for_referee(db, "ther-new", "suspended")

        assert db.pointtransaction.rows[0].status == "REVERSED"

    async def test_suspension_after_it_was_usable_keeps_it(self):
        db = FakeDb(THER, NEW_THER)
        await award_referral_for_verified_therapist(db, "ther-new")
        db.pointtransaction.rows[0].status = "AVAILABLE"

        await reverse_referral_for_referee(db, "ther-new", "suspended")

        assert db.pointtransaction.rows[0].status == "AVAILABLE"

    async def test_catch_up_pays_a_verified_referee_a_screen_missed(self):
        db = FakeDb(THER, NEW_THER)
        await award_verified_referrals_for(db, "ther-ref")
        assert award_row(db, "ther-new") is not None

    async def test_approving_from_the_admin_screen_pays(self, mock_db):
        from app.services import admin

        mock_db.user.find_first.return_value = SimpleNamespace(id="ther-new", role="THERAPIST")
        with (
            patch.object(admin, "resolve_therapist_user", new=AsyncMock(
                return_value=(SimpleNamespace(id="t-1"), SimpleNamespace(id="ther-new"))
            )),
            patch.object(admin, "get_admin_therapist", new=AsyncMock(return_value={})),
            patch.object(admin, "award_referral_for_verified_therapist", new=AsyncMock()) as award,
        ):
            await admin.approve_admin_therapist(mock_db, "ther-new")
        award.assert_awaited_once_with(mock_db, "ther-new")


# -- Redeeming into earnings -------------------------------------------------


def therapist_db(balance: int, **config):
    db = FakeDb(THER, config=config or None)
    db.therapist.rows.append(SimpleNamespace(id="t-ref", userId="ther-ref"))
    if balance:
        db.pointtransaction.rows.append(SimpleNamespace(
            id="pt-0", userId="ther-ref", delta=balance, type="REFERRAL_EARN",
            status="AVAILABLE", expiresAt=None, refType=None, refId=None,
            idempotencyKey="seed", createdAt=NOW,
        ))
    return db


class TestRedeemForEarnings:
    def test_levels_default_to_the_agreed_three(self):
        assert redemption_levels(DEFAULT_CONFIG) == [
            {"points": 100, "rupees": 10},
            {"points": 500, "rupees": 50},
            {"points": 1000, "rupees": 100},
        ]

    async def test_a_level_moves_points_into_earnings(self):
        db = therapist_db(650)

        result, error = await redeem_for_earnings(db, THER, 500)

        assert error is None
        assert (result["points"], result["rupees"], result["balance"]) == (500, 50, 150)
        (bonus,) = db.therapistbonus.rows
        assert (bonus.therapistId, bonus.amount, bonus.type) == ("t-ref", 50, "REDEMPTION")
        assert bonus.releaseAt <= datetime.now(timezone.utc)  # withdrawable at once
        spent = [r for r in db.pointtransaction.rows if r.delta < 0]
        assert [(r.delta, r.type, r.refId) for r in spent] == [(-500, "REDEMPTION", bonus.id)]

    async def test_not_enough_points(self):
        db = therapist_db(90)
        result, error = await redeem_for_earnings(db, THER, 100)
        assert result is None and "100 points" in error
        assert db.therapistbonus.rows == []

    async def test_only_configured_levels(self):
        db = therapist_db(5000)
        _, error = await redeem_for_earnings(db, THER, 250)
        assert error == "Choose one of the redemption levels"

    async def test_levels_follow_admin_config(self):
        db = therapist_db(2000, therapistRedemptionLevels=[{"points": 2000, "rupees": 250}])
        result, _ = await redeem_for_earnings(db, THER, 2000)
        assert result["rupees"] == 250

    async def test_patients_cannot_redeem_for_cash(self):
        _, error = await redeem_for_earnings(therapist_db(500), PAT_REF, 100)
        assert "physiotherapists" in error

    async def test_a_repeated_key_redeems_once(self):
        db = therapist_db(1000)
        first, _ = await redeem_for_earnings(db, THER, 500, idempotency_key="k1")
        second, _ = await redeem_for_earnings(db, THER, 500, idempotency_key="k1")
        assert first["bonusId"] == second["bonusId"]
        assert len(db.therapistbonus.rows) == 1


# -- Endpoints --------------------------------------------------------------


class TestEndpoints:
    def test_therapist_referrals_are_points_with_levels(self, therapist_client, mock_db):
        verified = SimpleNamespace(id="u1", name="Sita", role="THERAPIST", status="APPROVED", createdAt=NOW)
        applied = SimpleNamespace(id="u2", name="Hari", role="THERAPIST", status="PENDING", createdAt=NOW)
        mock_db.user.find_many.return_value = [verified, applied]
        mock_db.setting.find_unique.return_value = None
        mock_db.pointtransaction.find_unique.return_value = SimpleNamespace(id="x")  # catch-up: already paid
        mock_db.pointtransaction.find_many.return_value = [
            SimpleNamespace(idempotencyKey="referral:u1:referrer", status="PENDING", delta=1000)
        ]

        body = therapist_client.get("/api/v1/points/me/referrals").json()

        assert body["rewardType"] == "POINTS"
        assert body["awards"] == {"THERAPIST": 1000, "PATIENT": 500}
        assert body["redemptionLevels"][0] == {"points": 100, "rupees": 10}
        assert {r["id"]: (r["state"], r["points"]) for r in body["referrals"]} == {
            "u1": ("VERIFIED", 1000), "u2": ("APPLIED", None),
        }
        assert body["totalEarned"] == 1000

    def test_redemption_options_mark_what_is_affordable(self, therapist_client, mock_db):
        mock_db.setting.find_unique.return_value = None
        mock_db.user.find_many.return_value = []
        mock_db.pointtransaction.find_many.return_value = [
            SimpleNamespace(delta=600, status="AVAILABLE", expiresAt=None)
        ]
        mock_db.user.count.return_value = 0

        body = therapist_client.get("/api/v1/points/me/redemption").json()

        assert body["balance"] == 600
        assert [(lv["points"], lv["affordable"]) for lv in body["levels"]] == [
            (100, True), (500, True), (1000, False),
        ]

    def test_patients_get_no_redemption_endpoint(self, patient_client):
        assert patient_client.get("/api/v1/points/me/redemption").status_code == 403
        assert patient_client.post(
            "/api/v1/points/me/redeem-earnings", json={"points": 100}
        ).status_code == 403

    def test_redeem_endpoint_returns_the_result(self, therapist_client):
        with patch(
            "app.routers.points.redeem_for_earnings",
            new=AsyncMock(return_value=({"points": 500, "rupees": 50, "balance": 150, "bonusId": "tb-1"}, None)),
        ) as redeem:
            res = therapist_client.post(
                "/api/v1/points/me/redeem-earnings",
                json={"points": 500},
                headers={"Idempotency-Key": "abc"},
            )
        assert res.status_code == 201
        assert res.json()["rupees"] == 50
        assert redeem.await_args.kwargs["idempotency_key"] == "abc"

    def test_redeem_endpoint_explains_a_refusal(self, therapist_client):
        with patch(
            "app.routers.points.redeem_for_earnings",
            new=AsyncMock(return_value=(None, "Choose one of the redemption levels")),
        ):
            res = therapist_client.post("/api/v1/points/me/redeem-earnings", json={"points": 7})
        assert res.status_code == 400

    def test_admin_sets_levels_and_duplicates_are_refused(self, admin_client, mock_db):
        mock_db.setting.find_unique.return_value = None
        mock_db.setting.upsert = AsyncMock()
        ok = admin_client.put(
            "/api/v1/points/admin/config",
            json={"therapistRedemptionLevels": [{"points": 200, "rupees": 25}]},
        )
        dup = admin_client.put(
            "/api/v1/points/admin/config",
            json={"therapistRedemptionLevels": [
                {"points": 200, "rupees": 25}, {"points": 200, "rupees": 30},
            ]},
        )
        zero = admin_client.put(
            "/api/v1/points/admin/config",
            json={"therapistRedemptionLevels": [{"points": 0, "rupees": 25}]},
        )
        assert ok.status_code == 200
        assert ok.json()["therapistRedemptionLevels"] == [{"points": 200, "rupees": 25}]
        assert dup.status_code == 422
        assert zero.status_code == 422
