import json
from typing import Literal
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Values that are shipped in docs/examples and must never be trusted as a real
# signing key. If one is in use the app refuses to start rather than allowing
# anyone who read the repo to forge tokens.
_PLACEHOLDER_SECRETS = {
    "super-secret-key-change-in-production",
    "your-secret-key-here",
    "changeme",
    "change-me",
    "secret",
    "password",
}
_MIN_SECRET_LENGTH = 16
_ALLOWED_ALGORITHMS = {"HS256", "HS384", "HS512"}


class Settings(BaseSettings):
    # extra="forbid" surfaces typos in env keys instead of silently ignoring
    # them. The same `.env` also feeds docker-compose, so any key compose
    # needs (e.g. POSTGRES_PASSWORD) must be declared below or the app refuses
    # to start.
    model_config = SettingsConfigDict(env_file=".env", extra="forbid")

    database_url: str = "postgresql://postgres:postgres@localhost:5432/physioversecore"

    # Used by docker-compose to provision Postgres and assemble DATABASE_URL.
    # The app itself never reads it, but it lives in the shared `.env`, so it
    # is declared here to satisfy the strict extra="forbid" validation above.
    postgres_password: str = ""

    secret_key: str = "super-secret-key-change-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    jwt_issuer: str = "sahayatri-physio"
    jwt_audience: str = "sahayatri-physio"
    backend_port: int = Field(
        default=8000,
        validation_alias=AliasChoices("PORT", "BACKEND_PORT"),
    )
    uvicorn_reload: bool = True
    
    redis_url: str = "redis://localhost:6379/0"
    rate_limit_enabled: bool = True
    rate_limit_default_limit: int = 100
    rate_limit_default_window: int = 60
    rate_limit_storage_backend: str = "redis"

    cors_origins: str = '["http://localhost:3000", "https://physiocore.com", "https://www.physiocore.com"]'

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from_name: str = "Sahayatri Physio"
    smtp_from_email: str = "noreply@sahayatri.np"
    smtp_use_tls: bool = True

    otp_expire_minutes: int = 5
    otp_length: int = 6
    otp_max_attempts: int = 5
    otp_resend_cooldown_seconds: int = 120

    # OAuth client ID(s) whose ID tokens /auth/google accepts. Comma-separate
    # several (web, Android, iOS) — each platform has its own client ID. The
    # ID-token flow needs no client secret; it is kept only for compatibility.
    google_client_id: str = ""
    google_client_secret: str = ""

    # --- Push notifications (Firebase Cloud Messaging) ---
    # Service-account key as a JSON string, or a path to the key file. With
    # neither set, pushes are logged at debug level and dropped.
    firebase_credentials_json: str = ""
    firebase_credentials_file: str = ""
    push_enabled: bool = True

    # Visit reminders (24 hours and 1 hour before a visit). The loop runs inside
    # the API process; turn it off for dev and test environments.
    reminders_enabled: bool = True

    # --- SMS (OTP by text message) ---
    # "none" sends nothing: OTPs go by email, or the phone-verify flow answers
    # 503. "console" logs the recipient and the code at INFO for local work and
    # is refused when the API runs without reload (production). "sparrow"
    # needs the token and sender ID from the Sparrow SMS dashboard.
    sms_provider: Literal["none", "sparrow", "console"] = "none"
    sparrow_token: str = ""
    sparrow_base_url: str = "https://api.sparrowsms.com/v2"
    sms_sender_id: str = ""
    sms_timeout_seconds: float = Field(10, gt=0, allow_inf_nan=False)
    # Used for estimates and the monthly cap only; Sparrow does not report cost.
    sms_cost_per_sms_npr: float = Field(2.0, gt=0, allow_inf_nan=False)
    sms_monthly_cap_npr: float = Field(5000, ge=0, allow_inf_nan=False)
    sms_daily_cap_count: int = Field(500, ge=0)
    sms_low_credit_threshold: float = Field(50, ge=0, allow_inf_nan=False)

    # A patient can rate a completed visit for this many days, and edit the
    # review for this many hours after writing it.
    review_rating_window_days: int = 14
    review_edit_window_hours: int = 48

    # Therapist payouts: the smallest and largest single request (rupees), and
    # how many days after a visit its money stays on hold before it is available.
    payout_min_npr: int = 1000
    payout_max_npr: int = 30000
    payout_hold_days: int = 7

    upload_dir: str = "./Upload"

    # --- Chat (docs/chat.md) ---
    # Comma-separated "keyId:base64key" pairs, newest first. Generate one with
    #   uv run python -m app.services.chat.crypto generate-key
    # Empty: the API still boots, but every chat route answers 503. Back the key
    # up apart from the database: without it no message can ever be read again.
    chat_encryption_keys: str = ""
    # Largest attachment, in megabytes. Keep the web and mobile limits in sync.
    chat_max_upload_mb: int = Field(10, ge=1, le=100)
    # False: chat pushes say only "New message", never the text.
    chat_push_show_preview: bool = True
    # True fans WebSocket events out through Redis (REDIS_URL), which is required
    # once the API runs as more than one process or server.
    chat_redis_enabled: bool = False
    # How long a signed attachment link stays valid.
    chat_attachment_url_ttl_hours: int = Field(24, ge=1, le=168)

    # Public base URL of the Next.js frontend — used to build payment gateway
    # return/callback URLs (Khalti return_url, etc.). Must be publicly reachable
    # when gateways need to redirect the user back.
    app_public_url: str = "http://localhost:3000"

    # --- Payment Gateway: eSewa (ePay v2) ---
    esewa_env: str = "uat"
    esewa_product_code: str = "EPAYTEST"
    esewa_secret_key: str = ""
    esewa_success_url: str = "http://localhost:3000/api/webhooks/payments/esewa"
    esewa_failure_url: str = "http://localhost:3000/api/webhooks/payments/esewa"

    # --- Payment Gateway: Khalti / IME (KPG-2 Web Checkout) ---
    khalti_env: str = "test"
    khalti_secret_key: str = ""
    khalti_public_key: str = ""
    khalti_return_url: str = "http://localhost:3000/api/webhooks/payments/khalti"

    # --- Payment Gateway: Fonepay — pending merchant onboarding ---
    # The rail refuses every payment until the official integration ships;
    # these are declared so a filled-in .env does not fail extra="forbid".
    fonepay_env: str = "test"
    fonepay_merchant_code: str = ""
    fonepay_secret_key: str = ""
    fonepay_return_url: str = "http://localhost:3000/api/webhooks/payments/fonepay"

    # --- Payment Gateway: Stripe — pending merchant eligibility ---
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_success_url: str = "http://localhost:3000/book/confirmation"
    stripe_cancel_url: str = "http://localhost:3000/book/confirmation?status=cancelled"

    # Gateway payments still PENDING after this many minutes are re-checked
    # with the provider by reconciliation.
    payment_reconcile_after_minutes: int = 10

    # Admins pay every refund by hand. True sends refunds to provider APIs instead.
    refunds_auto_execute: bool = False
    # A hand-paid refund still waiting after this many hours alerts the admins.
    refund_overdue_after_hours: int = 48

    # Refuse bookings from patients who haven't accepted the current consent
    # form. Off until every client (incl. the mobile app) shows the form, so an
    # older app build isn't locked out of booking.
    consent_enforce_booking: bool = False

    # Refuse bookings until the patient has verified their phone by SMS code.
    # Off for now: a patient with a phone number on file can book without
    # verifying it. Turn on (BOOKING_REQUIRES_VERIFIED_PHONE=true) to bring the
    # check back.
    booking_requires_verified_phone: bool = False

    # --- Payment Gateway: ConnectIPS (NCHL) — Phase 2 ---
    connectips_env: str = "uat"
    connectips_merchant_id: str = ""
    connectips_app_id: str = ""
    connectips_app_name: str = ""
    connectips_app_password: str = ""
    connectips_pfx_path: str = ""
    connectips_pfx_password: str = ""

    @field_validator("secret_key")
    @classmethod
    def _validate_secret_key(cls, value: str) -> str:
        secret = (value or "").strip()
        if (
            not secret
            or secret.lower() in _PLACEHOLDER_SECRETS
            or len(secret) < _MIN_SECRET_LENGTH
        ):
            raise ValueError(
                "SECRET_KEY must be a strong, unique value "
                f"(at least {_MIN_SECRET_LENGTH} characters, not a known "
                "placeholder). Generate one with:\n"
                '  python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return secret

    @field_validator("sms_provider", mode="before")
    @classmethod
    def _normalise_sms_provider(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower() or "none"
        return value

    @model_validator(mode="after")
    def _validate_sms(self) -> "Settings":
        if self.sms_provider == "sparrow" and not (
            self.sparrow_token.strip() and self.sms_sender_id.strip()
        ):
            raise ValueError(
                "SMS_PROVIDER=sparrow requires SPARROW_TOKEN and SMS_SENDER_ID"
            )
        if self.sms_provider == "sparrow" and not self.sparrow_base_url.strip().lower().startswith(
            "https://"
        ):
            raise ValueError(
                "SPARROW_BASE_URL must start with https:// when SMS_PROVIDER=sparrow "
                "(the API token travels in the request)"
            )
        if self.sms_provider == "console" and not self.uvicorn_reload:
            raise ValueError(
                "SMS_PROVIDER=console logs OTP codes and is refused when "
                "UVICORN_RELOAD is false (production); use sparrow or none"
            )
        return self

    @field_validator("esewa_env")
    @classmethod
    def _validate_esewa_env(cls, value: str) -> str:
        env = (value or "").strip().lower()
        if env not in {"uat", "prod"}:
            raise ValueError(f"ESEWA_ENV must be 'uat' or 'prod', got {value!r}")
        return env

    @field_validator("khalti_env")
    @classmethod
    def _validate_khalti_env(cls, value: str) -> str:
        env = (value or "").strip().lower()
        if env not in {"test", "live"}:
            raise ValueError(f"KHALTI_ENV must be 'test' or 'live', got {value!r}")
        return env

    @model_validator(mode="after")
    def _validate_payment_urls(self) -> "Settings":
        def public(url: str, name: str) -> None:
            parsed = urlparse((url or "").strip())
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost"):
                raise ValueError(
                    f"{name} must be a public https:// URL in live mode, got {url!r}"
                )

        # A typo in the env selector used to fall through to the sandbox while
        # the merchant panel was live. Validate it, and refuse localhost return
        # URLs once real money can be charged.
        if self.esewa_env == "prod":
            public(self.esewa_success_url, "ESEWA_SUCCESS_URL")
            public(self.esewa_failure_url, "ESEWA_FAILURE_URL")
        if self.khalti_env == "live":
            public(self.khalti_return_url, "KHALTI_RETURN_URL")
            public(self.app_public_url, "APP_PUBLIC_URL")
        return self

    @field_validator("algorithm")
    @classmethod
    def _validate_algorithm(cls, value: str) -> str:
        algorithm = (value or "").strip().upper()
        if algorithm not in _ALLOWED_ALGORITHMS:
            raise ValueError(
                f"ALGORITHM must be one of {sorted(_ALLOWED_ALGORITHMS)}, got {value!r}"
            )
        return algorithm

    @property
    def cors_origin_list(self) -> list[str]:
        return json.loads(self.cors_origins)

    @property
    def google_client_id_list(self) -> list[str]:
        return [cid.strip() for cid in self.google_client_id.split(",") if cid.strip()]


settings = Settings()
