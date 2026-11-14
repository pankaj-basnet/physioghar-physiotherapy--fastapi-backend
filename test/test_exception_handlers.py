"""The production error envelope (`register_exception_handlers`), which the shared test app omits."""

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import get_admin_user, get_db
from app.exceptions import RateLimitedError, register_exception_handlers
from app.routers import admin_notification_templates_router
from app.services.notification_template_store import invalidate_cache

from .conftest import MOCK_ADMIN

BOOKED = "/api/v1/admin/notification-templates/SESSION_BOOKED/PATIENT"


def _app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    return app


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


class TestRateLimitedError:
    def test_resend_after_is_in_the_body_and_the_retry_after_header(self):
        app = _app()

        @app.get("/slow")
        async def slow():
            raise RateLimitedError(42, "Please wait 42 seconds before requesting a new code")

        response = _client(app).get("/slow")

        body = response.json()
        assert response.status_code == 429
        assert body["resendAfter"] == 42
        assert body["message"] == "Please wait 42 seconds before requesting a new code"
        assert body["success"] is False
        assert response.headers["Retry-After"] == "42"

    def test_other_errors_carry_no_resend_after(self):
        app = _app()

        @app.get("/boom")
        async def boom():
            raise HTTPException(429, detail="slow down")

        response = _client(app).get("/boom")

        assert "resendAfter" not in response.json()


class TestHttpExceptionHandler:
    def test_a_dict_detail_is_returned_under_detail(self):
        app = _app()

        @app.get("/boom")
        async def boom():
            raise HTTPException(
                422, detail={"message": "x", "unknownPlaceholders": ["a"]}
            )

        response = _client(app).get("/boom")

        body = response.json()
        assert response.status_code == 422
        assert body["detail"] == {"message": "x", "unknownPlaceholders": ["a"]}
        assert body["message"] == "x"
        assert body["success"] is False
        assert {"requestId", "timestamp"} <= set(body)

    def test_a_dict_detail_without_a_message_falls_back_to_its_text(self):
        app = _app()

        @app.get("/boom")
        async def boom():
            raise HTTPException(429, detail={"error": "slow down"})

        body = _client(app).get("/boom").json()

        assert body["detail"] == {"error": "slow down"}
        assert body["message"] == str({"error": "slow down"})

    def test_a_string_detail_keeps_the_existing_envelope(self):
        app = _app()

        @app.get("/boom")
        async def boom():
            raise HTTPException(404, detail="Nope")

        body = _client(app).get("/boom").json()

        assert body["message"] == "Nope"
        assert "detail" not in body
        assert body["success"] is False


class TestAdminTemplatesThroughTheRealHandlers:
    @pytest.fixture
    def admin(self, mock_db):
        invalidate_cache()
        app = _app()
        app.include_router(admin_notification_templates_router, prefix="/api/v1")
        app.dependency_overrides[get_db] = lambda: mock_db
        app.dependency_overrides[get_admin_user] = lambda: MOCK_ADMIN
        return _client(app)

    def test_put_sends_the_contract_422_body(self, admin, mock_db):
        response = admin.put(
            f"{BOOKED}/en", json={"title": "{nope}", "body": "{when}"}
        )

        assert response.status_code == 422
        body = response.json()
        assert body["detail"]["unknownPlaceholders"] == ["nope"]
        assert "{nope}" in body["detail"]["message"]
        assert body["message"] == body["detail"]["message"]
        mock_db.notificationtemplate.upsert.assert_not_awaited()

    def test_preview_sends_the_contract_422_body(self, admin):
        response = admin.post(
            f"{BOOKED}/en/preview", json={"title": "{ when }", "body": "b"}
        )

        assert response.status_code == 422
        detail = response.json()["detail"]
        assert "{ when }" in detail["message"]
        assert detail["unknownPlaceholders"] == []
