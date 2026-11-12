from types import SimpleNamespace

import pytest

from app.services import notification_events as events
from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    Audience,
    NotificationCategory,
    NotificationType,
    RefType,
)
from app.services.notification_template_store import render_notification
from app.services.notification_templates import DEFAULT_TEMPLATES

from .test_notification_events import written

PAYOUT_TYPES = (
    NotificationType.PAYOUT_APPROVED,
    NotificationType.PAYOUT_PAID,
    NotificationType.PAYOUT_REJECTED,
)
THERAPIST_USER_ID = "therapist-user-1"


def payout_request(**overrides):
    values = {
        "id": "po-1",
        "reference": "PO-0419",
        "amount": 10000,
        "status": "APPROVED",
        "accountType": "ESEWA",
        "accountLabel": "eSewa",
        "accountNumber": "9841234210",
        "rejectReason": None,
        "therapist": SimpleNamespace(id="therapist-1", userId=THERAPIST_USER_ID),
    }
    return SimpleNamespace(**{**values, **overrides})


def setting(push_enabled, type_="PAYOUT_APPROVED"):
    return SimpleNamespace(type=type_, audience="THERAPIST", pushEnabled=push_enabled, updatedAt=None)


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.services.push.dispatch.schedule_push", lambda db, notification: sent.append(notification)
    )
    return sent


class TestRegistry:
    def test_the_types_are_payments_notifications(self):
        for type_ in PAYOUT_TYPES:
            assert CATEGORY_BY_TYPE[type_] == NotificationCategory.PAYMENTS

    def test_the_keys_are_stable_upper_snake_case(self):
        assert [str(t) for t in PAYOUT_TYPES] == ["PAYOUT_APPROVED", "PAYOUT_PAID", "PAYOUT_REJECTED"]
        assert str(RefType.PAYOUT) == "PAYOUT"

    def test_the_copy_is_the_contracts(self):
        copy = {
            t: (DEFAULT_TEMPLATES[(t, Audience.THERAPIST)].title, DEFAULT_TEMPLATES[(t, Audience.THERAPIST)].body)
            for t in PAYOUT_TYPES
        }
        assert copy == {
            NotificationType.PAYOUT_APPROVED: (
                "Payout approved",
                "Your payout {reference} of {amount} was approved and is being sent to your {account}.",
            ),
            NotificationType.PAYOUT_PAID: ("Payout sent", "{amount} was sent to your {account}."),
            NotificationType.PAYOUT_REJECTED: (
                "Payout rejected",
                "Your payout {reference} was rejected: {reason}. The money is back in your balance.",
            ),
        }

    def test_only_the_therapist_receives_them(self):
        for type_ in PAYOUT_TYPES:
            assert (type_, Audience.PATIENT) not in DEFAULT_TEMPLATES

    def test_the_placeholders(self):
        names = {
            t: [p.name for p in DEFAULT_TEMPLATES[(t, Audience.THERAPIST)].placeholders] for t in PAYOUT_TYPES
        }
        assert names == {
            NotificationType.PAYOUT_APPROVED: ["reference", "amount", "account"],
            NotificationType.PAYOUT_PAID: ["amount", "account"],
            NotificationType.PAYOUT_REJECTED: ["reference", "reason"],
        }


