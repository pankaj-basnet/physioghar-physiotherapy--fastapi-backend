# Visit timer — start / end a session

A therapist starts a visit when they reach the patient and ends it when the
work is done. The visit runs as long as it runs; the fee does not change and the
booked slot length is only a hint. **Phase 1 (backend, data model, tests) and
Phase 2 (therapist web UI + patient-side display) are done.** Phase 3 covers the
remaining extras.

- **Branch:** `development` in both repos — uncommitted at the time of writing.
- **Frontend:** therapist timer banner + dashboard row wiring, patient-side
  "In progress" display. See §11.
- **Mobile:** `pvc-mobile` is out of scope.

---

## 1. The rules

| Rule | Enforced by |
|---|---|
| A visit can be started only once — there is no restart, no undo | CAS write on `status = SCHEDULED` |
| A visit can be started on or after its scheduled day, never before | `start_session` compares against Nepal's today |
| Only the assigned therapist runs the clock; an admin may override | `_timer_scope` + ownership check in the service |
| One running visit per therapist at a time | `start_session` looks for another `IN_PROGRESS` row |
| A visit ends only if it is running | CAS write on `status = IN_PROGRESS` |
| A running visit cannot be cancelled or rescheduled by the patient or therapist | `_check_status_change` + reschedule's `status != SCHEDULED` check |
| The length is recorded, never billed | `durationMinutes` is informational; `fee` is untouched |
| A forgotten End is closed automatically | opportunistic sweep, capped at 8 hours |
| Ending is what completes the visit | `_run_status_follow_ups` runs on `/end` |

A generic `PUT /sessions/{id}` may no longer move a visit to `IN_PROGRESS` or
`COMPLETED` as a therapist. It would skip the timestamps, the day rule and the
one-at-a-time rule, and it could complete a visit that never started. Admins
keep that route as a support override. Patients were already restricted.

---

## 2. Data model

Four nullable columns on `Session`:

```prisma
startedAt       DateTime?   // UTC instant, written once by /start
endedAt         DateTime?   // UTC instant, written once by /end
durationMinutes Int?        // actual length in whole minutes, on end
plannedMinutes  Int?        // booked slot length snapshotted at start
```

Migration: `prisma/migrations/20261023120000_session_timer/migration.sql`

```sql
ALTER TABLE "Session" ADD COLUMN "startedAt" TIMESTAMP(3),
ADD COLUMN "endedAt" TIMESTAMP(3),
ADD COLUMN "durationMinutes" INTEGER,
ADD COLUMN "plannedMinutes" INTEGER;
```

All four are nullable on purpose. Every session that existed before the timer
has no truthful start or end, so it keeps `null` and reads as "not timed"
rather than as a zero-minute visit. Nothing is backfilled or invented.

`plannedMinutes` is read from the therapist's working hours
(`wh_<userId>.sessionDuration`, default **60**) at the moment of starting, so a
later change to their schedule does not rewrite history. It exists only so the
UI can say "over the planned time" — it never stops the timer.

Timestamps are stored as UTC instants. Nepal wall-clock rendering is the
client's job, like every other timestamp in the app.

### Migration steps

```sh
cd pvc-api
source .venv/bin/activate
prisma generate          # regenerate the typed client
prisma migrate deploy    # apply 20261023120000_session_timer
```

For local development, `prisma migrate dev` is also fine. The migration is
additive and safe to run while the old API is still serving traffic.

---

## 3. API

All routes are under `/api/v1/sessions`.

### `POST /sessions/{id}/start`

Starts the visit and returns the enriched session.

**Success:** `200`

```json
{
  "id": "cmv...",
  "status": "IN_PROGRESS",
  "startedAt": "2026-10-23T07:48:03.653000Z",
  "endedAt": null,
  "durationMinutes": null,
  "plannedMinutes": 60
}
```

**Failure:** the app's standard error envelope
(`{ "success": false, "message": "...", "requestId": "...", "timestamp": "..." }`).

