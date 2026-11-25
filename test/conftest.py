import os

# Settings() fails closed on a placeholder SECRET_KEY. Provide a test-only value
# before importing anything that constructs it (env vars beat the .env file).
os.environ.setdefault("SECRET_KEY", "pytest-only-secret-not-for-production-0123456789abcdef")

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from app import get_admin_user, get_current_user, get_current_user_lenient, get_db
from app.services.notification_template_store import invalidate_cache
from app.routers import (
    admin_extras_router,
    admin_notification_templates_router,
    admin_payouts_router,
    admin_router,
    admin_sms_router,
    availability_router,
    notifications_router,
    auth_router,
    cart_router,
    chat_router,
    coverage_router,
    consent_router,
    therapist_portfolio_router,
    admin_portfolio_router,
    earnings_router,
    packages_router,
    patients_router,
    payments_router,
    phone_auth_router,
    payout_accounts_router,
    points_router,
    referrals_router,
    therapist_payouts_router,
    products_router,
    rate_change_router,
    reports_router,
    reviews_router,
    service_area_router,
    sessions_router,
    settings_router,
    therapists_router,
    uploads_router,
)


@asynccontextmanager
async def _noop_lifespan(_app):
    yield


_test_app = FastAPI(lifespan=_noop_lifespan)
_test_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
_test_app.include_router(auth_router, prefix="/api/v1")
_test_app.include_router(patients_router, prefix="/api/v1")
_test_app.include_router(therapists_router, prefix="/api/v1")
_test_app.include_router(sessions_router, prefix="/api/v1")
_test_app.include_router(products_router, prefix="/api/v1")
_test_app.include_router(cart_router, prefix="/api/v1")
_test_app.include_router(chat_router, prefix="/api/v1")
_test_app.include_router(payments_router, prefix="/api/v1")
_test_app.include_router(payout_accounts_router, prefix="/api/v1")
_test_app.include_router(therapist_payouts_router, prefix="/api/v1")
_test_app.include_router(points_router, prefix="/api/v1")
_test_app.include_router(referrals_router, prefix="/api/v1")
_test_app.include_router(admin_router, prefix="/api/v1")
_test_app.include_router(reports_router, prefix="/api/v1")
_test_app.include_router(reviews_router, prefix="/api/v1")
_test_app.include_router(uploads_router, prefix="/api/v1")
_test_app.include_router(notifications_router, prefix="/api/v1")
_test_app.include_router(availability_router, prefix="/api/v1")
_test_app.include_router(coverage_router, prefix="/api/v1")
_test_app.include_router(earnings_router, prefix="/api/v1")
_test_app.include_router(settings_router, prefix="/api/v1")
_test_app.include_router(admin_extras_router, prefix="/api/v1")
_test_app.include_router(admin_notification_templates_router, prefix="/api/v1")
_test_app.include_router(admin_sms_router, prefix="/api/v1")
_test_app.include_router(phone_auth_router, prefix="/api/v1")
_test_app.include_router(admin_payouts_router, prefix="/api/v1")
_test_app.include_router(packages_router, prefix="/api/v1")
_test_app.include_router(consent_router, prefix="/api/v1")
_test_app.include_router(rate_change_router, prefix="/api/v1")
_test_app.include_router(service_area_router, prefix="/api/v1")
_test_app.include_router(therapist_portfolio_router, prefix="/api/v1")
_test_app.include_router(admin_portfolio_router, prefix="/api/v1")


@_test_app.get("/health")
async def health():
    return {"status": "ok"}

NOW = datetime(2024, 6, 15, 10, 30, 0)

# What a therapist signup must carry since SCRUM-136: a phone, a location (city)
# and both documents. Merge into any therapist signup body that should succeed.
THERAPIST_SIGNUP_REQUIRED = {
    "phone": "9812345678",
    "city": "Kathmandu",
    "documents": [
        {"documentType": "NMC license", "url": "/api/v1/uploads/applications/session-1/license.pdf"},
        {"documentType": "Certification", "url": "/api/v1/uploads/applications/session-1/cert.pdf"},
    ],
}

