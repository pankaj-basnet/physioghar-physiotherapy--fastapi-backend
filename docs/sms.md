# SMS (API side)

One way to send a transactional SMS: `send_sms` in `app/services/sms/send.py`. It
is durable (a row per attempt), capped, idempotent, and provider-agnostic. It
has no endpoints and no OTP logic; the phone OTP flows below build on it.

## Providers

`SMS_PROVIDER` picks one, built on first use by `get_provider()` (cached for the
process; tests call `get_provider.cache_clear()`).

| Value | Behaviour |
|---|---|
| `none` (default) | Nothing is sent. `send_sms` records a `skipped` row with reason `disabled`. Callers fall back to email, or answer 503. |
| `console` | Logs the 10-digit number and the message, code included, at INFO. Local development only: startup refuses it when `UVICORN_RELOAD=false`, which is how this app tells production from development. |
| `sparrow` | Sparrow SMS API 2.0. Startup refuses it without `SPARROW_TOKEN` and `SMS_SENDER_ID`. |

A provider implements `send(to_national, text) -> SendResult(ok, code, message,
unhealthy)` and `credits() -> float | None`, and reports failure instead of
raising.

### Sparrow adapter (`sparrow.py`)

- Send: `POST {SPARROW_BASE_URL}/sms/`, form fields `token`, `from`, `to` (the
  10-digit national number, no `+977`), `text`. Over HTTPS, with
  `SMS_TIMEOUT_SECONDS`.
- Credits: `GET {SPARROW_BASE_URL}/credit/?token=...`, reads `credits_available`.
  `None` on any failure. The token is in the query string (Sparrow offers no
  other way), so the `httpx` logger is held at WARNING to keep the URL out of the
  logs.
- HTTP 200 with `response_code` 200 is `ok`: the message was queued.
- HTTP 403 carries `response_code`. 1001 (server IP not whitelisted), 1002
  (invalid token), 1003/1004 (account inactive), 1005/1006 (account expired),
  1008 (invalid sender), 1012/1013 (no or too few credits) are `unhealthy`. Others
  (1000, 1007, 1010, 1011, unknown) fail the message and log a WARNING.
- A timeout, connection error, 5xx or unreadable reply is `code="network"`. It is
  never retried: the message may still have gone out.
- Logs carry only `response_code`, `response` and the masked number. Never the
  token, the text or a full number.

### What Sparrow does not give us

- No message id in the send reply, so no per-message tracking beyond our own row.
- No delivery reports (no API, no webhook; the web panel only). `sent` means
  Sparrow queued the message, not that the phone received it.
- No documented segment accounting. One credit is assumed per message, so the
  cost we store is an estimate (`SMS_COST_PER_SMS_NPR` x segments).

## Config

All keys are optional; declare new ones in `Settings` (`extra="forbid"`). Startup
fails on a value that would silently defeat a cap: `SMS_COST_PER_SMS_NPR` and
`SMS_TIMEOUT_SECONDS` must be finite and above 0, `SMS_MONTHLY_CAP_NPR`,
`SMS_DAILY_CAP_COUNT` and `SMS_LOW_CREDIT_THRESHOLD` finite and 0 or more, and
with `SMS_PROVIDER=sparrow`, `SPARROW_BASE_URL` must start with `https://` (the
token is sent in the request).

| Key | Default | Meaning |
|---|---|---|
| `SMS_PROVIDER` | `none` | `none`, `console` or `sparrow` |
| `SPARROW_TOKEN` | empty | API token from the Sparrow dashboard |
| `SPARROW_BASE_URL` | `https://api.sparrowsms.com/v2` | |
| `SMS_SENDER_ID` | empty | Sender identity Sparrow approved |
| `SMS_TIMEOUT_SECONDS` | 10 | Per request |
| `SMS_COST_PER_SMS_NPR` | 2.0 | Estimate only |
| `SMS_MONTHLY_CAP_NPR` | 5000 | Placeholder, the owner must confirm |
| `SMS_DAILY_CAP_COUNT` | 500 | Sent messages per Nepal day |
| `SMS_LOW_CREDIT_THRESHOLD` | 50 | Credits below this log an ERROR |

## `send_sms`

```python
outcome = await send_sms(db, phone_e164="+9779841234567", purpose="...",
                         text=render_otp_text(code, minutes),
                         idempotency_key="...", user_id=None, ip_hash=None)
# SmsOutcome(status="sent" | "failed" | "skipped", reason)
```

Checked in this order; the first that applies wins and is recorded.

1. **Idempotency.** A row already exists for `idempotency_key`: its outcome is
   returned and the provider is not called. The row is created before the call
   under the unique key, so of two concurrent calls with one key the loser reads
   the winner's row instead of sending.
