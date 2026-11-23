# Notification types

The contract between the API's per-user notification feed and the clients that
render it. The client switches on `type`, so **the set of keys is an API
surface**: adding one is additive, renaming or removing one breaks every
installed app.

Source of truth: `NotificationType` and `RefType` in
`app/services/notification_events.py`. The title and body of each notification
come from admin-editable templates (defaults in
`app/services/notification_templates.py`, see
[push_notifications.md](push_notifications.md#templates)); the examples in the
tables below show the default English copy. This document and that enum must not
drift; a test in `test/test_notification_events.py` asserts every producer uses
a registered key.

## Shape

`GET /api/v1/notifications` returns rows of:

| Field | Meaning |
|---|---|
| `id` | Row id, used by `POST /notifications/{id}/read`. |
| `type` | Machine key from the table below. **Treat an unknown key as a generic entry — never crash, never hide it.** |
| `title` | One line, already in the recipient's language (English until an admin adds `ne` copy). Safe to render verbatim. |
| `body` | One or two sentences. Names the person, the money and the time. |
| `readAt` | `null` until read. A timestamp, not a flag, so *when* stays recoverable. |
| `refType` | What `refId` names. Empty when the event points nowhere. |
| `refId` | The id of that thing, for deep-linking. |
| `createdAt` | When the event happened. |

Rows are ordered newest first. `unread` on the list response is the count of
rows with `readAt == null` for that user.

## Rules a client can rely on

1. **One recipient per row.** A notification belongs to exactly one user. A
   shared event (a cancellation) is written as two rows with different copy.
2. **`type` is stable and uppercase snake case.** It always equals the enum
   member name.
3. **`refType` values are a closed set** (below), but a client that does not
   handle one must fall through gracefully rather than navigate somewhere that
   does not exist.
4. **Copy is written to be shown as-is.** Do not re-derive text from `type`. The wording is template-driven and admins can change it at any time, so never parse `title` or `body`.
5. **Duplicates are prevented server-side** for decisions (see *Idempotency*),
   but a client should still key its list on `id`.

## `refType` values

| `refType` | `refId` is | Suggested destination |
|---|---|---|
| `SESSION` | `Session.id` | The bookings/sessions screen (detail if there is one). |
| `PAYMENT` | `Payment.id` | Payment history. |
| `REFUND` | `Refund.id` | Refund/case detail; payment history is an acceptable fallback. |
| `REPORT` | `Report.id` | The patient's reports screen. |
| `THERAPIST` | `Therapist.id` | The therapist's own application/profile screen. |
| `RATE_CHANGE` | `RateChangeRequest.id` | The therapist's rate settings. |
| `LEAVE` | `ScheduleBlockRequest.id` | The therapist's availability/leave screen. |
| `REFERRAL` | See per-type notes | Refer & earn screen. |
| `POINTS` | *(none — `refId` is null)* | Rewards/points screen. |
| `PAYOUT` | `PayoutRequest.id` | The therapist's payout detail (`GET /therapist/payouts/{id}`). |
| `PACKAGE` | `PackagePurchase.id` | The patient's package (`GET /packages/me/purchases/{id}`); My Packages on the clients. |

## The registry

`Category` decides the push channel (`BOOKINGS` -> `bookings`, and so on) and
is the unit a user will later switch push on or off. It lives in
`CATEGORY_BY_TYPE` next to the enum, and a test fails if a type has none. See
[push_notifications.md](push_notifications.md).

### Bookings

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `SESSION_BOOKED` | `BOOKINGS` | **Patient** | `POST /sessions` or `POST /payments/process` creates a session. | `SESSION` / session id |
| `SESSION_NEW_BOOKING` | `BOOKINGS` | **Therapist** | Same event, the other side of it. | `SESSION` / session id |
| `SESSION_RESCHEDULED` | `BOOKINGS` | **Both** (separate rows, different copy) | `PATCH /sessions/{id}/reschedule` — the patient moved the slot. | `SESSION` / session id |
| `SESSION_RESCHEDULE_REQUESTED` | `BOOKINGS` | **The party who did not ask** | `PUT /sessions/{id}` sets status `RESCHEDULE_REQUESTED`. | `SESSION` / session id |
| `SESSION_RESCHEDULE_APPROVED` | `BOOKINGS` | **Both** (separate rows, different copy) | `POST /admin/sessions/{id}/resolve-request` approves a reschedule; the visit is moved to the new slot. | `SESSION` / session id |
| `SESSION_RESCHEDULE_DECLINED` | `BOOKINGS` | **Both** (separate rows, different copy) | `POST /admin/sessions/{id}/resolve-request` declines a reschedule; the visit keeps its time (the therapist's copy carries the admin's optional note). | `SESSION` / session id |
| `SESSION_DECLINE_REQUESTED` | `BOOKINGS` | **Therapist only** | `PUT /sessions/{id}` sets status `DECLINE_REQUESTED`. | `SESSION` / session id |
| `SESSION_DECLINE_APPROVED` | `BOOKINGS` | **Both** (separate rows, different copy) | `POST /admin/sessions/{id}/resolve-request` approves a decline; the visit is cancelled. | `SESSION` / session id |
| `SESSION_DECLINE_DECLINED` | `BOOKINGS` | **Therapist only** | `POST /admin/sessions/{id}/resolve-request` declines a decline request; the visit continues (carries the admin's optional note). | `SESSION` / session id |
| `SESSION_CANCELLED` | `BOOKINGS` | **Both** (separate rows, different copy) | A session's status moves to `CANCELLED`; the copy says who cancelled. | `SESSION` / session id |
| `SESSION_STARTED` | `BOOKINGS` | **Patient** | `POST /sessions/{id}/start` or an admin moving a visit to `IN_PROGRESS` via `PUT`. | `SESSION` / session id |
| `SESSION_COMPLETED` | `BOOKINGS` | **Therapist always; patient only when they cannot rate** | A session's status moves to `COMPLETED` (`POST /sessions/{id}/end`, or an admin through `PUT /sessions/{id}`). | `SESSION` / session id |
| `SESSION_RATE_REQUEST` | `BOOKINGS` | **Patient** | Same event, when that session can be rated: it has no review and its rating window (14 days from the visit's end) is open. Tapping it opens the rating screen for the session. | `SESSION` / session id |
| `SESSION_CONFIRM_REQUEST` | `BOOKINGS` | **Patient** | Same event, always (also for cash visits and for a visit that can no longer be rated): "Did your visit with {therapist} happen? Tap to confirm." Written after the completion/rating row so it sits on top of the feed. Tapping it opens the patient's past bookings, where the visit carries `awaitingConfirmation: true`. Once per session. | `SESSION` / session id |
| `SESSION_CONFIRMED` | `BOOKINGS` | **Therapist** | `POST /sessions/{id}/confirm-completion`, the first time only (a repeat tap and an admin's `PUT /admin/bookings/{id}/completion` write nothing): "{patient} confirmed your visit. Your payment is released." | `SESSION` / session id |
| `PACKAGE_EXPIRED` | `BOOKINGS` | **Patient** | A paid therapy package passes its `expiresAt` (purchase + the package's `validityMonths`). Raised by the expiry pass on the scheduler tick, or lazily on `GET /packages/me/purchases`. Unused sessions are forfeited without a refund; visits booked from the expiry day on are cancelled and each gets its own `SESSION_CANCELLED`. | `PACKAGE` / purchase id |

Notes:

* `SESSION_CONFIRM_REQUEST` and `SESSION_CONFIRMED` are the two ends of the
  patient's completion check (SCRUM-130): the patient is asked, and their
  answer releases the therapist's earnings early. A patient who reports a
  problem instead (`POST /sessions/{id}/dispute-completion`) writes no
  notification; the report becomes a complaint for admin. An admin resetting a
  completed visit (`POST /admin/sessions/{id}/reset`) deletes both rows, with
  the completion and rating ones.
* `SESSION_DECLINE_REQUESTED` is an acknowledgement to the therapist, not a
  warning to the patient. The patient hears nothing until the decision lands as
  a `SESSION_CANCELLED`.
* `SCHEDULED` is deliberately silent (the booking is already announced). `IN_PROGRESS` is
  now announced to the patient when the therapist starts the visit. `COMPLETED`
  and cancellations still follow the rules below.

### Money

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `PAYMENT_RECEIVED` | `PAYMENTS` | **Payer** | A payment reaches status `COMPLETED`: `POST /payments/process` (which always settles), or an admin settling one with `PUT /payments/{id}/status`. `POST /payments` is also wired but records payments as `PENDING` today, so it does not fire. | `PAYMENT` / payment id |
| `REFUND_REQUESTED` | `PAYMENTS` | **Patient** | `POST /admin/refunds` opens a case on their booking. | `REFUND` / refund id |
| `REFUND_APPROVED` | `PAYMENTS` | **Patient** | `PUT /admin/refunds/{id}` sets status `Approved` on a case that has payout details. | `REFUND` / refund id |
| `REFUND_DETAILS_NEEDED` | `PAYMENTS` | **Patient** | A refund is approved with no wallet on file, or an admin found the wallet details wrong. | `REFUND` / refund id |
| `REFUND_COMPLETED` | `PAYMENTS` | **Patient** | `POST /admin/refunds/{id}/mark-completed`. Carries the payment reference. | `REFUND` / refund id |
| `REFUND_DELAYED` | `PAYMENTS` | **Patient** | `POST /admin/refunds/{id}/mark-failed` for any reason other than wrong details. | `REFUND` / refund id |
| `REFUND_DENIED` | `PAYMENTS` | **Patient** | `PUT /admin/refunds/{id}` sets status `Denied`. Carries the admin's reason when one was recorded. | `REFUND` / refund id |
| `PAYOUT_APPROVED` | `PAYMENTS` | **Therapist** | `POST /admin/payout-requests/{id}/approve`. Names the reference, the amount and the account (label and masked number). | `PAYOUT` / payout request id |
| `PAYOUT_PAID` | `PAYMENTS` | **Therapist** | `POST /admin/payout-requests/{id}/mark-paid`. | `PAYOUT` / payout request id |
| `PAYOUT_REJECTED` | `PAYMENTS` | **Therapist** | `POST /admin/payout-requests/{id}/reject`. Carries the payout team's reason; the money is back in the balance. | `PAYOUT` / payout request id |

The three payout notices are **feed-only by default**: their template has
`push_default=False`, so no push is sent until an admin switches push on for
them in the template editor. Every other type pushes by default.

### Therapist lifecycle

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `APPLICATION_APPROVED` | `ACCOUNT` | **Therapist** | `PUT /admin/therapists/{id}/approve`, or `PUT /admin/verifications/{id}` with status `Verified`. | `THERAPIST` / therapist id |
| `APPLICATION_REJECTED` | `ACCOUNT` | **Therapist** | The rejection equivalents of the above. Carries the admin's note. | `THERAPIST` / therapist id |
| `RATE_CHANGE_APPROVED` | `ACCOUNT` | **Therapist** | `PUT /rate-change/{id}/approve`. Names the new rate. | `RATE_CHANGE` / request id |
| `RATE_CHANGE_REJECTED` | `ACCOUNT` | **Therapist** | `PUT /rate-change/{id}/reject`. Carries admin notes. | `RATE_CHANGE` / request id |
| `DOCUMENT_VERIFIED` | `ACCOUNT` | **Therapist** | `PUT /admin/verifications/{id}` with status `Verified` on a document of a therapist who is already `APPROVED` (a replacement). Names the document. | `THERAPIST` / therapist id |
| `DOCUMENT_REJECTED` | `ACCOUNT` | **Therapist** | The same with status `Rejected`. Carries the admin's note; the account stays approved. | `THERAPIST` / therapist id |
| `LEAVE_APPROVED` | `ACCOUNT` | **Therapist** | `PUT /availability/block-requests/{id}/approve`. Names the date span. | `LEAVE` / request id |
| `LEAVE_REJECTED` | `ACCOUNT` | **Therapist** | `PUT /availability/block-requests/{id}/reject`. | `LEAVE` / request id |

> **Visibility.** A therapist whose account is not `APPROVED` can sign in
> (SCRUM-136) and the notification routes are open to them
> (`GET /notifications`, read, read-all, devices, preferences), so they can read
> `APPLICATION_REJECTED` and `APPLICATION_APPROVED` in the feed. A `REJECTED`
> therapist cannot log in again, only a token issued before the rejection still
> reads it; the rejection email is what reliably reaches them. See
> `docs/therapist_verification_access.md`.

### Care record

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `REPORT_UPLOADED` | `ACCOUNT` | **Patient** | `POST /reports` (multipart) files a report or exercise plan for them. Names the therapist and the report title. | `REPORT` / report id |

### Rewards

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `REFERRAL_JOINED` | `REWARDS` | **Referrer** | `POST /auth/signup` or `POST /auth/google` with a valid referral code attributes a new user to them. Both say what earns points (a first booking; for a therapist also a referred physiotherapist's verification). | `REFERRAL` / the **new user's** id |
| `REFERRAL_REWARDED` | `REWARDS` | **Referrer** (patient or therapist) | Referral points were credited: a referred patient's held booking points became usable when a visit completed, or a referred physiotherapist was verified (points held for `holdDays`). | `REFERRAL` / the **PointTransaction** id |
| `POINTS_MATURED` | `REWARDS` | **Owner of the points** | Held points clear their hold and become spendable. Maturation happens lazily on a balance read. | `POINTS` / *none* |

### Reminders

| `type` | Category | Recipient | Raised when | `refType` / `refId` |
|---|---|---|---|---|
| `SESSION_REMINDER_24H` | `REMINDERS` | **Both** (separate rows, different copy) | The reminder pass finds a `SCHEDULED` session starting in the next 23 to 24 hours. Once per slot. | `SESSION` / session id |
| `SESSION_REMINDER_1H` | `REMINDERS` | **Both** (separate rows, different copy) | The same pass, for a session starting in the next 30 to 60 minutes. Once per slot. | `SESSION` / session id |
| `SESSION_COMPLETE_REMINDER` | `REMINDERS` | **Therapist only** | The completion pass finds a visit still `SCHEDULED` at least 30 minutes after its start (and less than 24 hours after it), or `IN_PROGRESS` for more than 4 hours: "Did your visit with {patient} happen? Start it or mark it completed, otherwise the patient sees it as no response." Once per session, ever. | `SESSION` / session id |

Written by the scheduler in `app/services/reminders.py`, not by a request, and
deduplicated by the `SessionReminder` claim table rather than `notify_once`: a
rescheduled session is a new slot and is reminded again. The exception is
`SESSION_COMPLETE_REMINDER`, whose claim uses the fixed slot key `COMPLETE`
(kind `COMPLETE`), so a session is nudged at most once however it is moved.
`REMINDERS` is a category users can switch off; see
[push_notifications.md](push_notifications.md).

## Idempotency

Two mechanisms, both server-side:

1. **`notify_once`** refuses to write a second row with the same
   `(userId, type, refId)`. Every decision-shaped event uses it, because the
   endpoints behind them are re-callable: `PUT /admin/therapists/{id}/approve`
   happily re-approves an approved therapist, and
   `PUT /availability/block-requests/{id}/approve` does not check the current
   status at all.
2. **Transition guards** in the routers. `PUT /sessions/{id}` also edits notes
   and times, so notifications only fire when `status` actually changed;
   `PUT /admin/refunds/{id}` only announces a decision when the refund was not
   already decided; `PUT /payments/{id}/status` only receipts a payment that
   was not already `COMPLETED`.

Events that can legitimately recur for the same subject —
`SESSION_RESCHEDULED`, `SESSION_RESCHEDULE_REQUESTED`, `POINTS_MATURED` — do
**not** dedupe on `refId`, since a second occurrence is genuinely new. For
`POINTS_MATURED` no guard is needed: `PENDING` becomes `AVAILABLE` exactly
once, so the same points cannot be announced twice.

## Failure behaviour

A notification never fails the request that caused it. Writes go through
`safe_notify`, which swallows and logs, and callers schedule them through
FastAPI `BackgroundTasks`. The one exception is `DELETE /sessions/{id}`, where
the producer runs inline *before* the row is deleted — a background task would
find nothing left to describe. It is still swallowed, so the delete cannot
fail because of it.

A push is sent after the feed row is written, off the response path, and its
failure never reaches the caller either. See
[push_notifications.md](push_notifications.md).

## Not produced (and why)

These appear in the mobile designs or in the client's icon switch but have no
trigger point in the API today. Nothing fabricates them.

| Design item / key | Why not | What it would take |
|---|---|---|
| **New message** ("Anisha shared post-session exercises") | There is no messaging feature: no model, no endpoints, nothing that sends a message between a patient and a therapist. | A `Message` model and endpoints. The closest thing that exists is `REPORT_UPLOADED`, which is what a therapist sharing exercises actually produces today. |
| `POINTS_EXPIRING` | Also time-triggered, and expiry is switched off at launch (`expiryDays: None` in the points config). | A time-triggered pass like the reminder scheduler, plus expiry being turned on. |
| Sessions cancelled by an approved leave request | `block_range` **counts** booked slots it collides with (`cancelledCount`, `affectedPatients`) but does not change any session's status. No cancellation actually happens, so there is nothing truthful to announce to those patients. | Make leave approval genuinely cancel the colliding sessions; the existing `SESSION_CANCELLED` producer then covers it with no new key. |
