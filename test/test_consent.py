"""Patient consent form: admin draft/publish, patient status/accept, booking gate."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import consent as service

from .conftest import MOCK_PATIENT

NOW = datetime(2026, 11, 22, 9, 0)


def _content(**overrides):
    content = service.default_content().model_dump()
    content.update(overrides)
    return content


def _version_row(version=1, content=None, row_id=None):
    return SimpleNamespace(
        id=row_id or f"v{version}",
        version=version,
        content=json.dumps(content or _content()),
        publishedById="admin-1",
        publishedAt=NOW,
    )


@pytest.fixture
def store(mock_db):
    """In-memory versions, draft setting, consents and family members."""
    state = SimpleNamespace(versions=[], draft=None, consents=[], members=[])

    async def find_first_version(**kw):
        return max(state.versions, key=lambda v: v.version) if state.versions else None

    async def find_many_versions(**kw):
        return sorted(state.versions, key=lambda v: -v.version)

    async def find_unique_version(*, where):
        return next((v for v in state.versions if v.version == where["version"]), None)

    async def create_version(*, data):
        row = _version_row(data["version"], json.loads(data["content"]))
        state.versions.append(row)
        return row

    async def get_setting(*, where):
        return SimpleNamespace(jsonValue=json.dumps(state.draft)) if state.draft else None

    async def upsert_setting(*, where, data):
        state.draft = json.loads(data["update"]["jsonValue"])

    async def create_consent(*, data):
        row = SimpleNamespace(
            id=f"c{len(state.consents) + 1}",
            userId=data["user"]["connect"]["id"],
            familyMemberId=data.get("familyMember", {}).get("connect", {}).get("id"),
            formVersionId=data["formVersion"]["connect"]["id"],
            createdAt=NOW,
            **{k: v for k, v in data.items() if k not in ("user", "familyMember", "formVersion")},
        )
        state.consents.append(row)
        return row

    def _matches(row, where):
        return all(getattr(row, key) == value for key, value in where.items())

    async def find_many_consents(*, where, **kw):
        return [c for c in state.consents if _matches(c, where)]

    async def find_first_consent(*, where):
        return next((c for c in state.consents if _matches(c, where)), None)

    mock_db.consentformversion.find_first.side_effect = find_first_version
    mock_db.consentformversion.find_many.side_effect = find_many_versions
    mock_db.consentformversion.find_unique.side_effect = find_unique_version
    mock_db.consentformversion.create.side_effect = create_version
    mock_db.setting.find_unique.side_effect = get_setting
    mock_db.setting.upsert.side_effect = upsert_setting
    mock_db.patientconsent.create.side_effect = create_consent
    mock_db.patientconsent.find_many.side_effect = find_many_consents
    mock_db.patientconsent.find_first.side_effect = find_first_consent
    mock_db.patientconsent.count.return_value = 0
    mock_db.patientprofile.find_unique.return_value = SimpleNamespace(id="profile-1")
    mock_db.familymember.find_many.side_effect = lambda **kw: list(state.members)
    mock_db.user.find_many.return_value = []
    return state


def _accept_body(version=1, items=("treatment", "accurate"), **extra):
    return {"version": version, "signedName": "Test Patient", "acceptedItems": list(items), **extra}


class TestAdmin:
    def test_overview_starts_from_the_default_draft(self, admin_client, store):
        body = admin_client.get("/api/v1/admin/consent").json()
        assert body["current"] is None
        assert body["draftChanged"] is True
        assert body["draft"]["title"]["en"] == "Patient consent form"

    def test_save_draft_then_publish_creates_version_1(self, admin_client, store):
        draft = _content(title={"en": "Consent", "ne": "सहमति"})
        assert admin_client.put("/api/v1/admin/consent/draft", json=draft).status_code == 200

        published = admin_client.post("/api/v1/admin/consent/publish")

        assert published.status_code == 201
        assert published.json()["version"] == 1
        assert published.json()["content"]["title"]["en"] == "Consent"

    def test_publishing_unchanged_content_is_refused(self, admin_client, store):
        store.versions.append(_version_row(1))
        response = admin_client.post("/api/v1/admin/consent/publish")
        assert response.status_code == 422
        assert "Nothing has changed" in response.json()["detail"]

    def test_next_publish_increments_the_version(self, admin_client, store):
        store.versions.append(_version_row(1))
        store.draft = _content(intro={"en": "Updated", "ne": ""})
        assert admin_client.post("/api/v1/admin/consent/publish").json()["version"] == 2

    @pytest.mark.parametrize(
        "change, message",
        [
            ({"title": {"en": "", "ne": "x"}}, "title"),
            ({"items": []}, "at least one agree item"),
            ({"items": [{"id": "a", "text": {"en": "x", "ne": ""}, "required": False}]}, "must be required"),
            (
                {
                    "items": [
                        {"id": "a", "text": {"en": "x", "ne": ""}, "required": True},
                        {"id": "a", "text": {"en": "y", "ne": ""}, "required": True},
                    ]
                },
                "same id",
            ),
        ],
    )
    def test_publish_validation(self, admin_client, store, change, message):
        store.draft = _content(**change)
        response = admin_client.post("/api/v1/admin/consent/publish")
        assert response.status_code == 422
        assert message in response.json()["detail"]

    def test_patients_cannot_use_admin_endpoints(self, patient_client, store):
        assert patient_client.get("/api/v1/admin/consent").status_code == 403


class TestPatient:
    def test_nothing_required_before_anything_is_published(self, patient_client, store):
        body = patient_client.get("/api/v1/consent/me").json()
        assert body == {"required": False, "current": None, "holder": None, "familyMembers": []}

    def test_required_until_accepted(self, patient_client, store):
        store.versions.append(_version_row(1))
        store.members.append(SimpleNamespace(id="fm-1", name="Grandma"))

        before = patient_client.get("/api/v1/consent/me").json()
        assert before["required"] is True
        assert before["familyMembers"][0] == {
            "familyMemberId": "fm-1",
            "name": "Grandma",
            "accepted": False,
            "acceptedVersion": None,
            "acceptedAt": None,
        }

        accepted = patient_client.post("/api/v1/consent/me", json=_accept_body())
        assert accepted.status_code == 201
        assert store.consents[0].acceptedItems == ["treatment", "accurate"]
        assert store.consents[0].onBehalf is False

        after = patient_client.get("/api/v1/consent/me").json()
        assert after["required"] is False
        assert after["holder"]["acceptedVersion"] == 1
        assert after["familyMembers"][0]["accepted"] is False

    def test_new_version_asks_again(self, patient_client, store):
        store.versions.append(_version_row(1))
        patient_client.post("/api/v1/consent/me", json=_accept_body())
        store.versions.append(_version_row(2, _content(intro={"en": "v2", "ne": ""})))

        assert patient_client.get("/api/v1/consent/me").json()["required"] is True

    def test_signing_an_old_version_is_a_conflict(self, patient_client, store):
        store.versions.append(_version_row(2))
        response = patient_client.post("/api/v1/consent/me", json=_accept_body(version=1))
        assert response.status_code == 409

    def test_required_items_must_be_ticked(self, patient_client, store):
        store.versions.append(_version_row(1))
        response = patient_client.post("/api/v1/consent/me", json=_accept_body(items=["treatment"]))
        assert response.status_code == 422
        assert not store.consents

    def test_unknown_items_are_dropped_and_optional_kept(self, patient_client, store):
        store.versions.append(_version_row(1))
        patient_client.post(
            "/api/v1/consent/me",
            json=_accept_body(items=["treatment", "accurate", "photos", "bogus"]),
        )
        assert store.consents[0].acceptedItems == ["treatment", "accurate", "photos"]

    def test_blank_signature_is_refused(self, patient_client, store):
        store.versions.append(_version_row(1))
        response = patient_client.post("/api/v1/consent/me", json={**_accept_body(), "signedName": "  x "})
        assert response.status_code == 422

    def test_on_behalf_of_a_family_member(self, patient_client, store):
        store.versions.append(_version_row(1))
        store.members.append(SimpleNamespace(id="fm-1", name="Grandma"))

        response = patient_client.post("/api/v1/consent/me", json=_accept_body(familyMemberId="fm-1"))

        assert response.status_code == 201
        record = store.consents[0]
        assert (record.familyMemberId, record.subjectName, record.onBehalf) == ("fm-1", "Grandma", True)
        status = patient_client.get("/api/v1/consent/me").json()
        assert status["familyMembers"][0]["accepted"] is True
        assert status["required"] is True  # the account holder still hasn't signed

    def test_someone_elses_family_member_is_refused(self, patient_client, store):
        store.versions.append(_version_row(1))
        response = patient_client.post("/api/v1/consent/me", json=_accept_body(familyMemberId="fm-x"))
        assert response.status_code == 422

    def test_therapists_cannot_sign(self, therapist_client, store):
        store.versions.append(_version_row(1))
        assert therapist_client.post("/api/v1/consent/me", json=_accept_body()).status_code == 403


class TestBookingGate:
    @pytest.mark.asyncio
    async def test_off_by_default(self, mock_db, store):
        from app.routers.consent import require_booking_consent

        store.versions.append(_version_row(1))
        await require_booking_consent(mock_db, MOCK_PATIENT)  # no error

    @pytest.mark.asyncio
    async def test_enforced_for_holder_and_family_member(self, mock_db, store):
        from fastapi import HTTPException

        from app.routers import consent as router

        store.versions.append(_version_row(1))
        with patch.object(router.settings, "consent_enforce_booking", True):
            with pytest.raises(HTTPException) as exc:
                await router.require_booking_consent(mock_db, MOCK_PATIENT)
            assert exc.value.status_code == 403

            store.consents.append(
                SimpleNamespace(userId=MOCK_PATIENT.id, formVersionId="v1", familyMemberId=None)
            )
            await router.require_booking_consent(mock_db, MOCK_PATIENT)

            with pytest.raises(HTTPException) as exc:
                await router.require_booking_consent(mock_db, MOCK_PATIENT, "fm-1")
            assert "family member" in exc.value.detail

    @pytest.mark.asyncio
    async def test_nothing_published_never_blocks(self, mock_db, store):
        from app.routers import consent as router

        with patch.object(router.settings, "consent_enforce_booking", True):
            await router.require_booking_consent(mock_db, MOCK_PATIENT)
