# Referrals

How referral codes are given out, who can refer whom, what each side earns,
and how therapists turn points into earnings. The rules live in
`app/services/referrals.py` (codes, attribution), `app/services/points.py`
(referral awards, the ledger) and `app/services/points_cashout.py` (therapists
redeeming points into earnings).

## Codes and links

- Every patient and therapist has a unique `User.referralCode` (`SAHA-XXXXXXXX`,
  DB unique index `User_referralCode_key`). It is set at signup (email, Google,
  admin-created therapist) and lazily by `ensure_referral_code()` for older
  accounts. `scripts/seed-referral-codes.py` backfills any that are missing.
- One link format everywhere: `{APP_PUBLIC_URL}/r/{code}` (`referral_link()`).
- Codes are matched case-insensitively (trimmed and upper-cased).

## Attribution (signup only)

`POST /auth/signup` and `POST /auth/google` take an optional `referralCode`.
`resolve_referrer()` accepts it only when:

| Referrer → new user | Allowed |
|---|---|
| Patient → Patient | ✅ |
| Therapist → Therapist | ✅ |
| Therapist → Patient | ✅ |
| Patient → Therapist | ❌ (a patient account is free to create, so it would be a farming vector) |

…and the referrer's account is `APPROVED` (not suspended, not a therapist still
awaiting approval), and the new account is not the referrer themself (same email,
or same phone compared on the last 10 digits). A refused code never fails the
signup; it is just not recorded. On success `referredByCode` / `referredById`
are stored and never changed. The referrer gets `REFERRAL_JOINED`. A referred
**patient** also gets a welcome voucher (`refereeDiscountNpr`, default Rs 200 off
a session, 90 days).

## What earns points

Every referral pays **points** (`PointTransaction`, type `REFERRAL_EARN`), to
patients and therapists alike. One award per referred user (idempotency key
`referral:{refereeId}:referrer`), within the caps `maxRewardedReferralsPerMonth`
(5) and `maxRewardedReferralsLifetime` (50) per referrer.

| Referrer → referee | Earned when | Status | Points (config key) |
|---|---|---|---|
| Patient → patient | The referee's booking is **confirmed** | PENDING until one of the referee's visits is **completed** | `referralAwardPatientReferrer` (250) |
| Therapist → patient | The referee's booking is **confirmed** | PENDING until one of the referee's visits is **completed** | `referralAwardTherapistRefersPatient` (500) |
| Therapist → therapist | The referee is **verified** (account `APPROVED`) | PENDING for `holdDays` (7), then AVAILABLE | `referralAwardTherapistRefersTherapist` (1000) |

**Booking awards** (`award_referral_for_booking`, `refType = BOOKING`):

- "Confirmed" = the session becomes `SCHEDULED`: at creation for cash, admin
  and package visits; when the gateway payment promotes a `PENDING_HOLD`; or
  when points/voucher cover the whole fee.
- They do **not** mature on the clock (`mature_pending` skips `BOOKING` rows).
  The first completed visit of the referee releases them to AVAILABLE
  (`award_referral_for_session`, run from `after_status_change`) and
  `REFERRAL_REWARDED` is sent.
- Cancelling the booking before the visit voids them (`reverse_booking_award`)
  and holds them again on the referee's next active booking, if any.
- A booking made before this rule existed has no held award; its completed
  visit pays directly.

**Verification awards** (`award_referral_for_verified_therapist`,
`refType = VERIFICATION`): called from every admin approval path (verification
"Verified", approve therapist, edit therapist to active, user status, resolve
performance review). As a safety net, `award_verified_referrals_for()` pays
any verified-but-unrewarded referee whenever the referring therapist opens
`/points/me`, `/points/me/referrals` or `/points/me/redemption`.

**Reversals.** A reversed award is marked `REVERSED` (drops out of the balance)
and re-keyed, so the referee can qualify again later.

- Held booking points: booking cancelled.
- Held points of either kind: the referee is suspended, rejected or removed by
  an admin (`reverse_referral_for_referee`). Usable points stay.
- Points tied to a visit that is refunded, cancelled after completion, or reset
  by an admin (`reverse_for_session`).

## Therapists: points into earnings

Therapists cannot spend points on bookings; they **redeem** them into earnings
at admin-set levels (`therapistRedemptionLevels`, default 100 → Rs 10,
500 → Rs 50, 1000 → Rs 100):

- One level at a time, exactly its points; redeem again any time.
- The points leave as a `REDEMPTION` ledger row (`refType = EARNINGS`), and the
  rupees land as a `TherapistBonus` (`type = REDEMPTION`, `releaseAt = now`),
  counted in `/therapist/earnings/summary` (`bonusEarned`, `monthly[].bonus`) and
  withdrawn with the normal payout request.
