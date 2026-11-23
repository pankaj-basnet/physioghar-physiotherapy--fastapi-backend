# Therapists who are not verified yet (SCRUM-136)

A therapist signs up `PENDING`, and **can log in straight away**. Until an admin
approves them the API lets them use only the application, profile, notification
and account routes; everything else is refused server-side, so a client that
hides a menu entry is a courtesy, not the control.

Code: `app/services/therapist_access.py` (the rule and the two messages),
`app/deps.py` (`get_current_user`, `get_current_user_lenient`),
`app/services/therapist_requirements.py` (what a therapist must provide),
`app/services/therapist_application.py` (the status payload and the submit
check). Tests: `test/test_pending_therapist_access.py`,
`test/test_therapist_registration_requirements.py`.

## Login

`POST /auth/login`, `POST /auth/login-otp` and `POST /auth/google` answer 200 with
the normal token response for a `PENDING` therapist. `user.status` is `"PENDING"`
in the body; the apps use it to show the pending-verification view.

A `REJECTED` therapist is still refused at login with **403**
`Your application was not approved. Please contact support.` An admin
suspension stores the same `REJECTED`, so it reads the same.

Password, OTP and Google are the only therapist login routes. The phone-number
login (`/auth/phone/login`) only finds patients.

Signup itself still issues **no token** (`POST /auth/signup` returns
`access_token: null`, status `PENDING`); the applicant signs in afterwards. A
therapist who signed up without a password signs in with an email code.

## The gate

The status is read from the database on every request, so approval takes effect
on the very next call with the token the therapist already holds. There is no
refresh.

- Routes a pending therapist may call depend on `get_current_user_lenient`
  (or `get_therapist_user`, for the application routes).
- Every other authenticated route depends on `get_current_user`, which refuses a
  therapist who is not `APPROVED` with **403**:

  | Account status | Message |
  |---|---|
  | `PENDING` | `Your account is pending verification. This unlocks once an admin approves your profile.` |
  | `REJECTED` (or any other non-approved status) | `Your application was not approved. Please contact support.` |

  It is a 403 on purpose: apps treat 401 as an expired session and sign the user
  out. 401 is still returned for a missing, malformed or revoked token.
- Patients and admins are unaffected. `get_payout_therapist` is unchanged
  (approved therapists only, its own 403 message).

A new route is blocked for a pending therapist until it is deliberately switched
to the lenient dependency. `test_the_open_routes_are_exactly_the_declared_allowed_list`
fails if the set of open routes changes without that list being updated.

### Allowed for a pending (or rejected) therapist

| Area | Routes |
|---|---|
| Account | `GET/PUT /auth/me`, `POST /auth/change-password`, `POST /auth/logout-all`, `POST /auth/delete-account`, `POST /auth/email-change/request`, `POST /auth/email-change/confirm`, `POST /auth/phone/send-otp`, `POST /auth/phone/verify-otp`; public ones need no token: `POST /auth/logout`, password reset (`/auth/forgot-password`, `/auth/reset-password`) |
| Application and profile | `GET /therapists/me`, `GET/PUT /therapists/me/profile`, `GET /therapists/me/application-status`, `GET /therapists/me/application-sections`, `PUT /therapists/me/application` |
| Bio and portfolio | `GET /therapists/me/portfolio/options`, `POST /therapists/me/documents/{slot}`, `POST /therapists/me/certifications`, `PUT` and `DELETE /therapists/me/certifications/{id}`, `POST /therapists/me/work-photos`, `DELETE /therapists/me/work-photos/{id}` (see `therapist_portfolio.md`) |
| Their documents and photo | `POST /uploads/therapist-application` (public), `POST /uploads/therapists/{id}`, `POST /uploads/therapists/{id}/documents`, `POST` and `DELETE /uploads/therapists/{id}/photo`, `GET /uploads/therapists/{id}/{file}`, `GET /uploads/applications/{session}/{file}` |
| Notifications | `GET /notifications`, `POST /notifications/read-all`, `POST /notifications/{id}/read`, `POST /notifications/devices`, `POST /notifications/devices/unregister`, `GET/PUT /notifications/preferences` |
| Referral | `GET /points/me/referrals` (code and link, read only) |
| Public | everything that needs no token: settings, packages and therapist listings, clinics, services, products, coverage |

