"""SCRUM-136: a therapist whose account is not verified yet.

A PENDING therapist logs in (password, OTP, Google) and may use only the
application, profile, notification and account routes. Every other route answers
403 "pending verification", never 401 (the apps sign the user out on 401).

These tests run the real dependencies: a real JWT, the user row coming from the
mocked database, and every router mounted. The classification of each route is
derived from the router itself, so a route added later is blocked until someone
lists it in ``ALLOWED_FOR_PENDING`` on purpose.
"""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app.routers as routers_pkg
from app import get_db
from app.services.auth import create_access_token
from app.services.therapist_access import (
    NOT_APPROVED_MESSAGE,
    PENDING_VERIFICATION_MESSAGE,
    therapist_access_error,
)

from .conftest import (
    MOCK_ADMIN,
    MOCK_PATIENT,
    MOCK_THERAPIST_PROFILE,
    MOCK_THERAPIST_USER,
)

PENDING_MESSAGE = (
    "Your account is pending verification. "
    "This unlocks once an admin approves your profile."
)
REJECTED_MESSAGE = "Your application was not approved. Please contact support."


def _user(base, **over):
    return SimpleNamespace(**{**vars(base), **over})


PENDING = _user(MOCK_THERAPIST_USER, status="PENDING")
REJECTED = _user(MOCK_THERAPIST_USER, status="REJECTED")
APPROVED = _user(MOCK_THERAPIST_USER, status="APPROVED")


# --- the app with every router, real auth dependencies -----------------------

_gate_app = FastAPI()
_ROUTERS = []
for _name in dir(routers_pkg):
    _obj = getattr(routers_pkg, _name)
    if _name.endswith("_router") and _obj not in _ROUTERS:
        _ROUTERS.append(_obj)
        _gate_app.include_router(_obj, prefix="/api/v1")


def _dependency_names(dependant, found):
    for sub in dependant.dependencies:
        if sub.call is not None:
            found.add(getattr(sub.call, "__name__", str(sub.call)))
        _dependency_names(sub, found)
    return found


def _routes():
    rows = []
    for router in _ROUTERS:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            names = _dependency_names(route.dependant, set())
            for method in sorted(route.methods):
                rows.append((method, "/api/v1" + route.path, frozenset(names)))
    return sorted(rows, key=lambda r: (r[1], r[0]))


ROUTES = _routes()
OPEN_DEPENDENCIES = {"get_current_user_lenient", "get_therapist_user"}

# Every route a PENDING (or REJECTED) therapist may call. Anything that depends
# on get_current_user and is not in this list is blocked. When unsure, block.
ALLOWED_FOR_PENDING = {
    # account
    "GET /api/v1/auth/me",
    "PUT /api/v1/auth/me",
    "POST /api/v1/auth/change-password",
    "POST /api/v1/auth/logout-all",
    "POST /api/v1/auth/delete-account",
    "POST /api/v1/auth/email-change/request",
    "POST /api/v1/auth/email-change/confirm",
    "POST /api/v1/auth/phone/send-otp",
    "POST /api/v1/auth/phone/verify-otp",
    # application and profile
    "GET /api/v1/therapists/me",
    "GET /api/v1/therapists/me/profile",
    "PUT /api/v1/therapists/me/profile",
    "GET /api/v1/therapists/me/application-status",
    "GET /api/v1/therapists/me/application-sections",
    "PUT /api/v1/therapists/me/application",
    # bio and portfolio: certifications, work photos, replacing a document
    "GET /api/v1/therapists/me/portfolio/options",
    "POST /api/v1/therapists/me/documents/{slot}",
    "POST /api/v1/therapists/me/certifications",
    "PUT /api/v1/therapists/me/certifications/{certification_id}",
    "DELETE /api/v1/therapists/me/certifications/{certification_id}",
    "POST /api/v1/therapists/me/work-photos",
    "DELETE /api/v1/therapists/me/work-photos/{photo_id}",
    # their own documents and photo
    "POST /api/v1/uploads/therapists/{therapist_id}",
    "POST /api/v1/uploads/therapists/{therapist_id}/documents",
    "POST /api/v1/uploads/therapists/{therapist_id}/photo",
    "DELETE /api/v1/uploads/therapists/{therapist_id}/photo",
    "GET /api/v1/uploads/therapists/{therapist_id}/{filename}",
    "GET /api/v1/uploads/applications/{session}/{filename}",
    # notifications and push registration
    "GET /api/v1/notifications",
    "POST /api/v1/notifications/read-all",
    "POST /api/v1/notifications/{notification_id}/read",
    "POST /api/v1/notifications/devices",
    "POST /api/v1/notifications/devices/unregister",
    "GET /api/v1/notifications/preferences",
    "PUT /api/v1/notifications/preferences",
    # referral code and link (read only)
    "GET /api/v1/points/me/referrals",
}


