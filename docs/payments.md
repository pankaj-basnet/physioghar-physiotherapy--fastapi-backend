# Payments

How money moves through the API: gateways, the payment state machine,
callbacks, refunds and reconciliation. Code lives in `app/services/payments/`.

## Providers

| Rail | Status | Start | Verify | Server webhook | Refund API | Currency |
|---|---|---|---|---|---|---|
| eSewa (ePay v2) | **Live-ready** | Signed HTML form POST | Signed `data` redirect **plus** status API | None | None (merchant panel) | NPR |
| Khalti (KPG-2) | **Live-ready** | `epayment/initiate/` → hosted `payment_url` | `epayment/lookup/` | None | Full and partial | NPR (paisa, minimum Rs 10) |
| Cash on visit | Live | — | Settled when the visit completes, or by an admin | — | Handed back in person | NPR |
| Fonepay | **Refuses all operations** | — | — | — | — | NPR |
| Stripe | **Refuses all operations** | Hosted Checkout (planned) | Webhook (planned) | Yes | Yes | USD and others |
| ConnectIPS, card, PayPal, Google Pay, Apple Pay | **Not payable** | — | — | — | — | — |

A method is payable only if it is cash or a *configured* gateway
(`registry.is_payable_method`). Everything else is refused with 400. Card and
the other international methods used to settle as `COMPLETED` with no money
taken; `GET /settings/payment-methods` now hides any method that cannot take
money.

### Pending merchant onboarding

- **Fonepay**: the API documentation and credentials come from Fonepay during
  merchant onboarding and are not public. Third-party samples disagree (an
  HMAC-SHA512 "DV" redirect vs. an RSA-signed v2 API), so nothing has been
  built from them. Once the official documents arrive, implement
  `FonepayGateway` in `fonepay.py` against the same interface as `khalti.py`.
- **Stripe**: requires a legal entity (and a Stripe account) in a
  Stripe-supported country; Nepal is not one. When that exists, implement
  `StripeGateway` with hosted Checkout Sessions (no card data ever reaches
  this server), make `POST /payments/webhooks/stripe` verify the
  `Stripe-Signature` header with `STRIPE_WEBHOOK_SECRET` and record each event
  through `events.record_event` with Stripe's event id, and use the Refunds API.
  Charging a different currency from the invoice must store `chargedAmount`,
  `chargedCurrency` and `exchangeRate`; there is no silent conversion.

## Money rules

- Money is `Decimal` everywhere (`money.py`); the DB columns are
  `numeric(12,2)`. Floats are only converted at the edges (`to_decimal` goes
  through `str()`).
- NPR gateway totals are **whole rupees, rounded half-up once**, when the
  payment row is written (`gateway_total`). What is stored is exactly what the
  gateway is asked to charge and later verified against.
- Every amount is NPR today. The server prices the session (therapist price +
  platform fee − points); the client's `fee` is never used for money.
- A provider that cannot charge the invoice currency is refused, never
  converted.

## Payment states

`Payment.status` is changed only by `state.transition_payment()`, a
compare-and-set (`update_many` filtered on the status the caller read), so
two racing callbacks cannot both settle a payment. Every change writes a
`PaymentAuditLog` row (from, to, source, actor, detail).

```
PENDING ──▶ COMPLETED ──▶ REFUND_PENDING ──▶ PARTIALLY_REFUNDED ──▶ REFUNDED
   │            ▲  ▲            │   ▲                │
   ├▶ FAILED ───┘  │            │   └────────────────┘
   └▶ CANCELLED ───┘            └──▶ COMPLETED  (refund failed)
```

- `FAILED/CANCELLED → COMPLETED` is a late settlement. Only a
  provider-verified source (`callback`, `confirm`, `webhook`, `reconcile`) or an
  admin can make it, and it opens a refund case when the booking is gone.
- `COMPLETED → REFUNDED` directly is admin-only: it records a refund made
  outside the system.
- A captured payment (`COMPLETED`, `REFUND_PENDING`, `PARTIALLY_REFUNDED`,
  `REFUNDED`) cannot be deleted or have its amount edited.

Gateway payments stay `PENDING` while the patient is at checkout; each
hand-off is a `PaymentAttempt` (`INITIATED`, `SUPERSEDED`, `COMPLETED`,
`FAILED`, `CANCELLED`).

## Booking flow

1. `POST /payments/process` (patient). An optional `Idempotency-Key` header
   makes a retry return the same booking (with a fresh checkout) rather than
   create a second one.
2. Gateway methods create the session as `PENDING_HOLD` (the slot is not
   locked), the payment as `PENDING`, and attempt #1. The response's
   `initiation` tells the client how to reach the gateway (`form` or `redirect`).
3. The patient pays; the gateway redirects the browser to the web route
   `/api/webhooks/payments/{vendor}`, which forwards the parameters to
   **`POST /payments/callback/{provider}`** (public).
