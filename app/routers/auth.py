from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from datetime import datetime
from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.services.referrals import resolve_referrer
from app.services.rewards import issue_welcome_voucher
from prisma.enums import Role

from app import (
    ChangePasswordRequest,
    DeleteAccountRequest,
    EmailChangeConfirmRequest,
    EmailChangeRequest,
    ForgotPasswordRequest,
    GoogleAccountConflictError,
    GoogleAuthRequest,
    GoogleAuthUnavailableError,
    LoginRequest,
    ResetPasswordRequest,
    SendOtpRequest,
    SignupRequest,
    TokenResponse,
    UserResponse,
    UserUpdate,
    VerifyOtpRequest,
    authenticate_user,
    bump_token_version,
    create_access_token,
    create_therapist_signup,
    create_user,
    delete_user_devices,
    find_or_create_google_user,
    generate_referral_code,
    notify_referral_joined,
    generate_temp_password,
    get_current_user,
    get_current_user_lenient,
    get_db,
    hash_password,
    set_temporary_password,
    update_user,
    upsert_patient_profile,
    verify_google_credential,
    verify_password,
)
from app.media import first_photo_url
from app.services.email.notifications import (
    send_application_received_email,
    send_email_changed_notice,
)
from app.services.otp import (
    check_verified_otp,
    consume_verified_otp,
    create_otp,
    find_verified_otp,
    send_otp_email,
    verify_otp,
)
from app.services.phone import phone_columns, set_user_phone
from app.services.payout_retention import prepare_user_deletion

router = APIRouter(prefix="/auth", tags=["Auth"])


async def _user_with_photo(db: Prisma, user) -> UserResponse:
    """Serialize a user, attaching their profile photo (first mediaUrls entry)
    so avatars load from the auth session across the app."""
    response = UserResponse.model_validate(user)
    if user.role == "THERAPIST":
        therapist = await db.therapist.find_unique(where={"userId": user.id})
        media_urls = getattr(therapist, "mediaUrls", None)
        if therapist and isinstance(media_urls, str) and media_urls.strip():
            response = response.model_copy(update={"photo": first_photo_url(media_urls)})
    return response


async def token_response(db: Prisma, user) -> TokenResponse:
    """The body every sign-in route answers with: a fresh access token and the user."""
    token = create_access_token(
        user.id, role=user.role, token_version=user.tokenVersion or 0
    )
    return TokenResponse(
        access_token=token,
        user=await _user_with_photo(db, user),
    )


@router.post("/send-otp")
async def send_verification_otp(
    data: SendOtpRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    existing = await db.user.find_unique(where={"email": data.email.lower().strip()})
    if existing:
        # A registered email cannot request a signup code. Any signup flow for
        # this email is already complete — the user should log in instead.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    result = await create_otp(db, email=data.email, name=data.name, purpose="signup")
    if not result["created"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {result['resend_after']} seconds before requesting a new code",
        )

    ## Just for debuging
    # import os
    # if os.getenv("PRINT_OTP_TO_CONSOLE") == "1":
    #     print(f"[DEV ONLY] OTP for {result['to']}: {result['code']}",flush=True)

    # Email delivery happens in the background so a slow SMTP server never
    # blocks the signup flow.
    background_tasks.add_task(
        send_otp_email,
        result["to"],
        result["name"],
        result["code"],
        result["purpose"],
    )
    return {"message": "OTP sent successfully", "resend_after": result["resend_after"]}


@router.post("/send-login-otp")
async def send_login_otp(
    data: SendOtpRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    existing = await db.user.find_unique(where={"email": data.email.lower().strip()})
    if not existing:
        # Generic response so callers cannot probe for registered emails.
        return {"message": "OTP sent successfully", "resend_after": 120}

    result = await create_otp(db, email=data.email.lower().strip(), name=data.name or existing.name, purpose="login")
    if not result["created"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {result['resend_after']} seconds before requesting a new code",
        )
    background_tasks.add_task(
        send_otp_email,
        result["to"],
        result["name"],
        result["code"],
        result["purpose"],
    )
    return {"message": "OTP sent successfully", "resend_after": result["resend_after"]}


@router.post("/login-otp", response_model=TokenResponse)
async def login_with_otp(data: VerifyOtpRequest, db: Prisma = Depends(get_db)):
    valid = await verify_otp(db, email=data.email.lower().strip(), code=data.code, purpose="login")
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification code",
        )

    user = await db.user.find_unique(where={"email": data.email.lower().strip()})
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found with this email",
        )

    if user.role == "THERAPIST" and user.status != "APPROVED":
        detail = (
            "Your application is under review. You will be able to log in once it is approved."
            if user.status == "PENDING"
            else "Your application was not approved. Please contact support."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    return await token_response(db, user)


@router.post("/verify-otp")
async def verify_email_otp(data: VerifyOtpRequest, db: Prisma = Depends(get_db)):
    valid = await verify_otp(db, email=data.email.lower().strip(), code=data.code, purpose=data.purpose)
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification code",
        )
    return {"verified": True}