def _concrete(path):
    return re.sub(r"\{[^}]+\}", "x", path)


def _bearer(user):
    token = create_access_token(user.id, role=user.role, token_version=0)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api(mock_db):
    _gate_app.dependency_overrides[get_db] = lambda: mock_db
    with TestClient(_gate_app, raise_server_exceptions=False) as c:
        yield c
    _gate_app.dependency_overrides.clear()


def _call(api, mock_db, user, method, path, **kwargs):
    mock_db.user.find_unique.return_value = user
    body = {} if method in ("POST", "PUT", "PATCH", "DELETE") else None
    if body is not None:
        kwargs.setdefault("json", body)
    return api.request(method, _concrete(path), headers=_bearer(user), **kwargs)


GATED = [
    (m, p) for m, p, deps in ROUTES
    if "get_current_user" in deps and not (deps & OPEN_DEPENDENCIES)
]
OPEN = [(m, p) for m, p, deps in ROUTES if deps & OPEN_DEPENDENCIES]


def _id(route):
    return f"{route[0]} {route[1]}"


def _one_per_area(routes):
    """The first gated route of each area (sessions, availability, ...), so the
    checks that repeat per account type stay quick; the PENDING check below runs
    on every gated route."""
    seen, picked = set(), []
    for method, path in routes:
        area = path.split("/")[3]
        if area not in seen:
            seen.add(area)
            picked.append((method, path))
    return picked


REPRESENTATIVE = _one_per_area(GATED)


# --- the classification is exactly the declared one --------------------------


def test_the_open_routes_are_exactly_the_declared_allowed_list():
    open_routes = {_id(r) for r in OPEN}
    assert open_routes == ALLOWED_FOR_PENDING


def test_the_gated_set_is_not_empty_and_covers_every_working_router():
    prefixes = {p.split("/")[3] for _, p in GATED}
    for needed in (
        "sessions", "availability", "patients", "reports", "reviews",
        "therapist", "points", "packages", "payments", "cart", "rate-change",
    ):
        assert needed in prefixes, needed


def test_the_service_area_routes_are_blocked_for_a_pending_therapist():
    # SCRUM-151: a base point decides which requests reach a therapist, so it is
    # set only after approval; the place search is the same screen's helper.
    new_routes = {
        "GET /api/v1/places/search",
        "GET /api/v1/places/in-range",
        "GET /api/v1/therapists/me/service-area",
        "PUT /api/v1/therapists/me/service-area",
    }
    assert new_routes <= {_id(r) for r in GATED}
    assert not new_routes & ALLOWED_FOR_PENDING


# --- blocked routes: 403, never 401 ------------------------------------------


@pytest.mark.parametrize("route", GATED, ids=_id)
def test_pending_therapist_is_refused_403_on_every_gated_route(api, mock_db, route):
    response = _call(api, mock_db, PENDING, *route)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == PENDING_MESSAGE


@pytest.mark.parametrize("route", REPRESENTATIVE, ids=_id)
def test_rejected_therapist_with_a_valid_token_is_refused_403(api, mock_db, route):
    response = _call(api, mock_db, REJECTED, *route)

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == REJECTED_MESSAGE


# --- allowed routes pass the gate --------------------------------------------