2. `disabled`: the provider is `none`.
3. `non_nepal`: not a `+977` mobile. Nothing else ever reaches a provider.
4. `unhealthy`: the provider reported a misconfiguration or no credit within the
   last 5 minutes (in-process window). One ERROR is logged when the window opens.
5. `daily_cap`: messages since midnight in Nepal (UTC+5:45) that were sent or
   timed out reached `SMS_DAILY_CAP_COUNT`.
6. `monthly_cap`: this month's estimated spend plus this message's cost would
   exceed `SMS_MONTHLY_CAP_NPR`. The month is the Gregorian calendar month in
   Nepal time.

Both caps count a `failed` row whose `providerCode` is `network` like a sent one
(a timeout says nothing about whether Sparrow delivered and billed the message),
the monthly spend at the estimate (`segments x SMS_COST_PER_SMS_NPR`). Other
failures, skips and the transient `unknown` row do not count.
7. Call the provider.

`skipped` rows carry the reason in `error` and cost 0. `failed` rows carry the
provider's code in `providerCode` (`network` when unknown, `error` if the provider
raised) and a short `error`. `reason` of a `failed` outcome is that code.

Until the provider answers, the row reads `failed` / `unknown`: if the process
dies mid-call, that is what is left, and a retry with the same key will not send
again.

Segments: GSM-7 text is 1 segment up to 160 septets, else `ceil(n / 153)`
(extension characters such as `{` or the euro sign count two). Any other
character makes it UCS-2: 70, else `ceil(n / 67)`. Cost is `segments x
SMS_COST_PER_SMS_NPR` and is stored only for `sent` rows; a timed-out send is added
to the monthly spend at that estimate when the caps are checked.

`render_otp_text(code, minutes)` returns the one template for all purposes
(`{code} is your PhysioGhar code. It expires in {minutes} min. Do not share
it.`), ASCII, one segment for a 6-digit code and any expiry up to 99.

`month_usage(db)` returns the month's sent count and estimated spend (timed-out
sends included in the spend), and
`credits_status()` the provider name, whether it is enabled and its live credit
balance, for the admin status endpoint.

## What is stored

`SmsMessage`: `userId` (a plain string, no foreign key, so the log outlives the
account), `phoneE164`, `purpose`, `provider`, `status`, `providerCode`, `error`,
`segments`, `costNpr`, `ipHash`, unique `idempotencyKey`, `createdAt`. It never
stores the code or the message text. Logs and admin lists show numbers masked
(`98****1234`).

## Low credit alert

A successful send schedules a background check (`credit_alert.py`). It asks the
provider for the balance at most every 10 minutes and logs one ERROR at most
once an hour while the balance is below `SMS_LOW_CREDIT_THRESHOLD`. State is per
process; there is no scheduler and no table. The `console` and `none` providers
report no balance, so they never alert.

## Failure handling

- Provider down, slow or misconfigured: `failed` or `skipped (unhealthy)`; the
  caller falls back to email or tells the user to retry.
- Nothing retries inside `send_sms`.
- Everything that can be wrong with the operator's setup (token, sender ID,
  whitelisted server IP, credits) shows up as an ERROR in the logs with the
  Sparrow response code.

---

# Phone OTP

Three uses, one code store (`PhoneOtp`, `app/services/phone_otp.py`): verify the
signed-in user's phone, sign in with an SMS code, reset a password with an SMS
code. Sign-in and reset are for **patients with a verified phone** only;
therapists and admins never use them (email stays their only recovery path).

## Endpoints

| Method | Path | Auth | Body | Success |
|---|---|---|---|---|
| POST | `/auth/phone/send-otp` | user | none | `202 {resendAfter, expiresIn}` |
| POST | `/auth/phone/verify-otp` | user | `{code}` | `200 {phoneVerified: true}` |
| POST | `/auth/phone/login/send-otp` | none | `{phone}` | `202 {resendAfter}` |
| POST | `/auth/phone/login` | none | `{phone, code}` | `TokenResponse`, as `/auth/login-otp` |
| POST | `/auth/phone/forgot-password` | none | `{phone}` | `202 {resendAfter}` |
| POST | `/auth/phone/reset-password` | none | `{phone, code, newPassword}` | `204` |
| GET | `/admin/sms/status` | admin | | `{provider, enabled, creditsAvailable, sentThisMonth, spendThisMonthNpr, monthlyCapNpr, dailyCapCount, sentToday, capReached}` |
| GET | `/admin/sms/messages?limit=50&cursor=` | admin | | `{items: [{id, phoneMasked, purpose, status, providerCode, segments, costNpr, createdAt}], nextCursor}` |

