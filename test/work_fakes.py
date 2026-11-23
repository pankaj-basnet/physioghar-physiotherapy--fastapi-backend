"""In-memory stand-ins for the tables "Where I work" touches, and the app that
mounts its routers (SCRUM-149).

The routes under test read and write several rows (therapist, clinic, photo)
and the rules are about how those rows relate, so these fakes keep real state
instead of canned return values.
"""

from datetime import datetime, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import get_admin_user, get_current_user, get_db, get_optional_user
from app.exceptions import register_exception_handlers
from app.routers import clinic_uploads_router, clinics_router, therapist_work_router

NOW = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)

USER = SimpleNamespace(id="user-a", role="THERAPIST", status="APPROVED", email="a@x.np")
OTHER_USER = SimpleNamespace(id="user-b", role="THERAPIST", status="APPROVED", email="b@x.np")
PATIENT = SimpleNamespace(id="user-p", role="PATIENT", status="APPROVED", email="p@x.np")
ADMIN = SimpleNamespace(id="user-admin", role="ADMIN", status="APPROVED", email="ad@x.np")

PIN = {"latitude": 27.72, "longitude": 85.32}
CLINIC_BODY = {
    "name": "Rai Physio Clinic",
    "address": "Lazimpat, Kathmandu",
    "phone": "01-4412345",
    **PIN,
}


def therapist_row(id="t-a", user_id="user-a", **over):
    base = dict(
        id=id,
        userId=user_id,
        workMode="HOME_VISIT",
        latitude=27.69,
        longitude=85.34,
        clinicId=None,
        listingType="BOOKABLE",
    )
    return SimpleNamespace(**{**base, **over})


def clinic_row(id, owner="t-a", **over):
    base = dict(
        id=id,
        ownerTherapistId=owner,
        name="Rai Physio Clinic",
        area="",
        city="",
        address="Lazimpat",
        services=[],
        phone="01-4412345",
        hours="",
        latitude=27.72,
        longitude=85.32,
        facilities=[],
        isActive=True,
        reviewStatus="APPROVED",
        reviewNote=None,
        createdAt=NOW,
        updatedAt=NOW,
    )
    return SimpleNamespace(**{**base, **over})


def photo_token(id):
    return id.encode().hex()


def photo_row(id, clinic_id, order=0, caption="ROOM"):
    return SimpleNamespace(
        id=id,
        clinicId=clinic_id,
        url=f"/api/v1/uploads/clinics/{clinic_id}/photo-{photo_token(id)}.jpg",
        caption=caption,
        sortOrder=order,
        createdAt=NOW,
    )


def _matches(row, where):
    return all(getattr(row, key) == value for key, value in (where or {}).items())


class _TherapistTable:
    def __init__(self, rows):
        self.rows = list(rows)

    async def find_unique(self, where, **_):
        return next((r for r in self.rows if _matches(r, where)), None)

    async def update(self, where, data, **_):
        row = await self.find_unique(where)
        for key, value in data.items():
            setattr(row, key, value)
        return row


class _ClinicTable:
    def __init__(self, db, rows):
        self.db = db
        self.rows = list(rows)
        self._ids = count(1)

    def _view(self, row):
        photos = sorted(
            (p for p in self.db.photos.rows if p.clinicId == row.id),
            key=lambda p: p.sortOrder,
        )
        return SimpleNamespace(**{**vars(row), "photos": photos})

    async def find_first(self, where=None, **_):
        found = next((r for r in self.rows if _matches(r, where)), None)
        return self._view(found) if found else None

    async def find_unique(self, where, **_):
        return await self.find_first(where)

    async def find_many(self, where=None, **_):
        return [self._view(r) for r in self.rows if _matches(r, where)]

    async def count(self, where=None, **_):
        return len([r for r in self.rows if _matches(r, where)])

    async def create(self, data, **_):
        row = clinic_row(f"c-new-{next(self._ids)}", **data)
        self.rows.append(row)
        return self._view(row)

    async def update(self, where, data, **_):
        row = next(r for r in self.rows if _matches(r, where))
        for key, value in data.items():
            setattr(row, key, value)
        return self._view(row)

    async def delete(self, where, **_):
        row = next(r for r in self.rows if _matches(r, where))
        self.rows.remove(row)
        self.db.photos.rows = [p for p in self.db.photos.rows if p.clinicId != row.id]
        for t in self.db.therapist.rows:
            if t.clinicId == row.id:
                t.clinicId = None


class _PhotoTable:
    def __init__(self, rows):
        self.rows = list(rows)
        self._ids = count(1)

    async def create(self, data, **_):
        row = photo_row(f"p-new-{next(self._ids)}", data["clinicId"], data["sortOrder"], data["caption"])
        row.url = data["url"]
        self.rows.append(row)
        return row

    async def delete(self, where, **_):
        self.rows = [r for r in self.rows if not _matches(r, where)]


class FakeDb:
    def __init__(self, therapists, clinics=(), photos=()):
        self.therapist = _TherapistTable(therapists)
        self.photos = _PhotoTable(photos)
        self.clinicphoto = self.photos
        self.clinic = _ClinicTable(self, clinics)


work_app = FastAPI()
register_exception_handlers(work_app)
work_app.include_router(therapist_work_router, prefix="/api/v1")
work_app.include_router(clinics_router, prefix="/api/v1")
work_app.include_router(clinic_uploads_router, prefix="/api/v1")


def _admin_only(user):
    if user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


def make_client(db, user):
    work_app.dependency_overrides[get_db] = lambda: db
    work_app.dependency_overrides[get_current_user] = lambda: user
    work_app.dependency_overrides[get_admin_user] = lambda: _admin_only(user)
    work_app.dependency_overrides[get_optional_user] = lambda: user
    return TestClient(work_app)


@pytest.fixture
def clear_overrides():
    yield
    work_app.dependency_overrides.clear()