@router.post("/signup", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def signup(
    data: SignupRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    existing = await db.user.find_unique(where={"email": data.email.lower().strip()})
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered",
        )

    not_verified = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Email not verified. Please verify your email first.",
    )
    verified_otp = await find_verified_otp(db, data.email.lower().strip(), "signup")
    if not verified_otp:
        raise not_verified

    payload = data.model_dump()

    role_val = (data.role or "PATIENT").upper()
    if role_val not in ("PATIENT", "THERAPIST"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid role",
        )

    user_data = {
        "name": payload["name"],
        "email": payload["email"],
        "password": payload["password"],
        "role": getattr(Role, role_val, Role.PATIENT),
        "city": payload.get("city"),
        "address": payload.get("address"),
        **phone_columns(payload.get("phone"), allow_clear=True),
        "specialty": payload.get("specialty"),
    }

    if role_val == "PATIENT":
        if not payload.get("password"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password is required",
            )
        user_data["referralCode"] = generate_referral_code()
        # Patients are auto-verified/active at signup — no admin approval needed.
        user_data["status"] = "APPROVED"

    if role_val == "THERAPIST":
        # Therapists require admin verification before they become active.
        user_data["status"] = "PENDING"
        # Given now so the code and link work the moment they are approved.
        user_data["referralCode"] = generate_referral_code()
        # Therapists apply without a password. Store a random placeholder that is
        # never emailed — the admin approval step replaces it with a real
        # temporary password that is emailed to the therapist.
        if not payload.get("password"):
            user_data["password"] = generate_temp_password()
            user_data["mustChangePassword"] = True

    # Referral attribution: captured only here, at signup, and never changed
    # afterwards -- retro-attribution would let anyone claim a referral after
    # the fact. Which role may refer which lives in app.services.referrals.
    referrer = await resolve_referrer(
        db,
        payload.get("referralCode"),
        referee_role=user_data["role"],
        referee_email=data.email,
        referee_phone=payload.get("phone"),
    )
    if referrer:
        user_data["referredByCode"] = payload["referralCode"].strip().upper()
        user_data["referredById"] = referrer.id

    if not await consume_verified_otp(db, verified_otp):
        raise not_verified

    user = await create_user(db, user_data)

    if role_val == "PATIENT":
        dob_value = payload.get("dob")
        if dob_value:
            try:
                dob_value = datetime.fromisoformat(dob_value)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid dob format. Use YYYY-MM-DD.",
                )

        await upsert_patient_profile(
            db,
            user.id,
            {
                "name": user.name,
                "phone": user.phone or "",
                "city": user.city or "Kathmandu",
                "address": user.address,
                "gender": payload.get("gender") or "Any",
                "dob": dob_value,
            },
        )

    # The referrer has no other way to learn their code was used: the payout
    # only comes much later, when the new patient completes a first session.
    if user_data.get("referredById"):
        background_tasks.add_task(
            notify_referral_joined,
            db,
            referrer_user_id=user_data["referredById"],
            joiner_name=user.name,
            joiner_user_id=user.id,
        )

    if user_data.get("referredById") and role_val == "PATIENT":
        await issue_welcome_voucher(db, user.id)

    if role_val == "THERAPIST":
        await create_therapist_signup(db, user, payload)

    # Therapist applications require admin approval before they can log in to
    # normal pages, so no access token is issued at signup.
    if role_val == "THERAPIST":
        background_tasks.add_task(send_application_received_email, user.email, user.name)
        return TokenResponse(
            access_token=None,
            user=await _user_with_photo(db, user),
        )

    return await token_response(db, user)