- Serialised per user with an advisory lock, so two redemptions at once cannot
  overspend. An `Idempotency-Key` header makes a retry return the first result.

## `TherapistBonus`

| Field | Meaning |
|---|---|
| `therapistId` | `Therapist.id` |
| `amount` | Rupees, `numeric(12,2)` |
| `type` | `REDEMPTION` (points redeemed). Room for other kinds later |
| `status` | `ACTIVE` or `REVERSED` |
| `releaseAt` | When it counts as earned; a redemption is released at once |
| `idempotencyKey` | Unique; `redeem-earnings:{userId}:{key}` |

Deleting a therapist with no payout requests deletes their bonuses too; with
payout history, deletion is refused as before.

## Endpoints

| Method + path | Notes |
|---|---|
| `GET /referrals/validate/{code}?role=PATIENT\|THERAPIST` | **Public**, rate limited 20/min per client. Live check for the signup form. Always 200: `{valid, reason, referrerName ("Asha R."), referrerRole, benefitAmount, benefit}`. `reason` when invalid: `NOT_FOUND`, `INACTIVE_REFERRER`, `ROLE_NOT_ALLOWED`. Self-referral is only checked at signup. |
| `GET /points/me/referrals` | Any role. `{code, link, awardPoints, rewardType: "POINTS", awards: {PATIENT: n, THERAPIST?: n}, refereeDiscount, totalEarned, shareMessage, redemptionLevels (therapist), referrals:[{id, name, role, state, points, joinedAt}]}`. `state`: JOINED (no award yet) → PENDING (held) → REWARDED; APPLIED = referred therapist awaiting verification; INACTIVE = referred account suspended; REVERSED = taken back (e.g. booking cancelled). |
| `GET /points/me` | Balance (`balance`, `pending`, `earned`, `used`). |
| `GET /points/me/redemption` | Therapist only. `{balance, levels:[{points, rupees, affordable}]}`. |
| `POST /points/me/redeem-earnings` | Therapist only. `{points}` = one level's points; optional `Idempotency-Key`. 201 `{points, rupees, balance, bonusId}`; 400 with a reason (not a level, not enough points). |
| `GET /therapist/earnings/summary` | Includes redeemed rupees in `bonusEarned`, `monthly[].bonus`. |

## Admin portal

Web admin **Rewards & Referrals** (`/admin/rewards`, Super + Finance admins)
edits everything below with no deploy; each award reads the setting when it
happens, so a change applies to the next reward and never alters one already
earned.

- `GET/PUT /points/admin/config`: send only the keys that changed. Values are
  range-checked (422 otherwise). `null` is ignored except for `expiryDays`,
  where it switches expiry off. `therapistRedemptionLevels` replaces the whole
  list (points and rupees > 0, no two levels with the same points).
- `GET/PUT /points/admin/rewards`: the whole catalogue (`{rewards: [...]}`)
  replaces the stored one. Refused with 422 when two rewards share an `id`, a
  `PERCENT` reward is outside 1–100, or an `AMOUNT` reward is 0.

## Config (`points_config`)

| Key | Default | Meaning |
|---|---|---|
| `referralAwardPatientReferrer` | 250 | Points a patient earns per referred patient |
| `referralAwardTherapistRefersPatient` | 500 | Points a therapist earns per referred patient |
| `referralAwardTherapistRefersTherapist` | 1000 | Points a therapist earns per verified physiotherapist |
| `therapistRedemptionLevels` | 100→10, 500→50, 1000→100 | `[{points, rupees}]` a therapist can redeem into earnings |
| `refereeDiscountNpr` | 200 | Rs off a referred patient's first visit (welcome voucher) |
| `maxRewardedReferralsPerMonth` / `…Lifetime` | 5 / 50 | Caps per referrer |
| `holdDays` | 7 | Hold on verification awards (booking awards wait for the visit) |
| `pointToNpr` | 1 | Rs value of one point when a **patient** spends it on a booking |
| `expiryDays` | null | Days until earned points expire; null = never |
| `maxRedemptionFractionOfFee` | 0.5 | Most of a session fee a patient's points can cover |
| `referralShareMessagePatient` / `…Therapist` | see `points.py` | Invite text; placeholders `{code}`, `{link}`, `{refereeDiscount}` |

Notifications: `REFERRAL_JOINED` at signup; `REFERRAL_REWARDED` when points are
credited (booking points released by a completed visit, or a verification
award); `POINTS_MATURED` when held points clear.
