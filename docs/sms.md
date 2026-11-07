# SMS (API side)

One way to send a transactional SMS: `send_sms` in `app/services/sms/send.py`. It
is durable (a row per attempt), capped, idempotent, and provider-agnostic. It
has no endpoints and no OTP logic; those build on it.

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

All keys are optional; declare new ones in `Settings` (`extra="forbid"`).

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
5. `daily_cap`: sent messages since midnight in Nepal (UTC+5:45) reached
   `SMS_DAILY_CAP_COUNT`.
6. `monthly_cap`: this month's estimated spend plus this message's cost would
   exceed `SMS_MONTHLY_CAP_NPR`. The month is the Gregorian calendar month in
   Nepal time.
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
SMS_COST_PER_SMS_NPR` and is stored only for `sent` rows. A timed-out send that
did go out is therefore not counted against the monthly cap.

`render_otp_text(code, minutes)` returns the one template for all purposes
(`{code} is your PhysioGhar code. It expires in {minutes} min. Do not share
it.`), ASCII, one segment for a 6-digit code and any expiry up to 99.

`month_usage(db)` returns the month's sent count and estimated spend, and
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