@router.post("/login", response_model=TokenResponse)
async def login(data: LoginRequest, db: Prisma = Depends(get_db)):
    user = await authenticate_user(db, data.email.lower().strip(), data.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )
    if user.role == "THERAPIST" and user.status != "APPROVED":
        detail = (
            "Your application is under review. You will be able to log in once it is approved."
            if user.status == "PENDING"
            else "Your application was not approved. Please contact support."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )
    return await token_response(db, user)


@router.get("/me", response_model=UserResponse)
async def me(
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    return await _user_with_photo(db, current_user)


@router.put("/me", response_model=UserResponse)
async def update_my_profile(
    data: UserUpdate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    fields = data.model_dump(exclude_none=True)
    phone = fields.pop("phone", None)
    user = current_user
    if fields or phone is None:
        user = await update_user(db, current_user.id, fields)
    if phone is not None:
        user = await set_user_phone(db, current_user.id, phone, allow_clear=True)
    return await _user_with_photo(db, user)


def password_reuse_error() -> HTTPException:
    # 422 (not 400): clients treat 400 on the reset form as a wrong/expired code.
    return HTTPException(
        status_code=422,
        detail="You cannot reuse a previously used password. Please choose a new password.",
    )


@router.post("/forgot-password")
async def forgot_password(
    data: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    existing = await db.user.find_unique(where={"email": data.email.lower().strip()})
    if not existing:
        # Never disclose whether an address is registered: behave exactly like a
        # successful request without touching the DB or sending mail.
        return {"message": "OTP sent successfully", "resend_after": 120}

    result = await create_otp(
        db, email=data.email, name=data.name or existing.name, purpose="password_reset"
    )
    if not result["created"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {result['resend_after']} seconds before requesting a new code",
        )
    background_tasks.add_task(
        send_otp_email,
        result["to"],
        result["name"],
        result["code"],
        result["purpose"],
    )
    return {"message": "OTP sent successfully", "resend_after": result["resend_after"]}


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(data: ResetPasswordRequest, db: Prisma = Depends(get_db)):
    # A reset must never reveal whether an email exists, and the submitted code
    # must be checked against a *fresh* OTP -- not against any historic
    # "verified" record, which previously authorized unlimited resets forever.
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid or expired verification code",
    )

    existing = await db.user.find_unique(where={"email": data.email})
    if not existing:
        raise invalid

    # One verification authorizes exactly one reset, and guesses at the code
    # count against the usual attempt limit.
    record = await find_verified_otp(db, data.email, "password_reset")
    if record is None or not await check_verified_otp(db, record, data.code):
        raise invalid

    # Only after the code checked out (so an unauthenticated caller cannot probe
    # the current password) and before it is spent (so the user can retry with
    # another password on the same code).
    if verify_password(data.new_password, existing.password):
        raise password_reuse_error()

    # One verification authorizes exactly one reset.
    if not await consume_verified_otp(db, record):
        raise invalid
    await update_user(
        db,
        existing.id,
        {
            "password": hash_password(data.new_password),
            "mustChangePassword": False,
            "hasPassword": True,
            # Every outstanding session was issued before the reset.
            "tokenVersion": {"increment": 1},
        },
    )
    await delete_user_devices(db, existing.id)


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    data: ChangePasswordRequest,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    # A Google-created account's stored password is a random secret the user
    # never saw, so there is no current password to ask for: the bearer token
    # is the proof of identity for setting the first one.
    if getattr(current_user, "hasPassword", True):
        if not data.current_password or not verify_password(
            data.current_password, current_user.password
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Current password is incorrect",
            )
    if verify_password(data.new_password, current_user.password):
        raise password_reuse_error()
    await update_user(
        db,
        current_user.id,
        {
            "password": hash_password(data.new_password),
            "mustChangePassword": False,
            "hasPassword": True,
        },
    )


EMAIL_CHANGE_PURPOSE = "email_change"
EMAIL_IN_USE_MESSAGE = "That email is already in use."
EMAIL_UNCHANGED_MESSAGE = "That is already your email address."


def _check_may_change_email(user) -> None:
    if user.role not in ("PATIENT", "THERAPIST"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin emails cannot be changed here.",
        )
    if getattr(user, "googleId", None):
        # The Google link is pinned to the Google address, so changing it here
        # would silently break (or hijack) that sign-in.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This account is linked to Google. Change your email in your "
                "Google account instead."
            ),
        )