MOCK_PATIENT = SimpleNamespace(
    id="patient-1",
    name="Test Patient",
    email="patient@test.com",
    password="$2b$12$LJ3m4ys3Lk0TSwHlOR./YuVF4vj4G.hC3sVJfFJkVixRClvD1zBWe",
    role="PATIENT",
    city="Kathmandu",
    address=None,
    phone="9800000001",
    # A complete profile: booking refuses a patient without these.
    phoneVerifiedAt=NOW,
    dob=datetime(1990, 1, 1),
    gender="Female",
    specialty=None,
    status="APPROVED",
    referralCode="SAHA-TEST1234",
    tokenVersion=0,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_THERAPIST_USER = SimpleNamespace(
    id="therapist-user-1",
    name="Test Therapist",
    email="therapist@test.com",
    password="$2b$12$LJ3m4ys3Lk0TSwHlOR./YuVF4vj4G.hC3sVJfFJkVixRClvD1zBWe",
    role="THERAPIST",
    city="Kathmandu",
    address=None,
    phone="9800000002",
    specialty="Physiotherapy",
    status="APPROVED",
    referralCode=None,
    tokenVersion=0,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_ADMIN = SimpleNamespace(
    id="admin-1",
    name="Test Admin",
    email="admin@test.com",
    password="$2b$12$LJ3m4ys3Lk0TSwHlOR./YuVF4vj4G.hC3sVJfFJkVixRClvD1zBWe",
    role="ADMIN",
    city=None,
    address=None,
    phone=None,
    specialty=None,
    status="APPROVED",
    referralCode=None,
    tokenVersion=0,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_THERAPIST_PROFILE = SimpleNamespace(
    id="therapist-1",
    userId="therapist-user-1",
    name="Dr. Therapist",
    specialty="Physiotherapy",
    city="Kathmandu",
    gender="Male",
    rating=4.5,
    reviews=10,
    price=1500.0,
    experience=5,
    bio="Experienced physiotherapist",
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_SESSION = SimpleNamespace(
    id="session-1",
    therapistId="therapist-1",
    patientId="patient-1",
    date=NOW,
    time="10:00",
    type="HOME_VISIT",
    status="SCHEDULED",
    address="Test Address",
    fee=1500.0,
    notes=None,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_PRODUCT = SimpleNamespace(
    id="product-1",
    name="Test Product",
    category="EQUIPMENT",
    price=500.0,
    rentPerDay=50.0,
    inStock=10,
    emoji="🔧",
    description="Test description",
    imageUrl="http://example.com/img.jpg",
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_CART_ITEM = SimpleNamespace(
    id="cart-1",
    userId="patient-1",
    productId="product-1",
    product=MOCK_PRODUCT,
    type="BUY",
    quantity=2,
    rentalDays=7,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_PAYMENT = SimpleNamespace(
    id="payment-1",
    userId="patient-1",
    amount=1000.0,
    status="PENDING",
    method="CASH",
    sessionId=None,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_REPORT = SimpleNamespace(
    id="report-1",
    patientId="patient-1",
    therapistId="therapist-1",
    sessionId=None,
    title="Test Report",
    content="Report content",
    fileUrl=None,
    kind="FILE",
    sharedWithPatient=True,
    fileName=None,
    fileSize=None,
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_COMPLETED_SESSION = SimpleNamespace(
    id="session-completed-1",
    therapistId="therapist-1",
    patientId="patient-1",
    date=NOW,
    time="10:00",
    type="HOME_VISIT",
    status="COMPLETED",
    address="Test Address",
    fee=1500.0,
    notes=None,
    # An hour ago, so the 14-day rating window is open whenever the suite runs.
    endedAt=datetime.now(timezone.utc) - timedelta(hours=1),
    createdAt=NOW,
    updatedAt=NOW,
    therapist=MOCK_THERAPIST_PROFILE,
    patient=MOCK_PATIENT,
    review=None,
)

MOCK_REVIEW = SimpleNamespace(
    id="review-1",
    sessionId="session-completed-1",
    patientId="patient-1",
    therapistId="therapist-1",
    rating=5,
    comment="Great therapist",
    tags=[],
    showName=False,
    editedAt=None,
    createdAt=NOW,
    updatedAt=NOW,
    therapist=MOCK_THERAPIST_PROFILE,
    session=MOCK_COMPLETED_SESSION,
)

MOCK_NOTIFICATION = SimpleNamespace(
    id="notification-1",
    userId="patient-1",
    type="SESSION_BOOKED",
    title="Booking confirmed",
    body="Your session is confirmed.",
    readAt=None,
    refType="SESSION",
    refId="session-1",
    createdAt=datetime(2026, 9, 1, 9, 0),
)

TABLES = ["user", "therapist", "session", "patientprofile", "product", "cartitem", "payment", "report", "review", "emailverification", "verification", "activitylog", "refund", "complaint", "scheduleblockrequest", "servicearea", "availabilityslot", "recurringpattern", "availabilityblock", "auditlogentry", "adminnotification", "notification", "devicetoken", "notificationtemplate", "notificationtypesetting", "notificationpreference", "sessionreminder", "pointtransaction", "clinic", "therapistservicearea", "setting", "smsmessage", "phoneotp", "payoutaccount", "payoutrequest", "packagepurchase", "paymentattempt", "paymentevent", "paymentauditlog", "refundtransaction", "rewardvoucher", "therapistbonus", "consentformversion", "patientconsent", "familymember", "ratechangerequest", "therapistcertification", "therapistworkphoto", "patientaddress", "chatconversation", "chatparticipant", "chatmessage", "chatattachment"]
METHODS = [
    "find_unique",
    "find_many",
    "find_first",
    "create",
    "update",
    "update_many",
    "delete",
    "delete_many",
    "count",
    "upsert",
]


def _make_table_mock():
    tbl = MagicMock()
    for m in METHODS:
        setattr(tbl, m, AsyncMock())
    # Prisma's update_many returns the number of rows it changed. The payment
    # state machine compares-and-sets with it, so the default is "one row".
    tbl.update_many.return_value = 1
    # Likewise delete_many: compare-and-delete callers expect one row gone.
    tbl.delete_many.return_value = 1
    # Lookups that find nothing by default; tests set what they need.
    tbl.find_first.return_value = None
    tbl.count.return_value = 0
    return tbl


@pytest.fixture(autouse=True)
def _fresh_template_cache():
    """Copy overrides are cached per process; no test may see another's."""
    invalidate_cache()
    yield
    invalidate_cache()


class _FakeTransaction:
    """What `db.tx()` returns: it hands back the same mock inside the block, so a
    test sets up one database and the code under test may use either handle."""

    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def mock_db():
    db = MagicMock()
    for t in TABLES:
        setattr(db, t, _make_table_mock())
    db.tx = MagicMock(return_value=_FakeTransaction(db))
    db.query_raw = AsyncMock(return_value=[])
    return db


@pytest.fixture
def client(mock_db):
    _test_app.dependency_overrides[get_db] = lambda: mock_db
    with TestClient(_test_app) as c:
        yield c
    _test_app.dependency_overrides.clear()


@pytest.fixture
def patient_client(client):
    _test_app.dependency_overrides[get_current_user] = lambda: MOCK_PATIENT
    _test_app.dependency_overrides[get_current_user_lenient] = lambda: MOCK_PATIENT
    yield client
    _test_app.dependency_overrides.pop(get_current_user, None)
    _test_app.dependency_overrides.pop(get_current_user_lenient, None)


@pytest.fixture
def therapist_client(client):
    # Both: routes a not-yet-approved therapist may use depend on the lenient
    # variant (SCRUM-136), the rest on get_current_user.
    _test_app.dependency_overrides[get_current_user] = lambda: MOCK_THERAPIST_USER
    _test_app.dependency_overrides[get_current_user_lenient] = lambda: MOCK_THERAPIST_USER
    yield client
    _test_app.dependency_overrides.pop(get_current_user, None)
    _test_app.dependency_overrides.pop(get_current_user_lenient, None)


@pytest.fixture
def admin_client(client):
    _test_app.dependency_overrides[get_current_user] = lambda: MOCK_ADMIN
    _test_app.dependency_overrides[get_current_user_lenient] = lambda: MOCK_ADMIN
    _test_app.dependency_overrides[get_admin_user] = lambda: MOCK_ADMIN
    yield client
    _test_app.dependency_overrides.pop(get_current_user, None)
    _test_app.dependency_overrides.pop(get_current_user_lenient, None)
    _test_app.dependency_overrides.pop(get_admin_user, None)