4. The callback is persisted as a `PaymentEvent`, must reference an attempt
   we issued (and, for eSewa, carry a valid signature), and is then verified
   **with the provider** (eSewa status API, Khalti lookup). Only the
   provider's answer changes the payment.
5. On `COMPLETED` the hold becomes `SCHEDULED` exactly once. If the slot was
   taken meanwhile the result is `CONFLICT`; if the hold had already expired
   it is `REFUND_REQUIRED`, and a refund case is opened in both situations.
6. `POST /payments/{id}/retry` starts a new attempt on the same payment while
   the hold is alive. A failed payment releases its hold, and the patient books
   again.

`POST /payments/{id}/confirm` (owner-authenticated) still works for older
clients and runs the same verification.

## Refunds

Approval and execution are separate steps.

```
Refund:   PENDING ──approve──▶ PROCESSING ──admin pays──▶ COMPLETED
             │        └▶ APPROVED      └──could not send──▶ FAILED ──retry──▶ PROCESSING
             │       (no wallet yet)
             └──deny──▶ DENIED
```

- Every refund is paid by hand. `REFUNDS_AUTO_EXECUTE=true` sends refunds to
  provider APIs instead (Khalti only); it is off by default and needs the
  provider's error handling reviewed before it is turned on.
- `PUT /admin/refunds/{id}` with `status: "Approved"` on a refund linked to a
  payment starts the payout. If the case has no wallet (cases the system or an
  admin opened), it waits as `APPROVED` and the patient is asked through
  `PUT /payments/refunds/{id}/payout-details`. An admin can enter them with
  `PUT /admin/refunds/{id}/payout-details`.
- To pay: `POST /admin/refunds/{id}/claim`, send the money, then
  `POST /admin/refunds/{id}/mark-completed` with the reference, or
  `/mark-failed` with a reason. `detailsWrong: true` clears the wallet and asks
  the patient again. `/release` hands a claim back. A reference can only be used
  once per method; only cash can go without one.
- A refund can never exceed captured − refunded − in-flight.
- `POST /admin/refunds/{id}/execute` puts a failed refund back in the queue.
- Payouts waiting over `REFUND_OVERDUE_AFTER_HOURS` (48) raise one admin
  notification, from the reconcile job.
- `GET/PUT /settings/refund-policy` holds the claim window in days, the late
  cancellation cutoff in hours and the late refund percent. The window counts
  from the visit's scheduled date, or the payment date when there is no visit,
  and closes new patient claims only.
- A patient cancelling inside the cutoff is owed that percent of the session
  fee; the platform fee is kept. Any other cancellation is refunded in full.
- Each execution is a `RefundTransaction`
  (`GET /admin/refunds/{id}/transactions`).
- Cancelling or deleting a paid booking, on any path, opens a `SYSTEM` refund
  case for an admin to decide on and tells the patient. Cash counts only once
  it was collected (`COMPLETED`); uncollected cash is simply cancelled.
- Packages are paid once for all their visits. A cancelled package visit is
  not refunded; the patient can schedule it again. An admin ends a whole
  package with `POST /packages/purchases/{id}/cancel`: visits not started are
  called off and a case opens for the paid share of every visit not completed.
- Patients see their cases at `GET /payments/refunds/mine`.
- Cases filed before refunds were linked to payments (`paymentId` null) can
  only be resolved by hand, as before.

## Reconciliation

`scripts/reconcile-payments.py` (cron, every 5–10 minutes) or
`POST /payments/reconcile` (admin) re-checks with the provider:

- gateway payments still `PENDING` after `PAYMENT_RECONCILE_AFTER_MINUTES`;
- gateway payments `CANCELLED` in the last day, in case money arrived late;
- callback events whose processing failed;
- captured payments whose session is still `PENDING_HOLD` (a crash after the
  status change used to strand them). These are repaired locally — the provider
  is not asked again — and the run reports `completionsRepaired`.

Every check is recorded as a `PaymentEvent` with `eventType = "reconcile"`
and the provider's answer. Changes go through the same state machine, so
concurrent runs are safe.

## API summary