`creditsAvailable` is the live Sparrow balance, `null` when unknown.
`sentToday` counts messages since Nepal midnight that were sent or timed out, and
`spendThisMonthNpr` includes timed-out sends at the estimate. `capReached` is
true when `send_sms` would refuse the next OTP message for a cap: it is computed
by the same function (`cap_reason`), so it covers the daily count and the monthly
spend plus that message's cost. The cursor is opaque
(`createdAt` + `id`); a bad one is a 400. Phones in the log are masked
(`98****1234`).

Errors use the usual envelope. `send-otp` answers 400 `No phone number on this
account` / `Phone number is already verified`, 409 `This phone number is already
verified on another account`, 429, and 503 `SMS is unavailable right now. Try
again later.` (no email fallback for phone verification). `verify-otp`,
`login` and `reset-password` answer 400 `Invalid or expired verification code`
for every failure (wrong, expired, spent, superseded, unknown phone, ineligible
account). `verify-otp` answers 409 if another account verified the number first.

`reset-password` behaves like the email `/auth/reset-password`: the same password
policy, `tokenVersion` bumped in the same update as the password (every access
token issued before the reset stops working), and the user's device tokens
deleted.

**Every 429 from these endpoints carries `resendAfter` (seconds) at the top level
of the JSON body**, plus a `Retry-After` header. That includes the rate-limit
middleware's own 429, which also keeps `retry_after`.

## Enumeration-neutral flows

`login/send-otp` and `forgot-password` validate only that the body is
`{"phone": <string>}` (anything else is a normal 422). Every string, valid or
not, known or not, eligible or not, on cooldown or not, gets the same
`202 {"resendAfter": OTP_RESEND_COOLDOWN_SECONDS}`. The work happens in a
background task after the response, so neither the body nor the response time
tells the caller whether the phone has an account, whether SMS was used, or
whether the request was dropped. A cooldown is therefore a silent no-op (no 429)
on these two endpoints.

Eligible means: role `PATIENT`, `phoneVerifiedAt` set, `phoneE164` equal to the
normalised input, status not `REJECTED` (how admins deactivate accounts), and the
only account with that number verified. If several accounts have it verified
(the partial unique index is missing, see `docs/phone_numbers.md`), the number is
treated like an unknown one on all four unauthenticated endpoints and one ERROR
with the masked number is logged. `verify-otp` also checks for another verified
holder itself, so it answers 409 without depending on the index.

## Code lifecycle

6 digits from `secrets`, stored as the salted HMAC-SHA256 of the code (the same
helpers as the email OTP), never the code. Expires after `OTP_EXPIRE_MINUTES`,
`OTP_MAX_ATTEMPTS` wrong guesses burn it, it works once, and a newer code for
the same phone and purpose supersedes older unused ones. Attempt counting and
consumption are conditional writes (guard in `where`, count checked), so
concurrent requests cannot beat the limits. Expired rows older than a day are
deleted when a code is issued. `login` and `reset-password` consume only a code
of their own purpose (`login`, `password_reset`); `phone_verify` is a third.
A code is also bound to the account it was issued to (`PhoneOtp.userId`): it is
looked up with the account's id, so one issued while account A held the number
cannot sign in or reset account B if B verifies that number within the code's
lifetime, and B's guesses do not burn A's attempts.

### One code per cooldown window

The cooldown and the hourly counts are read before the code is written, so on
their own they cannot stop a burst of simultaneous requests. Each code is
therefore created under a unique `claimKey`,
`{phone}:{purpose}:{floor(epoch seconds / OTP_RESEND_COOLDOWN_SECONDS)}`
(`{email}:...` for the email OTP, same column on `EmailVerification`). Of any
number of concurrent requests for one target and purpose, exactly one creates
the code and sends the SMS or email; the rest hit the unique index and are
treated as a cooldown (`OtpCooldownError`, a silent no-op on the unauthenticated
endpoints, `created: False` for the email OTP). The new row is written before
older unused codes are superseded, so a request that loses the claim never voids
the winner's code. The sequential cooldown and hourly-cap checks stay as they
were. Two requests that straddle a window boundary can both win; the per-phone
hourly cap and the daily and monthly caps still bound them.

## Delivery and email fallback

`deliver_otp` sends `render_otp_text` through `send_sms` with the idempotency
key `otp:<PhoneOtp id>`. For `login` and `password_reset`, when the SMS is not
sent (provider `none`, provider failure, unhealthy window, daily or monthly cap,
or the address's SMS allowance used up) the same code goes by email to the
account's address with the existing OTP email (`login` / `password_reset`
templates). The code is a `PhoneOtp` row either way, so `login` and
`reset-password` accept it whichever channel carried it. The caller is never
told the channel. Phone verification has no fallback: if SMS cannot be sent the
code is voided (marked used and its claim released, so it holds no cooldown, but
the row stays and counts toward the per-phone and per-user hourly caps) and the
answer is 503.