@pytest.mark.parametrize("route", OPEN, ids=_id)
@pytest.mark.parametrize("user", [PENDING, REJECTED], ids=["pending", "rejected"])
def test_the_allowed_routes_are_not_blocked_by_the_gate(api, mock_db, route, user):
    response = _call(api, mock_db, user, *route)

    # The handler may refuse for its own reasons with mocks (422 for a missing
    # upload, 404 for a missing row); what must not happen is the gate.
    assert response.status_code != 401, response.text
    assert PENDING_MESSAGE not in response.text
    assert REJECTED_MESSAGE not in response.text


def test_me_returns_the_pending_status(api, mock_db):
    response = _call(api, mock_db, PENDING, "GET", "/api/v1/auth/me")

    assert response.status_code == 200
    assert response.json()["status"] == "PENDING"


def test_a_rejected_therapist_can_still_read_me_to_see_why(api, mock_db):
    response = _call(api, mock_db, REJECTED, "GET", "/api/v1/auth/me")

    assert response.status_code == 200
    assert response.json()["status"] == "REJECTED"


def test_notifications_list_is_open_to_a_pending_therapist(api, mock_db):
    mock_db.notification.find_many.return_value = []
    mock_db.notification.count.return_value = 0

    response = _call(api, mock_db, PENDING, "GET", "/api/v1/notifications")

    assert response.status_code == 200


# --- approval unlocks the same token on the next request ---------------------

UNLOCKED_BY_APPROVAL = [
    ("GET", "/api/v1/therapist/payout-accounts"),
    ("GET", "/api/v1/sessions"),
    ("GET", "/api/v1/reports/therapist"),
]


@pytest.mark.parametrize("route", UNLOCKED_BY_APPROVAL, ids=_id)
def test_approval_unlocks_the_next_request_with_the_same_token(api, mock_db, route):
    method, path = route
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    mock_db.payoutaccount.find_many.return_value = []
    mock_db.session.find_many.return_value = []
    mock_db.session.count.return_value = 0
    mock_db.report.find_many.return_value = []
    mock_db.report.count.return_value = 0
    token = create_access_token(PENDING.id, role="THERAPIST", token_version=0)
    headers = {"Authorization": f"Bearer {token}"}

    mock_db.user.find_unique.return_value = PENDING
    blocked = api.request(method, path, headers=headers)
    # The admin approves; nothing about the token changes.
    mock_db.user.find_unique.return_value = APPROVED
    unlocked = api.request(method, path, headers=headers)

    assert blocked.status_code == 403
    assert blocked.json()["detail"] == PENDING_MESSAGE
    assert unlocked.status_code == 200, unlocked.text


@pytest.mark.parametrize("user", [APPROVED, MOCK_PATIENT, MOCK_ADMIN], ids=["approved", "patient", "admin"])
def test_other_accounts_never_see_the_pending_message(api, mock_db, user):
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    for method, path in REPRESENTATIVE:
        response = _call(api, mock_db, user, method, path)
        assert PENDING_MESSAGE not in response.text, _id((method, path))
        assert REJECTED_MESSAGE not in response.text, _id((method, path))
        assert response.status_code != 401, _id((method, path))


def test_a_patient_still_gets_their_own_403_on_therapist_only_routes(api, mock_db):
    response = _call(api, mock_db, MOCK_PATIENT, "GET", "/api/v1/therapists/me/dashboard")

    assert response.status_code == 403
    assert response.json().get("detail") != PENDING_MESSAGE


def test_payouts_are_still_approved_only_with_their_own_message(api, mock_db):
    # get_payout_therapist is unchanged: the gate answers first for a pending
    # therapist, and an approved patient-role caller still gets the payout 403.
    response = _call(api, mock_db, MOCK_PATIENT, "GET", "/api/v1/therapist/payouts")

    assert response.status_code == 403
    assert response.json()["detail"] == "Only an approved therapist can use payouts"


