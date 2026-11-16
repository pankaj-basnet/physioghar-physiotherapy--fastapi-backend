# Patient confirmation of a completed visit (SCRUM-130)

A therapist ends a visit and the session becomes `COMPLETED`. The patient then
gets one tap to say it really happened (or that it did not), and the therapist's
payout depends on the answer. No OTP: one tap, two taps at most.

Code: `app/services/session_completion.py` (rules), the routes in
`app/routers/sessions.py` and `app/routers/admin.py`, the earnings rule in
`app/services/earnings_balance.py`.

## Data

Two nullable columns on `Session` (migration
`20261117090000_session_completion_confirmation`, no backfill):

| Column | Meaning |
|---|---|
| `patientConfirmedAt` | The patient tapped "Yes, it happened", or an admin confirmed for them. Null = not confirmed. |
| `completionDisputedAt` | The patient reported a problem. Null = no dispute. |

A request never clears either, so a dispute an admin later overrides stays on
the record. Resetting a completed visit (`POST /admin/sessions/{id}/reset`)
clears both: the reopened visit did not count.

## Fields on every session payload

`SessionResponse` (patient, therapist and admin lists and detail, the timer
routes, `/payments/process`), the admin booking list (`AdminBookingData`) and the
therapist's today list all carry:

| Field | Type | Meaning |
|---|---|---|
| `patientConfirmedAt` | ISO datetime or `null` | When it was confirmed (UTC, no offset, like `endedAt`). |
| `completionDisputed` | bool | A dispute was filed (stays true after an admin confirms). |
| `awaitingConfirmation` | bool | `status == COMPLETED` and not confirmed and not disputed. The "Did your visit happen?" card keys on this. |

Rows from before the columns existed read as `null` / `false` / (`true` when
completed). Cash visits carry the same fields; confirming one is tracking only.

## Endpoints (all under `/api/v1`)

| Endpoint | Who | Success | Refusals |
|---|---|---|---|
| `POST /sessions/{id}/confirm-completion` | The patient who booked the visit (also for a family member or care recipient they booked it for) | `200` the session (`SessionResponse`). Idempotent: a second call keeps the first time and answers `200`. | `403` "Only the patient can confirm a visit." (therapist/admin); `404` "Session not found." (missing or someone else's); `409` "Only a completed visit can be confirmed."; `409` "A problem was already reported for this visit." (open dispute, not confirmed) |
| `POST /sessions/{id}/dispute-completion` body `{"description": str \| null}` (max 500, optional, body optional) | Same | `200` `{"session": SessionResponse, "complaintId": str \| null}`. Repeating it keeps the first time and returns the same complaint id; nothing new is filed. | `403` "Only the patient can report a problem with a visit."; `404`; `409` "Only a completed visit can be confirmed."; `409` "This visit was already confirmed."; `422` description over 500 |
| `PUT /admin/bookings/{id}/completion` body `{"confirmed": bool}` | Admin | `200` the session (`SessionResponse`). `true` sets `patientConfirmedAt` if empty and leaves the dispute as history; `false` changes nothing (the dispute stands; a confirmation is never undone). | `403` non-admin; `404` "Booking not found."; `400` "Only a completed visit can be confirmed."; `422` no `confirmed` |

Errors are `{"detail": "<message>"}` (the production wrapper flattens it to
`{"success": false, "message": ...}`).

The confirm write is a compare-and-set (`status = COMPLETED`, both columns
null), so two taps cannot both count as the first and a dispute filed between
the read and the write wins.

### What a dispute files

One complaint through the existing complaints service: `type` `patient` (the
complainant's role, as the web form sends it), `complainantId` the patient,
`againstId` the therapist's **user** id, `category` `Session not completed`,
`priority` `Normal`, `bookingId` the session id, `description` the patient's
note or "The patient reported that this visit did not happen as recorded.". An
admin notification (category `complaint`) is written too. A repeat dispute finds
the complaint by `(complainantId, bookingId, category)` instead of filing
another. If the complaint cannot be filed, the dispute is still recorded and
`complaintId` is `null`; asking again files it.

## Earnings

`earnings_balance.py` is the single place (payouts and the therapist dashboard
both call `compute_earnings`). An earned session is **released** when
`patientConfirmedAt` is set, or when the hold has elapsed and it is not
disputed. A disputed session nobody confirmed is never released. A session with
neither column set (completed before this shipped) behaves as before. Details
and the invariants are in [earnings_payouts.md](earnings_payouts.md).
`EarnedSession.released_at` carries the moment the money became available (the
confirmation when it came first, else the end of the hold; `None` for a
standing dispute).

## Notifications

See [notification_types.md](notification_types.md):

* `SESSION_CONFIRM_REQUEST` to the patient when the visit completes.
* `SESSION_CONFIRMED` to the therapist on the patient's first confirmation (not
  on an admin's).
* `SESSION_COMPLETE_REMINDER` to the therapist for a visit still `SCHEDULED` 30
  minutes after its start, or `IN_PROGRESS` for over 4 hours, from the in-process
  reminder scheduler, once per session.