async def _email_taken(db: Prisma, email: str, *, except_user_id: str) -> bool:
    other = await db.user.find_first(
        where={
            "email": {"equals": email, "mode": "insensitive"},
            "id": {"not": except_user_id},
        }
    )
    return other is not None


@router.post("/email-change/request")
async def request_email_change(
    data: EmailChangeRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Step 1: mail a code to the NEW address. Nothing changes until step 2."""
    _check_may_change_email(current_user)
    new_email = data.newEmail
    if new_email == (current_user.email or "").strip().lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=EMAIL_UNCHANGED_MESSAGE
        )
    if await _email_taken(db, new_email, except_user_id=current_user.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=EMAIL_IN_USE_MESSAGE
        )

    result = await create_otp(
        db, email=new_email, name=current_user.name, purpose=EMAIL_CHANGE_PURPOSE
    )
    if not result["created"]:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Please wait {result['resend_after']} seconds before requesting a new code",
        )
    background_tasks.add_task(
        send_otp_email,
        result["to"],
        result["name"],
        result["code"],
        result["purpose"],
    )
    return {"message": "OTP sent successfully", "resend_after": result["resend_after"]}


@router.post("/email-change/confirm", response_model=UserResponse)
async def confirm_email_change(
    data: EmailChangeConfirmRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Step 2: the code mailed to the new address proves it is theirs. Sessions
    stay valid: the token names the user, not the address."""
    _check_may_change_email(current_user)
    new_email = data.newEmail
    if new_email == (current_user.email or "").strip().lower():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=EMAIL_UNCHANGED_MESSAGE
        )
    # Before the code is spent, so a taken address does not burn a good code.
    if await _email_taken(db, new_email, except_user_id=current_user.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=EMAIL_IN_USE_MESSAGE
        )
    # The code is stored against the address it was mailed to, so one issued
    # for address A can never confirm address B.
    if not await verify_otp(
        db, email=new_email, code=data.code, purpose=EMAIL_CHANGE_PURPOSE
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification code",
        )
    old_email = current_user.email
    try:
        user = await update_user(db, current_user.id, {"email": new_email})
    except UniqueViolationError:
        # Someone claimed the address between the check and the write.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=EMAIL_IN_USE_MESSAGE
        )
    if old_email:
        background_tasks.add_task(
            send_email_changed_notice, old_email, current_user.name, new_email
        )
    return await _user_with_photo(db, user)


@router.post("/delete-account", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account(
    data: DeleteAccountRequest,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if data.password:
        if not verify_password(data.password, current_user.password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Current password is incorrect",
            )
    await prepare_user_deletion(db, current_user.id)
    # Their photo files first: the cascade below removes the rows that say where
    # the files are.
    from app.routers.uploads import remove_user_photos

    await remove_user_photos(db, current_user.id)
    await db.user.delete(where={"id": current_user.id})


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout():
    return None


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all_devices(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    await bump_token_version(db, current_user.id)
    await delete_user_devices(db, current_user.id)
    return None


@router.post("/google", response_model=TokenResponse)
async def google_auth(
    data: GoogleAuthRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    try:
        google_user = await verify_google_credential(data.credential)
    except GoogleAuthUnavailableError as e:
        # Misconfiguration or Google outage — not the caller's fault.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        )
    if not google_user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google credential",
        )

    try:
        user, created = await find_or_create_google_user(
            db, google_user, role=data.role, referral_code=data.referralCode
        )
    except GoogleAccountConflictError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    if created and getattr(user, "referredById", None):
        await issue_welcome_voucher(db, user.id)
        background_tasks.add_task(
            notify_referral_joined,
            db,
            referrer_user_id=user.referredById,
            joiner_name=user.name,
            joiner_user_id=user.id,
        )

    if user.role == "THERAPIST" and user.status != "APPROVED":
        detail = (
            "Your application is under review. You will be able to log in once it is approved."
            if user.status == "PENDING"
            else "Your application was not approved. Please contact support."
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    return await token_response(db, user)


@router.post("/check-email")
async def check_email(data: dict, db: Prisma = Depends(get_db)):
    email = data.get("email", "")
    user = await db.user.find_unique(where={"email": email})
    # Do not disclose the account's role to unauthenticated callers.
    return {"exists": user is not None}