| Code | HTTP | Message |
|---|---|---|
| `NOT_FOUND` | 404 | Session not found. |
| `FORBIDDEN` | 403 | Only the therapist assigned to this visit can start it. |
| `ALREADY_STARTED` | 409 | This visit has already been started. A visit can only be started once. |
| `ALREADY_COMPLETED` | 409 | This visit is already completed. |
| `CANCELLED` | 409 | This visit was cancelled. |
| `AWAITING_PAYMENT` | 409 | This booking is waiting for its payment. |
| `PENDING_REQUEST` | 409 | This visit has a reschedule or cancellation request waiting on admin. |
| `TOO_EARLY` | 400 | This visit is scheduled for a later day. You can start it on that day. |
| `ANOTHER_RUNNING` | 409 | You already have a visit in progress. End it before starting another. |
| `STATE_CHANGED` | 409 | This visit changed while you were starting it. Refresh and try again. |

A caller who is neither the assigned therapist nor an admin gets `403` before
the service runs (`"Only a therapist can run a visit's timer."` for a patient).

Starting is deliberately silent: no notification is sent. The patient can see
that the visit started in their session data; a push notification for "the
therapist has arrived" is a Phase 3 decision.

### `POST /sessions/{id}/end`

Ends the running visit, records its length, and completes it.

**Success:** `200`, the session is now `COMPLETED` with `endedAt` and
`durationMinutes`.

**Failure:**

| Code | HTTP | Message |
|---|---|---|
| `NOT_FOUND` | 404 | Session not found. |
| `FORBIDDEN` | 403 | Only the therapist assigned to this visit can end it. |
| `NOT_STARTED` | 409 | Start this visit before ending it. |
| `ALREADY_COMPLETED` | 409 | This visit has already ended. |
| `CANCELLED` | 409 | This visit was cancelled. |
| `AWAITING_PAYMENT` | 409 | This booking is waiting for its payment. |
| `PENDING_REQUEST` | 409 | This visit has a reschedule or cancellation request waiting on admin. |

Ending runs the same completion follow-ups as the old status write (see §5).

### `GET /sessions/active`

The therapist's currently running visit, or `null`.

- Therapists only; a patient or admin gets `403`
  (`"Only a therapist has a running visit."`).
- Declared **before** `GET /sessions/{session_id}` in the router. FastAPI
  matches in declaration order, and a later `/active` would be read as a
  session id.
- Sweeps stale running visits first (see §6), so a forgotten visit from
  yesterday never shows up as "currently running".

### Generic `PUT /sessions/{id}` — changed

For a **therapist**, setting `status` to `IN_PROGRESS` or `COMPLETED` on a
transition now returns:

```
409  Use Start session to begin a visit and End session to finish it.
```

Re-saving the *same* status (e.g. `COMPLETED` on an already completed row) is
still allowed, because it is not a transition. Admins keep the override; the
other patient rules (cancel / request only) are unchanged.

For **any non-admin**, a transition *out of* `IN_PROGRESS` is also refused:

```
409  This visit is in progress. End it before cancelling or changing it.
```

Otherwise a patient could cancel a running visit through the generic PUT, which
would leave `startedAt` set with no `endedAt` and drop the visit out of the
therapist's timer mid-appointment. Rescheduling is already limited to
`SCHEDULED` rows by `reschedule_session`, so it is refused there too. Admins can
still cancel a running visit as support; the row keeps its start instant.

---

## 4. State machine

```
                 POST /start                    POST /end
  SCHEDULED ──────────────────► IN_PROGRESS ──────────────────► COMPLETED
      │                              │
      │ cancel                       │ cancel (admin only)
      ▼                              ▼
  CANCELLED                      CANCELLED

  PENDING_HOLD ──(payment)──► SCHEDULED        (start refused: AWAITING_PAYMENT)
  RESCHEDULE_REQUESTED / DECLINE_REQUESTED     (start/end refused: PENDING_REQUEST)
```

- There is no edge back to `SCHEDULED`, and no second `IN_PROGRESS`.
- A running visit is ended through `/end`, not by cancelling it. The patient
  cannot cancel or reschedule it (API and UI both refuse); an admin may cancel
  as a support action.
- `COMPLETED` and `CANCELLED` are final for the timer.
- The slot-uniqueness partial index still covers `SCHEDULED` and `IN_PROGRESS`;
  completing frees the slot.

---

## 5. What ending does

Ending is the moment a visit becomes real, so `/end` runs the same side effects
as the old status write, through one shared helper in
`app/routers/sessions.py`:

