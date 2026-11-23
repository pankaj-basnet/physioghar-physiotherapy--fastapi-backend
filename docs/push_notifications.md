# Push notifications (API side)

Patients and therapists get a push on their phone for every in-app
notification. Admins never do. The shared contract (endpoints, payload,
categories) is the source of truth; this page covers how the API implements it.

## Flow

1. The app obtains an FCM registration token and calls
   `POST /api/v1/notifications/devices`. The row is stored in `DeviceToken`,
   upserted by token (a token seen under another account is re-assigned to the
   caller).
2. Something happens in the product (a booking, a refund decision, ...). The
   producer in `app/services/notification_events.py` renders the copy from its
   template (see *Templates*) and calls `safe_notify` or `notify_once`, which
   writes the `Notification` feed row.
3. Once the row exists, `safe_notify` calls `schedule_push`
   (`app/services/push/dispatch.py`). That starts `push_notification` as a
   background task and returns at once, so the request is not slowed down. The
   admin `POST /notifications` route schedules a push the same way.
4. `push_notification` loads the recipient. Anyone who is not a `PATIENT` or
   `THERAPIST` is skipped, and so is a user who has switched off the
   notification's category (see *Preferences*). It builds the payload from the
   feed row and sends it to each of the user's tokens through the configured
   provider, at most 10 sends at a time, each with a 10 second timeout.
5. A token the provider reports as dead is deleted. Any other failure is logged
   and ignored.

The `notify_once` dedupe happens before step 2, so a repeated event is neither
written to the feed nor pushed twice.

## Endpoints

All need a Bearer token. `ADMIN` gets `403`.

| Endpoint | Body | Response |
|---|---|---|
| `POST /notifications/devices` | `token` (20..4096 chars), `platform` (`android`/`ios`), `locale` (`en`/`ne`, default `en`, unknown stored as `en`), `appVersion` | `200` `{id, platform, locale, createdAt}` |
| `POST /notifications/devices/unregister` | `token` | `204`, also for an unknown token. Deletes only the caller's own token. |

| `GET /notifications/preferences` | | `200` `{preferences: [{category, push, locked}]}`, one entry per category |
| `PUT /notifications/preferences` | `preferences: [{category, push}]` | `200` the same shape as the `GET`; `422` for an unknown category or `push: false` on a locked one |

A user keeps at most 10 devices: registering another deletes the one with the
oldest `lastSeenAt`.

A user's tokens are all deleted on `POST /auth/logout-all` and on a password
reset (`/auth/reset-password`). `POST /auth/logout` leaves them alone: the app
unregisters its own token first. `/auth/change-password` leaves them alone too:
it keeps every session alive, so purging would silently stop push on the phone
in use.

## Preferences

A user can switch push off per category. `BOOKINGS`, `PAYMENTS` and `ACCOUNT` are
**locked**: they always read `push: true, locked: true`, a `PUT` that turns one
off is refused with `422`, and the dispatcher never looks them up. `REWARDS` and
`REMINDERS` can be switched. The OS-level notification permission still applies
on top.

Preferences are stored in `NotificationPreference(userId, category, push)`. A
user without a row has the category on, so nothing is written until someone
turns one off. `PUT` checks the whole request before writing anything, so one
bad entry leaves the stored values as they were.