## Limits

Enforced in the service layer; the rate-limit middleware (per-endpoint rules in
`app/rate_limit/config.py`, 5/min for the code-sending endpoints, 10/min for the
rest) sits on top.

| Limit | Value | Counted from | When reached |
|---|---|---|---|
| Resend cooldown | `OTP_RESEND_COOLDOWN_SECONDS` per phone and purpose | latest unused `PhoneOtp` | 429 on `send-otp`; silent no-op on the unauthenticated endpoints |
| Codes per phone | 5 per hour, any purpose | `PhoneOtp` | 429 on `send-otp`; silent no-op on the unauthenticated endpoints |
| Verification codes per user | 3 per hour | `PhoneOtp` | 429 |
| SMS per address | **30 per hour** | `SmsMessage.ipHash` (sent or failed, not skipped) | 429 on `send-otp`; on the unauthenticated endpoints no SMS is sent and the email fallback is used |
| Daily and monthly caps | `SMS_DAILY_CAP_COUNT`, `SMS_MONTHLY_CAP_NPR` | `SmsMessage` | email fallback, or 503 for phone verification |

The per-address cap is deliberately generous: carrier-grade NAT puts many
Nepali users behind one public address. The per-phone cap and the daily and
monthly caps are what bound the cost.

### Client address behind the web proxy

The address is the one the rate limiter uses (`get_client_ip` in
`app/rate_limit/dependencies.py`): the first `X-Forwarded-For` entry when the
header is present, else the socket peer. It is stored only as a keyed hash.

- The Next.js web app is a proxy. For the per-address limit to be per user, the
  proxy must forward the visitor's address in `X-Forwarded-For` and the API must
  treat that header as the client address. The API reads it whenever it is
  present (`RateLimitConfig.trust_x_forwarded_for` exists but no setting wires it,
  and it does not change which address the limiter uses). Without a forwarded
  header every web user shares the proxy's address and its 30 SMS per hour.
  `src/lib/auth-proxy.ts` in the web repo does not forward it today.
- A client that calls the API directly can send any `X-Forwarded-For` and so
  choose its own bucket. The per-address limit is therefore a convenience, not a
  security control: the per-phone cap (5 per hour) and the global daily and
  monthly caps are the cost backstop.

## Known tradeoffs

- **Anyone who knows a patient's number can use up their SMS codes.** The 5 codes
  per hour cap is per phone and shared by login, reset and phone verification, and
  a code's attempts are spent by whoever guesses. Five requests two minutes apart,
  or five wrong guesses at the live code, lock the number out of SMS sign-in and
  reset for the rest of the hour (each request also texts the owner). No account
  is needed. Email sign-in and reset keep working. Accepted: separate caps per
  purpose would only move the problem, and the per-phone cap is what bounds SMS
  cost.
- **`/auth/phone/verify-otp` spends the code before the unique-index check.** If
  the number was verified by another account in the meantime (409) or the account's
  number changed since the code was sent, the code is already used and the user has
  to ask for a new one under the 3 per hour verification cap. Authenticated users
  can also learn that a number is verified elsewhere from the 409 on `send-otp`;
  the contract specifies that answer. Accepted.

- **The caps are checked, then the message is sent.** Concurrent sends for
  different numbers can all pass the daily and monthly checks before any of them
  is recorded, so a burst can overshoot a cap by up to its own size. The per-phone
  cooldown and `claimKey` bound a burst to one SMS per number per window, and the
  per-address and per-phone hourly caps bound the rest. Accepted.

- **`SmsMessage` keeps full numbers and is never purged.** `phoneE164` is stored
  in clear, with `userId` and `ipHash`, and no code deletes `SmsMessage` rows
  (`PhoneOtp` rows are removed a day after they expire). The log is the audit
  trail for caps and spend, so it grows without bound until the owner decides on a
  retention period and a cleanup. Admin lists and logs show masked numbers.
- **The Sparrow adapter lowers the `httpx` logger to WARNING for the whole
  process.** That keeps the credit URL, which carries the token in its query
  string, out of the logs, and also hides `httpx` INFO lines for every other
  caller (the payment gateways). Accepted; a log filter that redacts `token=`
  would be more local.

## What is not built

- Delivery receipts: Sparrow has no API or webhook for them. `sent` means queued.
- Opt-out / STOP handling and a suppression list.
- Notification or reminder SMS (`notifSms` is unused), Nepali SMS text.
- SMS sign-in or reset for therapists and admins.
- A scheduler: the email fallback and every cap are decided per request.