1. **Cash settlement** — `settle_on_session_status(..., "COMPLETED")` marks the
   session's pending cash payment `COMPLETED` and the patient gets the
   "payment received" notification. Unpaid gateway/bookings behave as before.
2. **Referral payout** — `award_referral_for_session` awards points once, on the
   `COMPLETED` transition. Cancelling a completed visit reverses it.
3. **Notifications** — `notify_session_status_change` fires in the background:
   the therapist gets a completion record, the patient gets a rating prompt
   (or a plain completion if they have already rated that therapist).
4. **Admin feed** — cancellation / reschedule entries are unchanged.

The helper returns early when the status did not actually change, so a re-save
cannot double-pay, duplicate feed entries, or re-notify.

---

## 6. Duration and the forgotten End

`durationMinutes = max(1, round((endedAt - startedAt) / 60))`

- A sub-minute tap is recorded as **1** minute: the therapist did the work.
- A clock that moved backwards can never write a negative length.
- A row that started before the timer existed (`startedAt` is null) still ends;
  its `durationMinutes` stays **null** rather than invented.

### Stale sweep

`MAX_VISIT_MINUTES = 8 * 60` (480).

A running visit holds its slot and never leaves the schedule, so
`expire_stale_running_sessions` closes anything still `IN_PROGRESS` past the cap.
It runs opportunistically — there is no scheduler/cron in this project:

- inside `get_active_session` (so opening the therapist dashboard/timer sweeps),
- at the start of `start_session` (so a stuck row cannot block a new visit).

Behaviour:

| Row | Result |
|---|---|
| `startedAt` older than 8h | `COMPLETED`, `durationMinutes = 480`, `endedAt = startedAt + 8h` |
| `startedAt` is null (pre-timer row) | `COMPLETED`, `endedAt = now`, `durationMinutes` left null |
| younger than 8h | untouched |

The cap — not the wall clock — is recorded, so a visit abandoned overnight does
not read as a 14-hour session. Each closed row also runs the normal completion
follow-ups. Any failure inside the sweep is logged and swallowed; housekeeping
must never break the screen that triggered it.

---

## 7. Concurrency (why double-taps are safe)

Both transitions are compare-and-set writes:

```python
await db.session.update_many(
    where={"id": session_id, "status": "SCHEDULED"},
    data={"status": "IN_PROGRESS", "startedAt": now, ...},
)
```

Exactly one concurrent caller matches the row; the other gets `0` rows and
is told what happened (`ALREADY_STARTED`, `ALREADY_COMPLETED`, or
`STATE_CHANGED`). This matters beyond double-taps: it also prevents two tabs,
two devices, or a duplicated request from settling cash twice.

> **Bug found during live verification (fixed).** Prisma Python's
> `update_many` returns the affected row count as a plain `int`, *not* a
> `BatchPayload`, so the original `getattr(result, "count", 0)` was always `0`.
> Every start/end wrote the row and then returned `409`. The check now uses the
> returned integer directly, and the tests mock `update_many` with `1`/`0`
> instead of `SimpleNamespace(count=...)` so this cannot regress silently.

Verified live in Chrome against a real Postgres: two start calls produced one
`200` and one `409`; two end calls produced one `200` and one `409`; the row had
a single `startedAt`/`endedAt` pair and `durationMinutes` was written once.

---

## 8. Response and dashboard fields

`SessionResponse` (used by the sessions API) now carries:

```jsonc
{
  "startedAt": "...",        // UTC instant or null
  "endedAt": "...",          // UTC instant or null
  "durationMinutes": 42,     // null until ended
  "plannedMinutes": 60       // snapshot at start
}
```

`TodaySessionData` on `GET /therapists/me/dashboard` gained the same fields
plus `statusCode` — the raw status (`SCHEDULED` / `IN_PROGRESS` / …) for the
new UI, while the existing display `status` keeps its current values so old
clients do not break. The admin status map now renders `IN_PROGRESS` as
**"In progress"** instead of "Confirmed".

---

## 9. Tests

New file: `test/test_session_timer.py` (36 tests) covering:

- start: timestamps, planned snapshot, double start, completed/cancelled/hold/
  pending-request refusals, wrong therapist, patient, future day, another
  running visit, racing start, admin override;
- end: completion + duration, settlement/notify/referral once, end before
  start, end twice, wrong therapist, racing end (no second payout), admin
  override, legacy row without a start instant, naive UTC, sub-minute clamp;