`push_notification` makes one extra query (the user's row for the
notification's category) for switchable categories, after the recipient and
devices checks. A switched-off category skips the push only; the feed row is
already written. Logic: `app/services/notification_preferences.py`.

## Payload

Built in `build_message` and mapped to FCM HTTP v1 in `push/fcm.py`.

- `notification`: `title`, `body` (the feed row's text).
- `data` (all strings): `notificationId`, `type`, `refType`, `refId` (empty
  string when absent), `category`.
- `android`: `priority: high`, `notification.channel_id` = the category in
  lower case (`bookings`, `payments`, `account`, `rewards`, `reminders`).
- `apns`: `aps.sound: default`.

The category comes from `CATEGORY_BY_TYPE` in `notification_events.py`; a test
fails if a `NotificationType` has no entry. A `type` that is not in the
registry (possible only through the admin `POST /notifications` route) is sent
as `ACCOUNT`.

## Templates

The words of every notification are data, not code. Each `(type, audience)` has
a default title and body in `app/services/notification_templates.py`
(`DEFAULT_TEMPLATES`, English); admins can override them per locale. The audience
is the recipient's role (`PATIENT` or `THERAPIST`), so the two sides of a shared
event, such as a cancellation, have separate templates.

**Model.** `NotificationTemplate(type, audience, locale)` holds one override;
`NotificationTypeSetting(type, audience)` holds the push switch. Defaults need no
database row: with none, push follows the template's `push_default` (on, except
the payout notices, which are feed-only until an admin switches them on).

**Rendering.** A producer in `notification_events.py` works out the facts (who,
when, how much) and any wording that depends on a branch (home visit or clinic,
who cancelled, whether a reason was given) and passes them as placeholder
values. `render_notification` (`notification_template_store.py`) then picks the
text for the recipient and substitutes the values:

1. the override for `(type, audience, locale)`,
2. the override for `(type, audience, "en")`,
3. the default in code.

The locale is that of the recipient's most recently seen device token, else
`en`. The `Notification` feed row stores the same rendered text that is pushed.
Overrides and switches are cached in the process for 60 seconds; a write clears
the cache of the process that handled it, so another API process can show the
old copy for up to a minute. If a saved title or body renders empty (for
example `{reason_note}` alone when no reason was given), the code default for
that field is used instead.

**Placeholders.** Single braces: `{therapist_name}`. A value that is missing
renders as an empty string and the gap around it closes to one space. Spaces
inside a value are never changed.
Substitution is a plain whole-token replace, never `str.format`. Only the names
listed for the type are allowed; saving anything else is a `422`
`{"detail": {"message": "...", "unknownPlaceholders": ["x"]}}` (the API's usual
error envelope `success`, `message`, `requestId`, `timestamp` is sent alongside,
with `message` repeated at the top level). A `{` or `}`
that is not part of a plain `{name}` token (`{ when }`, `{when`, a stray `}`) is
also a `422`: the offending fragment is in `message` and `unknownPlaceholders`
is empty. Some values are
whole fragments chosen by the producer (`{cancellation}`, `{reason_note}`,
`{visit_details}`) so the sentence around them stays editable.
`{booking_suffix}` in `REFUND_REQUESTED` is empty or starts with a space.

<!-- placeholders:start -->
| Type | Audience | Placeholders |
|---|---|---|
| `SESSION_BOOKED` | PATIENT | `{therapist_name}`, `{verb}`, `{when}` |
| `SESSION_NEW_BOOKING` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_RESCHEDULED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_RESCHEDULED` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_RESCHEDULE_REQUESTED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_RESCHEDULE_REQUESTED` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_RESCHEDULE_APPROVED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_RESCHEDULE_APPROVED` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_RESCHEDULE_DECLINED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_RESCHEDULE_DECLINED` | THERAPIST | `{when}`, `{reason_note}` |
| `SESSION_DECLINE_REQUESTED` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_DECLINE_APPROVED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_DECLINE_APPROVED` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_DECLINE_DECLINED` | THERAPIST | `{patient_name}`, `{when}`, `{reason_note}` |
| `SESSION_CANCELLED` | PATIENT | `{cancellation}`, `{rebook_hint}` |
| `SESSION_CANCELLED` | THERAPIST | `{cancellation}` |
| `SESSION_STARTED` | PATIENT | `{therapist_name}` |
| `SESSION_COMPLETED` | PATIENT | `{therapist_name}`, `{when}` |
| `SESSION_COMPLETED` | THERAPIST | `{patient_name}`, `{when}`, `{fee}` |
| `SESSION_RATE_REQUEST` | PATIENT | `{therapist_name}` |
| `SESSION_CONFIRM_REQUEST` | PATIENT | `{therapist_name}` |
| `SESSION_CONFIRMED` | THERAPIST | `{patient_name}` |
| `PACKAGE_EXPIRED` | PATIENT | `{package_name}`, `{date}`, `{unused_note}` |
| `PAYMENT_RECEIVED` | PATIENT | `{method}`, `{amount}`, `{visit_details}` |
| `REFUND_REQUESTED` | PATIENT | `{amount}`, `{booking_suffix}` |
| `REFUND_APPROVED` | PATIENT | `{amount}` |
| `REFUND_DETAILS_NEEDED` | PATIENT | `{amount}` |
| `REFUND_COMPLETED` | PATIENT | `{amount}`, `{method}`, `{reference_note}` |
| `REFUND_DELAYED` | PATIENT | `{amount}` |
| `REFUND_DENIED` | PATIENT | `{amount}`, `{reason_note}` |
| `PAYOUT_APPROVED` | THERAPIST | `{reference}`, `{amount}`, `{account}` |
| `PAYOUT_PAID` | THERAPIST | `{amount}`, `{account}` |
| `PAYOUT_REJECTED` | THERAPIST | `{reference}`, `{reason}` |
| `APPLICATION_APPROVED` | THERAPIST | `{your}` |
| `APPLICATION_REJECTED` | THERAPIST | `{your}`, `{reason_note}` |
| `RATE_CHANGE_APPROVED` | THERAPIST | `{new_rate}` |
| `RATE_CHANGE_REJECTED` | THERAPIST | `{reason_note}` |
| `DOCUMENT_VERIFIED` | THERAPIST | `{document}` |
| `DOCUMENT_REJECTED` | THERAPIST | `{document}`, `{reason_note}` |
| `LEAVE_APPROVED` | THERAPIST | `{dates}` |
| `LEAVE_REJECTED` | THERAPIST | `{dates}`, `{reason_note}` |
| `REPORT_UPLOADED` | PATIENT | `{therapist_name}`, `{report_detail}` |
| `REFERRAL_JOINED` | PATIENT | `{joiner_name}` |
| `REFERRAL_REWARDED` | PATIENT | `{points}` |
| `POINTS_MATURED` | PATIENT | `{points}` |
| `REFERRAL_JOINED` | THERAPIST | `{joiner_name}` |
| `REFERRAL_REWARDED` | THERAPIST | `{points}` |
| `POINTS_MATURED` | THERAPIST | `{points}` |
| `SESSION_REMINDER_24H` | PATIENT | `{therapist_name}`, `{verb}`, `{when}` |
| `SESSION_REMINDER_24H` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_REMINDER_1H` | PATIENT | `{therapist_name}`, `{verb}`, `{when}` |
| `SESSION_REMINDER_1H` | THERAPIST | `{patient_name}`, `{when}` |
| `SESSION_COMPLETE_REMINDER` | THERAPIST | `{patient_name}` |
<!-- placeholders:end -->

A test (`test_notification_template_docs.py`) fails when this table drifts from
the registry and prints the replacement.

**Push switch.** `pushEnabled: false` on a `(type, audience)` skips the push
only; the feed row is still written (`safe_notify(..., push=False)`). A type with
no switch row follows `TemplateDef.push_default`, which is on for every type
except `PAYOUT_APPROVED`, `PAYOUT_PAID` and `PAYOUT_REJECTED`; for those an
explicit `pushEnabled: true` turns the push on.

**Admin endpoints** (`get_admin_user`, under `/api/v1`; every change writes an
`ActivityLog` entry):

| Endpoint | Body | Response |
|---|---|---|
| `GET /admin/notification-templates` | | `200` `{templates: [...]}`: per template the category, description, placeholders with examples, `default`, `pushEnabled` and `locales` (`en`: override or default, `ne`: `null` until set) |
| `PUT /admin/notification-templates/{type}/{audience}/{locale}` | `title` (1..120), `body` (1..500), trimmed, no control characters | `200` the template; `422` for unknown placeholders |
| `DELETE /admin/notification-templates/{type}/{audience}/{locale}` | | `204`, resets that locale to the default (`ne` back to `null`) |
| `PATCH /admin/notification-templates/{type}/{audience}` | `pushEnabled` | `200` the template |
| `POST /admin/notification-templates/{type}/{audience}/{locale}/preview` | `title`, `body` | `200` `{title, body}` rendered with the placeholders' examples; nothing is saved |

`locale` is `en` or `ne`; an unknown `(type, audience)` is `404`.

**Adding Nepali.** Nothing in code changes: an admin saves the `ne` text of each
template (`PUT .../ne`), and recipients whose latest device registered with
`locale: "ne"` get it. Until a template has `ne` text they get the English one.
To ship Nepali defaults instead, add a locale table next to `DEFAULT_TEMPLATES`
and extend the resolution in `Overrides.resolve`.

## Rating request

When a visit completes, the patient gets `SESSION_RATE_REQUEST` (category
`BOOKINGS`, default title "How was your session?", body "How was your session
with {therapist_name}? Tap to rate.") if that session can still be rated: it has
no review yet and its rating window is open (14 days from the visit's end, or
from its date when it has no end time; `REVIEW_RATING_WINDOW_DAYS`). Otherwise
the patient gets the plain `SESSION_COMPLETED`. `refType` is `SESSION` and
`refId` is the session id, so the app opens the rating screen for that session
from the tap. The rule is `review_state(...) == "RATABLE"` in
`app/services/review_rules.py`, the same one behind `GET /reviews/to-rate`. See
[reviews.md](reviews.md).

## Visit reminders

Two reminders per scheduled visit, to the patient and the therapist, written to
the feed and pushed through the normal path (templates, preferences, category
`REMINDERS`, channel `reminders`):

| Type | Sent when the visit is | Default title |
|---|---|---|
| `SESSION_REMINDER_24H` | more than 23 h and at most 24 h away | Visit tomorrow |
| `SESSION_REMINDER_1H` | more than 30 min and at most 60 min away | Visit within the hour |

Times are the visit's slot on the Nepal wall clock (`app/clock.py`). Only
`SCHEDULED` sessions qualify: not `PENDING_HOLD`, `CANCELLED`, `IN_PROGRESS`,
`COMPLETED`, nor ones with a pending `RESCHEDULE_REQUESTED` or
`DECLINE_REQUESTED`. A visit first seen inside a window is reminded on
the next pass, however late in the window it was booked: one booked 45 minutes
ahead gets its confirmation and then the `1H` reminder.

**Scheduler.** `app/services/reminder_scheduler.py` starts an asyncio task in the
app lifespan (after the database connects, stopped on shutdown). It runs
`run_reminder_pass` (`app/services/reminders.py`) every 60 seconds, starting
immediately. A pass that raises is logged and the loop continues.
`REMINDERS_ENABLED=false` keeps it from starting. The loop lives inside the API
process, so reminders need an API process that is always on: a host that puts
the service to sleep when idle misses the windows it sleeps through.

**Claim table.** A pass loads `SCHEDULED` sessions dated today and tomorrow in
one query and works out which are due. It reads the claims that already exist
for those visits in one query and skips them, so a reminder that went out costs
no further writes. For each remaining one it inserts a
`SessionReminder(sessionId, kind, slotKey)` row **before** sending anything. The
unique key `(sessionId, kind, slotKey)` is the lock: a unique violation means
another process claimed it first and the reminder is skipped. Because the claim is in the
database, several API processes can run the loop and a restart cannot repeat a
reminder. `slotKey` is `<date>T<HH:MM>`, so a rescheduled visit is a new slot and
is reminded again.

**Completion nudge (SCRUM-130).** The same loop runs a second pass,
`run_completion_reminder_pass`, once a minute (its own `try`, so neither pass
can stop the other). It sends `SESSION_COMPLETE_REMINDER` to the **therapist
only** for a visit that is still `SCHEDULED` at least 30 minutes after its
start (and not more than 24 hours after it, so a deploy does not nudge months of
old visits), or `IN_PROGRESS` with a `startedAt` more than 4 hours ago. It
claims through the same `SessionReminder` table with kind `COMPLETE` and the
fixed slot key `COMPLETE`, so it is sent at most once per session whatever
happens to the slot. The category is `REMINDERS`.

**Housekeeping.** The pass deletes claims older than 7 days, at most once an
hour, so the table stays small.

**Restarts and downtime.** Windows are 1 hour (`24H`) and 30 minutes (`1H`)
wide and the loop runs every minute, so a restart or a short outage only delays
a reminder to the first pass after the API is back. If the API is down for the
whole window the reminder is lost, never sent late: a missed `24H` still leaves
the `1H`, and a missed `1H` leaves nothing. A failure between claiming and
writing the feed row also loses that reminder rather than risking a duplicate,
except when the API is shutting down: the cancelled send releases its claim so
the next pass sends it.

## Configuration

| Key | Default | Meaning |
|---|---|---|
| `FIREBASE_CREDENTIALS_JSON` | empty | Service-account key as a JSON string |
| `FIREBASE_CREDENTIALS_FILE` | empty | Path to the service-account key file |
| `PUSH_ENABLED` | `true` | Set `false` to stop sending even with credentials |
| `REMINDERS_ENABLED` | `true` | Set `false` to not start the visit-reminder scheduler (dev and test environments) |

The FCM provider is used when push is enabled and one of the two credential
keys is set; otherwise a no-op provider logs at debug level and drops the push.
`get_push_provider()` caches the choice for the process (`get_push_provider.cache_clear()`
resets it). Firebase is initialised lazily on the first send, so the API boots
without Firebase and a bad key only costs the pushes.

### Running with real credentials

1. Firebase console -> Project settings -> Service accounts -> **Generate new
   private key**.
2. Either point `FIREBASE_CREDENTIALS_FILE` at the downloaded file (mount it
   into the container, keep it out of git), or put the whole JSON on one line,
   in single quotes, in `FIREBASE_CREDENTIALS_JSON`.
3. Restart the API. Register a device from the app and trigger a notification
   (for example book a session); the push arrives on that device.

## Failure behaviour

- The feed row is always written first and is never rolled back by a push
  failure.
- `push_notification` never raises. Provider errors, timeouts and database
  errors are logged and dropped; one failing device does not stop the others.
- Dead tokens (`UNREGISTERED`, `SENDER_ID_MISMATCH`) are deleted. Quota,
  network, server and `INVALID_ARGUMENT` errors keep the token (FCM uses
  `INVALID_ARGUMENT` for bad payloads too).
- Logs carry at most the first 8 characters of a token, never credentials.
- Delivery is best effort: there is no retry or queue. On shutdown the API
  waits up to 5 seconds for pushes in flight and cancels the rest; a push lost
  while the API restarts is still in the in-app feed.

## Owner items (`TODO(owner)`)

- Create the Firebase project, add the Android and iOS apps, and generate the
  service-account key (see above).
- Upload the APNs key to Firebase (Project settings -> Cloud Messaging) so iOS
  pushes are delivered.
- Set `FIREBASE_CREDENTIALS_JSON` or `FIREBASE_CREDENTIALS_FILE` in the
  production environment.

## Known limits

- `firebase-admin` 7.7 marks `Message.token` deprecated in favour of `fid`
  (Firebase installation id). The contract registers FCM registration tokens, so
  the adapter still sends `token`; it works; the SDK emits a `DeprecationWarning`
  (hidden by Python's default filters). Switching to `fid` would change the
  contract.
- Per-category switches arrive in the later preferences phase.
