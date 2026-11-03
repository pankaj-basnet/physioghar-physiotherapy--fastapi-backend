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
   producer in `app/services/notification_events.py` calls `safe_notify` or
   `notify_once`, which writes the `Notification` feed row.
3. Once the row exists, `safe_notify` calls `schedule_push`
   (`app/services/push/dispatch.py`). That starts `push_notification` as a
   background task and returns at once, so the request is not slowed down. The
   admin `POST /notifications` route schedules a push the same way.
4. `push_notification` loads the recipient. Anyone who is not a `PATIENT` or
   `THERAPIST` is skipped. It builds the payload from the feed row and sends it
   to each of the user's tokens through the configured provider, each send with
   a 10 second timeout.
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

A user's tokens are all deleted on `POST /auth/logout-all` and when the
password is changed (`/auth/change-password`, `/auth/reset-password`).
`POST /auth/logout` leaves them alone: the app unregisters its own token first.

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

## Configuration

| Key | Default | Meaning |
|---|---|---|
| `FIREBASE_CREDENTIALS_JSON` | empty | Service-account key as a JSON string |
| `FIREBASE_CREDENTIALS_FILE` | empty | Path to the service-account key file |
| `PUSH_ENABLED` | `true` | Set `false` to stop sending even with credentials |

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
- Delivery is best effort: there is no retry or queue. A push lost while the
  API restarts is still in the in-app feed.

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
- Device locale and per-category switches arrive in the later templates and
  preferences phases.