class TestAccessError:
    def test_pending_message(self):
        error = therapist_access_error(PENDING)
        assert error.status_code == 403
        assert error.detail == PENDING_VERIFICATION_MESSAGE == PENDING_MESSAGE

    def test_rejected_and_unknown_statuses_get_the_not_approved_message(self):
        for state in ("REJECTED", "SUSPENDED", None):
            error = therapist_access_error(_user(MOCK_THERAPIST_USER, status=state))
            assert error.status_code == 403
            assert error.detail == NOT_APPROVED_MESSAGE == REJECTED_MESSAGE

    def test_approved_therapist_patient_and_admin_pass(self):
        for user in (APPROVED, MOCK_PATIENT, MOCK_ADMIN):
            assert therapist_access_error(user) is None

    def test_a_patient_row_with_an_odd_status_is_not_a_therapist_problem(self):
        assert therapist_access_error(_user(MOCK_PATIENT, status="PENDING")) is None


def test_a_bad_token_is_still_401_not_403(api):
    response = api.get("/api/v1/sessions", headers={"Authorization": "Bearer nonsense"})

    assert response.status_code == 401


def test_a_revoked_session_is_still_401(api, mock_db):
    mock_db.user.find_unique.return_value = _user(PENDING, tokenVersion=3)
    token = create_access_token(PENDING.id, role="THERAPIST", token_version=0)

    response = api.get("/api/v1/sessions", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


# --- login: the three paths --------------------------------------------------


def _login_password(api, mock_db, user):
    with patch("app.routers.auth.authenticate_user", new_callable=AsyncMock, return_value=user):
        return api.post(
            "/api/v1/auth/login", json={"email": user.email, "password": "whatever1"}
        )


def _login_otp(api, mock_db, user):
    mock_db.user.find_unique.return_value = user
    with patch("app.routers.auth.verify_otp", new_callable=AsyncMock, return_value=True):
        return api.post(
            "/api/v1/auth/login-otp",
            json={"email": user.email, "code": "123456", "purpose": "login"},
        )


def _login_google(api, mock_db, user):
    mock_db.user.find_unique.return_value = _user(user, googleId="g-1")
    google = {"email": user.email, "name": user.name, "picture": None, "google_id": "g-1"}
    with patch(
        "app.routers.auth.verify_google_credential", new_callable=AsyncMock, return_value=google
    ):
        return api.post("/api/v1/auth/google", json={"credential": "id-token"})


LOGINS = [
    pytest.param(_login_password, id="password"),
    pytest.param(_login_otp, id="otp"),
    pytest.param(_login_google, id="google"),
]


@pytest.mark.parametrize("login", LOGINS)
def test_a_pending_therapist_logs_in_with_status_pending(api, mock_db, login):
    response = login(api, mock_db, PENDING)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["access_token"]
    assert body["user"]["status"] == "PENDING"
    assert body["user"]["role"] == "THERAPIST"


@pytest.mark.parametrize("login", LOGINS)
def test_a_rejected_therapist_is_still_refused_at_login(api, mock_db, login):
    response = login(api, mock_db, REJECTED)

    assert response.status_code == 403
    assert response.json()["detail"] == REJECTED_MESSAGE
    assert "access_token" not in response.json()


@pytest.mark.parametrize("login", LOGINS)
def test_an_approved_therapist_logs_in_as_before(api, mock_db, login):
    response = login(api, mock_db, APPROVED)

    assert response.status_code == 200
    assert response.json()["user"]["status"] == "APPROVED"


@pytest.mark.parametrize("login", LOGINS)
def test_the_token_a_pending_therapist_gets_works_for_me_and_not_for_sessions(
    api, mock_db, login
):
    token = login(api, mock_db, PENDING).json()["access_token"]
    mock_db.user.find_unique.return_value = PENDING
    headers = {"Authorization": f"Bearer {token}"}

    me = api.get("/api/v1/auth/me", headers=headers)
    sessions = api.get("/api/v1/sessions", headers=headers)

    assert me.status_code == 200
    assert me.json()["status"] == "PENDING"
    assert sessions.status_code == 403
    assert sessions.json()["detail"] == PENDING_MESSAGE


# --- login: the paths the first set stubs out --------------------------------
#
# `_login_password` replaces authenticate_user and `_login_google` finds the
# account by its Google id. These run the real password check and the
# first-Google-sign-in lookup by email, and the emailed sign-in code request.


def _login_password_for_real(api, mock_db, user):
    from app.services.auth import hash_password

    mock_db.user.find_unique.return_value = _user(user, password=hash_password("Secret#123"))
    return api.post("/api/v1/auth/login", json={"email": user.email, "password": "Secret#123"})


def _login_google_first_time(api, mock_db, user):
    """No account has this Google id yet: it is linked to the one with the email."""
    unlinked = _user(user, googleId=None)
    linked = _user(user, googleId="g-1")
    mock_db.user.find_unique.side_effect = [None, unlinked]
    mock_db.user.update.return_value = linked
    google = {"email": user.email, "name": user.name, "picture": None, "google_id": "g-1"}
    with patch(
        "app.routers.auth.verify_google_credential", new_callable=AsyncMock, return_value=google
    ):
        return api.post("/api/v1/auth/google", json={"credential": "id-token", "role": "THERAPIST"})


UNSTUBBED_LOGINS = [
    pytest.param(_login_password_for_real, id="password-real-check"),
    pytest.param(_login_google_first_time, id="google-first-sign-in"),
]


@pytest.mark.parametrize("login", UNSTUBBED_LOGINS)
def test_pending_therapist_signs_in_through_the_unstubbed_paths(api, mock_db, login):
    response = login(api, mock_db, PENDING)

    assert response.status_code == 200, response.text
    assert response.json()["access_token"]
    assert response.json()["user"]["status"] == "PENDING"


@pytest.mark.parametrize("login", UNSTUBBED_LOGINS)
def test_rejected_therapist_is_refused_through_the_unstubbed_paths(api, mock_db, login):
    response = login(api, mock_db, REJECTED)

    assert response.status_code == 403
    assert response.json()["detail"] == REJECTED_MESSAGE
    assert "access_token" not in response.json()


@pytest.mark.parametrize("login", UNSTUBBED_LOGINS)
def test_the_token_from_the_unstubbed_paths_reads_me(api, mock_db, login):
    token = login(api, mock_db, PENDING).json()["access_token"]
    mock_db.user.find_unique.side_effect = None
    mock_db.user.find_unique.return_value = PENDING

    me = api.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert me.status_code == 200
    assert me.json()["status"] == "PENDING"


def test_a_wrong_password_for_a_pending_therapist_is_still_401(api, mock_db):
    from app.services.auth import hash_password

    mock_db.user.find_unique.return_value = _user(PENDING, password=hash_password("Secret#123"))

    response = api.post(
        "/api/v1/auth/login", json={"email": PENDING.email, "password": "Wrong#1234"}
    )

    assert response.status_code == 401


def test_a_pending_therapist_is_sent_an_emailed_sign_in_code(api, mock_db):
    mock_db.user.find_unique.return_value = PENDING
    created = {"created": True, "to": PENDING.email, "name": PENDING.name, "code": "123456",
               "purpose": "login", "resend_after": 120}
    with patch(
        "app.routers.auth.create_otp", new_callable=AsyncMock, return_value=created
    ) as create_otp:
        response = api.post("/api/v1/auth/send-login-otp", json={"email": PENDING.email})

    assert response.status_code == 200, response.text
    create_otp.assert_awaited_once()


@pytest.mark.parametrize("user", [PENDING, REJECTED, APPROVED], ids=["pending", "rejected", "approved"])
def test_sms_sign_in_is_not_a_therapist_channel_in_any_status(user):
    """The SMS code sign-in is for patients (find_sms_account). A therapist, whatever
    their status, signs in with email and password, an emailed code or Google, so a
    pending therapist is not singled out by it."""
    import asyncio

    from app.services.phone_otp import find_sms_account

    db = AsyncMock()
    db.user.find_many.return_value = [_user(user, phoneE164="+9779812345678", phoneVerifiedAt="2026-01-01")]

    assert asyncio.run(find_sms_account(db, "+9779812345678")) is None