class TestPushDefault:
    async def render(self, mock_db, type_):
        return await render_notification(mock_db, type_, Audience.THERAPIST, {}, THERAPIST_USER_ID)

    @pytest.mark.parametrize("type_", PAYOUT_TYPES)
    async def test_payout_notices_default_to_feed_only(self, mock_db, type_):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        assert (await self.render(mock_db, type_)).push_enabled is False

    async def test_an_admin_can_switch_push_on(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = [setting(True)]

        assert (await self.render(mock_db, NotificationType.PAYOUT_APPROVED)).push_enabled is True
        assert (await self.render(mock_db, NotificationType.PAYOUT_PAID)).push_enabled is False

    async def test_an_explicit_off_stays_off(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = [setting(False)]

        assert (await self.render(mock_db, NotificationType.PAYOUT_APPROVED)).push_enabled is False

    def test_no_other_template_changed_its_default(self):
        off = {d.type for d in DEFAULT_TEMPLATES.values() if not d.push_default}
        assert off == set(PAYOUT_TYPES)

    async def test_every_other_type_still_pushes_by_default(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        for definition in DEFAULT_TEMPLATES.values():
            if definition.type in PAYOUT_TYPES:
                continue
            rendered = await render_notification(
                mock_db, definition.type, definition.audience, {}, THERAPIST_USER_ID
            )
            assert rendered.push_enabled is True, (definition.type, definition.audience)


class TestProducer:
    @pytest.fixture(autouse=True)
    def _database(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []
        mock_db.notification.find_first.return_value = None

    async def test_approved(self, mock_db, pushes):
        await events.notify_payout_decided(mock_db, payout_request(), "APPROVED")

        assert written(mock_db) == [
            {
                "userId": THERAPIST_USER_ID,
                "type": "PAYOUT_APPROVED",
                "title": "Payout approved",
                "body": "Your payout PO-0419 of Rs 10,000 was approved and is being sent to your eSewa (98•••••210).",
                "refType": "PAYOUT",
                "refId": "po-1",
            }
        ]

    async def test_paid(self, mock_db, pushes):
        await events.notify_payout_decided(mock_db, payout_request(), "PAID")

        row = written(mock_db)[0]
        assert row["type"] == "PAYOUT_PAID"
        assert row["title"] == "Payout sent"
        assert row["body"] == "Rs 10,000 was sent to your eSewa (98•••••210)."

    async def test_rejected_carries_the_reason_without_doubling_the_full_stop(self, mock_db, pushes):
        request = payout_request(rejectReason="The eSewa name did not match your profile name.")

        await events.notify_payout_decided(mock_db, request, "REJECTED")

        row = written(mock_db)[0]
        assert row["type"] == "PAYOUT_REJECTED"
        assert row["body"] == (
            "Your payout PO-0419 was rejected: The eSewa name did not match your profile name. "
            "The money is back in your balance."
        )

    async def test_a_bank_account_is_named_by_bank_and_last_digits(self, mock_db, pushes):
        request = payout_request(accountType="BANK", accountLabel="NIC Asia", accountNumber="001234563921")

        await events.notify_payout_decided(mock_db, request, "PAID")

        assert written(mock_db)[0]["body"] == "Rs 10,000 was sent to your NIC Asia (••••3921)."

    async def test_paise_are_kept(self, mock_db, pushes):
        await events.notify_payout_decided(mock_db, payout_request(amount="1500.25"), "PAID")
        assert written(mock_db)[0]["body"].startswith("Rs 1,500.25 was sent")

    async def test_the_full_number_is_never_in_the_notice(self, mock_db, pushes):
        for decision in ("APPROVED", "PAID", "REJECTED"):
            await events.notify_payout_decided(mock_db, payout_request(rejectReason="Mismatch"), decision)

        assert "9841234210" not in str([(r["title"], r["body"]) for r in written(mock_db)])

    async def test_the_feed_row_is_written_but_no_push_goes_out_by_default(self, mock_db, pushes):
        await events.notify_payout_decided(mock_db, payout_request(), "APPROVED")

        assert len(written(mock_db)) == 1
        assert pushes == []

    async def test_a_push_goes_out_once_an_admin_switches_it_on(self, mock_db, pushes):
        mock_db.notificationtypesetting.find_many.return_value = [setting(True)]

        await events.notify_payout_decided(mock_db, payout_request(), "APPROVED")

        assert len(pushes) == 1

    async def test_a_decision_is_announced_once(self, mock_db, pushes):
        mock_db.notification.find_first.return_value = SimpleNamespace(id="n-1")

        await events.notify_payout_decided(mock_db, payout_request(), "APPROVED")

        assert written(mock_db) == []
        where = mock_db.notification.find_first.call_args.kwargs["where"]
        assert where == {"userId": THERAPIST_USER_ID, "type": "PAYOUT_APPROVED", "refId": "po-1"}

    async def test_without_a_recipient_nothing_is_written_and_nothing_raises(self, mock_db, pushes):
        request = payout_request(therapist=SimpleNamespace(id="therapist-1", userId=None))

        await events.notify_payout_decided(mock_db, request, "APPROVED")

        assert written(mock_db) == []


class TestEditorListsThem:
    def test_the_admin_template_list_has_the_three_types_with_push_off(self, admin_client, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        templates = admin_client.get("/api/v1/admin/notification-templates").json()["templates"]

        payouts = {t["type"]: t for t in templates if t["type"].startswith("PAYOUT_")}
        assert set(payouts) == {"PAYOUT_APPROVED", "PAYOUT_PAID", "PAYOUT_REJECTED"}
        for template in payouts.values():
            assert template["audience"] == "THERAPIST"
            assert template["category"] == "PAYMENTS"
            assert template["pushEnabled"] is False
        others = [t for t in templates if not t["type"].startswith("PAYOUT_")]
        assert all(t["pushEnabled"] is True for t in others)