| Method | Path | Access | Notes |
|---|---|---|---|
| POST | `/payments/process` | Patient | `Idempotency-Key` header supported |
| POST | `/payments/{id}/retry` | Owner | New checkout on the same payment |
| POST | `/payments/callback/{provider}` | Public | `{"params": {...}}` redirect parameters |
| POST | `/payments/{id}/confirm` | Owner/Admin | Legacy verification. `{"params": {}}` (no callback data) asks the provider via the stored attempt, which is how a killed mobile checkout recovers |
| GET | `/payments/{id}/status` | Owner/Admin | Stored status only; a client may poll this before calling `confirm` |
| POST | `/payments/webhooks/stripe` | Stripe | 503 until Stripe is enabled |
| POST | `/payments/reconcile` | Admin | |
| GET | `/payments/refunds/mine` | Authenticated | |
| POST | `/payments/refunds` | Patient | Claim on own captured payment inside the refund window, one open case per payment. eSewa, Khalti or Fonepay, always with a number and account name |
| PUT | `/payments/refunds/{id}/payout-details` | Patient | Own approved case that has no wallet yet |
| POST | `/payments` | **Admin** (was any user) | Records an off-flow payment as PENDING |
| PUT | `/payments/{id}/status` | Admin | Within the state machine; `reason` query param |
| GET | `/settings/payment-methods` | Public | Only payable, enabled methods |
| GET | `/settings/payment-gateways` | Admin | Gateway status/capabilities; never credentials |
| POST | `/admin/refunds/{id}/execute` | Admin | |
| POST | `/admin/refunds/{id}/claim` | Admin | Takes the payout, so only one admin sends it |
| POST | `/admin/refunds/{id}/release` | Admin | Hands a claim back |
| PUT | `/admin/refunds/{id}/payout-details` | Admin | Enters or corrects the wallet and starts the payout |
| POST | `/admin/refunds/{id}/mark-completed` | Admin | `{"providerRefundId", "paidVia", "paidOn"?, "proofUrl"?, "adminNote"?, "payeeNameConfirmed"}` |
| POST | `/admin/refunds/{id}/mark-failed` | Admin | `{"reason", "detailsWrong"?}` |
| GET / PUT | `/settings/refund-policy` | Public / Admin | Claim window, late cutoff, late refund percent |
| GET | `/admin/refunds/{id}/transactions` | Admin | |

`PaymentResponse` gained `provider`, `amountRefunded` and `paidAt`.

### Managing payment methods

`PUT /settings/payment-methods` (Admin → Settings) sets each method's order,
label, icon and `enabled`. Ids must be known to the platform, and a stored
method cannot be left out: turn it off instead. A method missing from a stored
list cannot be booked. Every save is written to the activity log.

`scripts/seed-settings.py` runs on every container start and only adds new
catalog methods and removes retired ones (`imepay`, `connectips`), so an
admin's choices survive a restart. Adding a gateway is still a code change:
implement the rail, add it to the registry and, for redirect gateways, to
`VENDORS` in the web callback route. Refund payout wallets are a separate list
(`app/models/refund.py`), so turning a method off at checkout does not stop
refunds to it.

## Sandbox testing

- **eSewa**: `ESEWA_ENV=uat`, product code `EPAYTEST`, secret
  `8gBm/:&EnhH.1/q` (public sandbox values). Test wallet IDs `9806800001`–`5`,
  password `Nepal@123`, MPIN `1122`, OTP `123456`.
- **Khalti**: create a merchant at `test-admin.khalti.com` (login OTP
  `987654`) and copy its secret key into `KHALTI_SECRET_KEY`, `KHALTI_ENV=test`.
  Test wallet IDs `9800000000`–`5`, MPIN `1111`, OTP `987654`.
- Gateway redirects must reach the web app: run it locally on
  `http://localhost:3000`, or set the `*_SUCCESS_URL` / `*_RETURN_URL` to a
  tunnel. Then book with eSewa or Khalti, pay with the test wallet and watch
  `PaymentEvent` / `PaymentAuditLog`.
- Automated tests (`test/test_payment_gateways.py`) mock every provider call;
  nothing in the suite contacts a gateway.

## Production checklist

1. Back up the database, then run `prisma migrate deploy`
   (`20261105000000_payment_gateway_core`). The migration casts
   Payment/Refund amounts to `numeric(12,2)` and backfills `Payment.provider`
   and `Refund.paymentId` (new columns only).
2. Run `prisma generate`. The generator needs `enable_experimental_decimal`,
   which is already set in `schema.prisma`.
3. Set live credentials: `ESEWA_ENV=prod` + merchant product code/secret;
   `KHALTI_ENV=live` + live secret key. Use HTTPS success/return URLs on the
   production web domain. Startup refuses unknown env names and any localhost
   return URL in live mode.
4. Deploy the API **and** the web callback route change together (the route now
   calls `/payments/callback/{vendor}`; the old `/confirm` path keeps working).
5. Schedule `scripts/reconcile-payments.py` every 5–10 minutes.
6. Re-run `scripts/seed-settings.py` or toggle `enabled` on methods; card,
   PayPal, Google Pay and Apple Pay are hidden automatically either way.
7. Make a small live payment and refund it (Khalti through the API, eSewa in the
   merchant panel, then mark it completed) before announcing.
8. Set `CORS_ORIGINS` to the production web origins only. The API now builds
   `allow_origins` from that list (it is not a wildcard), so confirm the deployed
   value before taking live money.