### Blocked (403 with the message above)

Sessions (list, start, end, confirm, dispute, reschedule, cancel), availability
and schedule (working hours, slots, blocks, recurring, leave requests), patients,
reports, reviews, earnings, payouts and payout accounts, points balance,
transactions, vouchers, rewards and redemption, packages, cart and orders,
payments and refunds, rate-change requests, complaints (list and file, which sit
under `/admin/complaints`), `GET /therapists/me/dashboard`,
`GET /therapists/me/reviews`, `GET /therapists/{id}/slots`,
`POST /therapists`, `PUT/DELETE /therapists/{id}`, patient photo and
prescription and complaint-evidence uploads, and every admin route.

## Not bookable

Listings and `GET /therapists/{id}` (and its reviews) only show `APPROVED`
therapists, except to the owner and admins. `create_session` (used by
`POST /sessions`, `POST /payments/process` and package scheduling) also refuses a
therapist whose account is `PENDING` or `REJECTED`: 400
`This therapist is not available for booking.`

## What a therapist must provide

Therapist signup (`POST /auth/signup`) and the application's submit step
(`PUT /therapists/me/application`) both require:

| Missing | Message (HTTP 400) |
|---|---|
| Phone number | `A phone number is required` |
| Location (city) | `A location is required` |
| NMC license document | `An NMC license document is required` |
| Certification document | `A certification document is required` |

Several missing items are joined with `; ` in the one `detail`, in the order of
the table. A malformed phone number is still the phone rules' 422
(`Enter a valid Nepali mobile number`). Signup checks run before the email code is
consumed, so the applicant can fix the form and retry with the same code.

- The phone is validated by `app/services/phone.py` and stored in `User.phone`.
- The location is the city (`Therapist.city` / `User.city`): the only location the
  signup and the application collect. `User.address` stays optional.
- A document counts when it has a file and an admin has not marked it `Rejected`.
  The certification is an exact type (`Certification`, `Certificate`, `Degree
  Certificate`, `Educational Certificate`; an `Experience Certificate` does not
  count); `nmc` or `licen…` is the licence, matched loosely. The clients send
  `NMC license` and `Certification`.
- The submit check judges the application as it would stand after the request:
  what is stored, with the `personal` fields in the request laid over it.

## `GET /therapists/me/application-status`

The original `status` (`INCOMPLETE`, `SUBMITTED`, `CHANGES_REQUIRED`, `APPROVED`,
`REJECTED`) and `feedback` are unchanged. Added, all defaulted:

| Field | Meaning |
|---|---|
| `verificationStatus` | `PENDING`, `APPROVED` or `REJECTED`: the account status that drives the gate |
| `documents` | `[{id, documentType, documentUrl, fileName, fileSize, status, note, uploadedAt}]`; `status` is `Pending review`, `Verified` or `Rejected` |
| `note` | the latest admin note on a rejected document, or `null` |
| `isComplete` | whether the four requirements above are met |
| `missing` | codes of what is not met: `PHONE`, `LOCATION`, `NMC_LICENSE`, `CERTIFICATION` |
| `missingMessages` | the same, as the messages in the table above |

## Documents after approval

Only the first review of an application decides the account: a verdict on a
document (`PUT /admin/verifications/{id}`) changes `User.status`,
`Therapist.applicationStatus`, the referral award/reversal and the
approval/rejection email only while the therapist is not yet `APPROVED`. A
document rejected after approval leaves the account approved.

Files in `Upload/Therapists/{id}/` (`GET /uploads/therapists/{id}/{file}`): the
profile photo, the work photos and their thumbnails are readable by any signed-in user; every other
file (licence, citizenship ID, certificates) only by its owner and admins (403
otherwise, also for an unknown therapist id).

## Not covered here

Emails and notifications for the first approval and rejection are unchanged. A therapist
the admin has rejected keeps a valid token until it expires and can still read
`/auth/me` and the application routes, which is how the apps show them why.