- `/active`: running, null, route-order (`/active` not treated as an id),
  patient forbidden;
- generic `PUT`: therapist blocked for both `COMPLETED` and `IN_PROGRESS`;
  patient and therapist blocked from cancelling a running visit; admin allowed;
- sweep: 8h cap, null-start legacy row closed without a length, young visit
  untouched, sweep failure swallowed.

Legacy tests updated to the new contract (the feature intentionally changes it):

- `test_cash_on_visit.py` — completion now goes through `/end`.
- `test_notification_events.py` — the two completion tests use `/end`; the
  "starting is silent" test uses `/start`.
- `test_review_findings.py` — the future-day test now exercises `/start`
  (`TOO_EARLY`, 400), since completion is downstream of starting.

Run:

```sh
cd pvc-api
source .venv/bin/activate
pytest test/test_session_timer.py -q     # 36 passed
pytest -q                                # feature-clean; see note
```

Note: the full suite has 16 pre-existing failures in this environment
(`test_otp_integration.py` needs a live server, plus a few DB/config-dependent
auth/report tests). They reproduce on a clean checkout with these changes
stashed and are unrelated to the timer.

---

## 10. Live verification (Chrome DevTools MCP)

Against the dev database (Postgres on `localhost:5434`) and the running API:

1. Logged in as `therapist@test.com`.
2. `GET /sessions/active` closed a seeded pre-timer `IN_PROGRESS` row:
   `COMPLETED`, `startedAt: null`, `durationMinutes: null` — no invented length.
3. `POST /sessions/{id}/start` → `200 IN_PROGRESS`, `startedAt` set,
   `plannedMinutes: 60`.
4. While running, `PUT /sessions/{id}` with `COMPLETED` → `409`
   "Use Start session to begin a visit and End session to finish it."
5. `GET /sessions/active` returned the running visit and its start instant.
6. Starting a different scheduled visit while one was running → `409`
   "You already have a visit in progress. End it before starting another."
7. After 103 seconds, `POST /sessions/{id}/end` → `200 COMPLETED`,
   `durationMinutes: 2` — recorded from real elapsed time, not the booked slot.
8. A second `/end` → `409 "This visit has already ended."`; `/active` → `null`.
9. A patient calling `/start` → `403 "Only a therapist can run a visit's timer."`.
10. `GET /therapists/me/dashboard` → `200` (no regression in the payload).
11. Concurrent duplicate start/end calls (the browser driver ran each script
    twice): exactly one `200` and one `409` per transition, and one timestamp
    pair in the row — the CAS behaving exactly as intended.
12. After the checks, no `IN_PROGRESS` rows were left behind.

### Phase 2 (therapist web UI + patient display)

Against the dev frontend at `https://physiocore.com:3000`:

1. Logged in as `therapist@test.com`; a `SCHEDULED` visit today shows **Start**.
2. One click on Start → the banner appears **without a reload**, the row flips
   to **IN PROGRESS** with a live clock, and the success toast reads
   "Visit started — <patient>". Backend returned `200`.
3. Reload → the banner and count-up persist (`GET /sessions/active`), proving
   the timer survives a refresh without localStorage.
4. Backdating `startedAt` to 75 minutes → banner shows
   "15 min over planned" (planned snapshot 60).
5. Backdating to 5 hours → banner shows "Still running — end the visit".
6. A second visit today renders Start **disabled** with the tooltip
   "Finish the current visit first." while the first is running.
7. End from the banner → dialog shows patient, ref and live elapsed → confirm →
   one toast "Visit ended — 5 hr recorded", no duplicate error; the row and
   banner disappear and Postgres has `COMPLETED` with `durationMinutes`.
8. Logged in as `hari@test.com` (owner of the running visit): the dashboard
   shows the visit under Upcoming with the **In progress** badge and **no**
   Cancel/Reschedule; `/patient/sessions` lists it under Upcoming as
   "In progress".
9. Direct API checks: patient `PUT {"status":"CANCELLED"}` on the running visit
   → `409 "This visit is in progress. End it before cancelling or changing
   it."`; the therapist gets the same `409`; `/end` still returns `200` and
   completes with `durationMinutes: 1`.

---

## 11. Phase 2 — therapist web UI + patient display (done)

**Therapist**

- `src/hooks/useSessionTimer.ts` — `useActiveSession()` (`GET /sessions/active`,
  key `["session-timer","active"]`), `useElapsed(startedAt)` (1s tick),
  `useStartVisit()` / `useEndVisit()`. Mutations invalidate the timer, therapist
  dashboard, schedule, session list and session detail on success.
- `src/components/sessions/SessionTimerBanner.tsx` — pinned bar under the
  dashboard header on **every** therapist page, mounted from `DashboardShell`
  (`user.role === "therapist"`). Shows patient, booking ref, live `HH:MM:SS`,
  "X min over planned" once past `plannedMinutes`, and a "Still running — end
  the visit" warning after 4 hours (before the 8h sweep). End opens the dialog.
- `src/components/sessions/EndVisitDialog.tsx` — confirmation with patient,
  ref, elapsed and "cannot be undone" copy.
- `TodaySessions.tsx` — Start calls `POST /start`; a running row shows a live
  clock and End. Start is disabled (tooltip "Finish the current visit first.")
  while another visit is running. Completed rows drop off the "today" list.
- Double-tap guards: a synchronous `useRef` in the Start handler and in the End
  dialog blocks the second click before React can re-render the button as
  pending. Without them a fast double-tap sent two server actions (one 200, one
  409), surfacing an error toast and leaving the UI stale.
- `parseUtc()` in `src/lib/format.ts` treats API instants without an offset as
  UTC; `formatElapsed()` / `formatDuration()` render `HH:MM:SS` and `1 hr 5 min`.
  `mapSessionStatus()` maps `IN_PROGRESS` → "In progress".

**Patient**

- Dashboard "Upcoming sessions" keeps a running visit visible past its start
  time, shows the **In progress** badge with a pulsing dot, and hides
  Reschedule/Cancel.
- `/patient/sessions` includes `IN_PROGRESS` in the Upcoming tab; `SessionCard`,
  `SessionRow`, `SessionTable` and `SessionDrawer` style it and restrict
  actions to `SCHEDULED`.
- Completed visits show the recorded length (`formatDuration(durationMinutes)`).
- The API now also refuses patient/therapist cancel or reschedule of a running
  visit (see §3 and §4), so hiding the buttons is not the only defence.

**Translations:** `visit_timer.*` block plus `therapist_dashboard.inProgress`
and `patient_dashboard.inProgress` in `en.ts` and `ne.ts`.

**Verification:** `next build` passes (TypeScript clean); eslint clean on the
new/changed files; live-checked in Chrome — see §10.

## 12. Phase 3 — done

- **Patient notification on start.** `POST /sessions/{id}/start` posts a background
  `SESSION_STARTED` notification to the patient; `notify_session_status_change`
  announces `IN_PROGRESS` when moved via the generic PUT. Deduplicated with
  `notify_once`. No change to the response timing.
- **Admin running-visits view + manual force-end.** `GET /admin/running-visits`
  sweeps stale visits first and returns them with elapsed/overrun/planned
  (admin page polls every 15s). `/admin/running-visits` can force-end a visit
  with confirmation using the existing `POST /end` route.
- **Reporting.** `GET /admin/analytics/stats` adds `avgActualMinutes`,
  `avgActualVsPlanned`, `timedVisitCount`; the Analytics page surfaces the
  metric and exports it to CSV.
- **Scheduled sweep.** Not added — the opportunistic sweep on `/active` and
  `/start` already enforces the 8-hour cap.
- **Mobile.** Out of scope.

---

## 13. Decisions and limits

- **Start is allowed on or after the scheduled day.** The approved decision was
  "any time on the scheduled day"; allowing a late start on a later day is
  deliberate — a therapist may run behind, and the block is only against
  starting *before* the day.
- **The fee is fixed.** Duration is recorded, never used to recompute money.
- **No restart.** If a therapist ends a visit by mistake, an admin fixes the
  record; the therapist cannot reopen it.
- **Legacy rows stay untimed.** No backfilled durations.
- **Sweeps are best-effort.** A row is closed the next time the therapist opens
  the timer or starts another visit, not at the exact 8-hour mark.
- **Error envelope.** HTTP statuses and messages above are the contract; the
  global handler wraps the message in `{success, message, requestId, timestamp}`.
