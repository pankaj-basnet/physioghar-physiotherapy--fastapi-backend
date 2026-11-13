# Referrals & Rewards — gap analysis and plan

Branch: `feat/referrals-rewards` · Status: **in progress** — steps 1–3 implemented (2026-11-13), see `docs/referrals.md`

Tick `[x]` what we should build, strike or delete what we should not. Items marked
**DECIDE** need a product answer before coding.

---

## 1. What already exists

| Area | Where | Notes |
|---|---|---|
| Points ledger (append-only, idempotent) | `PointTransaction` model, `app/services/points.py` | Earn/spend/reverse rows; balance derived; PENDING → AVAILABLE after `holdDays` (matured on read) |
| Config (admin-editable) | `Setting` key `points_config`, `GET/PUT /points/admin/config` | Tiers: patient→friend 250, therapist→therapist 1000, therapist→patient 500; caps 5/month, 50 lifetime; max 50% of fee redeemable |
| Referral attribution | `POST /auth/signup`, `POST /auth/google` | Code captured once at signup → `User.referredById` |
| Referral payout | `award_referral_for_session()` on session → COMPLETED | Once per referred user, capped, PENDING hold |
| Reversal | session cancelled-after-complete, refunds, admin reset | Negative ADJUSTMENT row, original marked REVERSED |
| Referee welcome voucher | `issue_welcome_voucher()` | Rs 200 off first visit, 90 days, patients only |
| Other earn rules | `award_review_bonus` (50), `award_milestone` (250 every 10 sessions) | Hardcoded constants |
| Rewards catalog → vouchers | `Setting` key `rewards_catalog`, `RewardVoucher` model, `app/services/rewards.py` | Rs 200 off session, 10% off package, free visit, shop (disabled) |
| Spending | `/payments/process` (points + voucher), `/packages` purchase (voucher), `POST /points/sessions/{id}/apply` | Voucher released if booking fails/cancels |
| User endpoints | `GET /points/me`, `/me/transactions`, `/me/referrals`, `/me/vouchers`, `/rewards`, `POST /rewards/{id}/redeem` | Shared by both roles |
| Admin endpoints | `POST /points/admin/grant`, `GET/PUT /points/admin/config`, `GET/PUT /points/admin/rewards` | |
| Notifications | `notify_referral_joined`, `notify_referral_rewarded`, `notify_points_matured` | |
| Tests | `test_points.py`, `test_referral_tiers.py`, `test_packages_rewards.py` | |

**Verdict:** the patient side is largely ready. The therapist side is not — it has
config and a screen, but no payout path actually works.

---

## 2. Gaps found

### A. Bugs (therapist referrals never pay out)

- [x] **A1. Therapist → patient referrals are rejected at signup.**
  `auth.py` signup requires `referrer.role == new_user.role`, and Google sign-in requires
  `referrer.role == "PATIENT"`. So the `referralAwardTherapistRefersPatient` (500) tier is
  dead config. Fix: allow THERAPIST→PATIENT and THERAPIST→THERAPIST and PATIENT→PATIENT;
  decide on PATIENT→THERAPIST (see D2).
- [x] **A2. Therapist → therapist award can never fire.**
  The award only runs when the *referred* user completes a session **as a patient**
  (`session.patientId`). A referred therapist never does. Need a separate trigger —
  see D1.
- [x] **A3. Therapists have no referral code until they open the dashboard.**
  Signup only generates `referralCode` for patients; `/points/me/referrals` then returns
  an empty code and a broken link (`/r/`). Fix: generate at therapist signup + lazily in
  `/points/me/referrals`, and backfill existing users with a script.
- [x] **A4. Two different referral links.** Therapist dashboard hardcodes
  `https://sahayatri.np/join/{code}`; `/points/me/referrals` uses
  `{APP_PUBLIC_URL}/r/{code}`. Pick one helper (`referral_link(code)`) used everywhere,
  including `GET /patients/me/referral`.
- [x] **A5. `referralCode` is not unique in the DB.** Only indexed. Collision is unlikely
  (36^8) but a duplicate makes attribution ambiguous (`find_first`). Add `@unique`
  + retry on collision in `generate_referral_code`.

### B. Missing features — referrals

- [x] **B1. Public code check:** `GET /api/v1/referrals/validate/{code}` → `{valid, referrerName (first name only), referrerRole, refereeBenefit}` so the signup form can show "Invited by Sita — Rs 200 off your first visit". Rate-limited, no auth.
- [x] **B2. Referral entry shows role and progress.** Add `role` and a clearer state per
  referee to `ReferralEntry`: `JOINED` → `APPLIED` (therapist pending approval) /
  `FIRST_SESSION_PENDING` → `PENDING` (on hold) → `REWARDED` / `REVERSED` / `CAPPED` (joined
  after cap was hit — currently shows as JOINED forever).
- [x] **B3. Headline amounts per role.** `/points/me/referrals` returns one `awardPoints`.
  Therapists have two tiers; return `awards: {patient: 500, therapist: 1000}` (keep
  `awardPoints` for old clients).
- [x] **B4. Share copy/assets.** Return a ready `shareMessage` from config so app copy can
  change without a release. *(nice-to-have)*

### C. Missing features — rewards

- [ ] **C1. Role-scoped catalog.** Every reward today is a patient discount, yet therapists
  see the same list and can redeem it. Add `roles: ["PATIENT"|"THERAPIST"]` to catalog items;
  filter `GET /points/rewards` and enforce on redeem.
- [x] **C2. How therapists spend points** — resolved by D3: therapists get cash, not points.
  Catalog stays patient-only (C1 enforces it).
- [ ] **C3. Points expiry.** `expiryDays` is stored on grants but nothing ever writes an
  `EXPIRY` row or notifies. If we want expiry: mark-on-read like `mature_pending`, plus an
  "expiring soon" notification. *(could defer — off at launch)*
- [ ] **C4. Move hardcoded earn rules into config.** `REVIEW_BONUS_POINTS`,
  `MILESTONE_EVERY_SESSIONS`, `MILESTONE_POINTS`, `WELCOME_VALID_DAYS` → `points_config`
  so admin can tune them.
- [ ] **C5. Voucher history.** `/me/vouchers` only lists ACTIVE. Add `?status=USED|EXPIRED|ALL`
  for a "My rewards" history tab.

### D. Admin

- [ ] **D-a. Referral overview:** `GET /points/admin/referrals?search=&role=&state=` —
  referrer, referee, roles, state, amount, dates. Needed to spot farming.
- [ ] **D-b. User ledger view:** `GET /points/admin/users/{id}/transactions` + balance.
- [ ] **D-c. Manual adjust / reverse:** `POST /points/admin/adjust` (signed delta with
  reason, can go negative) and `POST /points/admin/transactions/{id}/reverse`. Today admin
  can only *grant positive* amounts.
- [ ] **D-d. Stats:** `GET /points/admin/stats` — points issued / redeemed / outstanding
  liability (in NPR), referrals this month, top referrers.
- [ ] **D-e. Log admin actions to `ActivityLog`.**

### E. Anti-abuse (review — some may be overkill)

- [x] **E1.** Block self-referral by phone as well as email (same phone, different email).
- [ ] **E2.** Referral payout only if the referee's first session was **paid** (not 100%
  voucher/free-visit funded) — otherwise free-visit voucher + referral is a loop.
- [ ] **E4.** A referral reversal after the points were already spent drives the patient
  balance negative (reversal writes a full negative ADJUSTMENT). Decide: allow negative
  (blocks redeeming until earned back) or clamp the reversal to the current balance.
- [ ] **E3.** Caps currently count referee welcome bonuses too (when `referralAwardsBothSides`
  is on) — count only `:referrer` keys.

---

## 3. Decisions needed

- **D1. When does a therapist → therapist referral pay?** ✅ **DECIDED (2026-11-13):** on the
  referred user's **first completed, online-paid session** (cash and 100%-voucher sessions
  don't count). For a referred therapist, a session where *they* were the therapist; for a
  referred patient, a session they booked (with any therapist).
- **D2. Can a patient refer a therapist (and vice versa)?** Therapist→patient: yes (config
  already has a tier). Patient→therapist: *recommend no* for now.
- **D3. What are a therapist's referral earnings?** ✅ **DECIDED (2026-11-13): cash bonus
  credited to earnings** (Option 2), paid out through the existing payout flow. Patients
  keep earning points.
  - **Scope:** both therapist tiers pay cash — therapist→therapist Rs 1,000,
    therapist→patient Rs 500 (amounts stay in `points_config`).
  - **Trigger:** see D1.
  - **Hold:** 7 days, same as `PAYOUT_HOLD_DAYS`.
  - **Clawback:** reversed only while still on hold (refund/cancel of the triggering session,
    or referred therapist deactivated/rejected). Once released it stays — avoids negative
    balances.
  - **Caps:** same 5/month, 50 lifetime → max Rs 5,000/month per therapist.
  - **Still open:** tax deduction on referral income (check with accountant — may affect
    whether bonus shares a payout with session earnings); admin bonus report (assumed yes,
    see D-d).

  **Design:**
  ```prisma
  model TherapistBonus {
    id             String    @id @default(cuid())
    therapistId    String
    therapist      Therapist @relation(fields: [therapistId], references: [id], onDelete: Restrict)
    amount         Decimal   @db.Decimal(12, 2)
    type           String    // REFERRAL (room for more later)
    status         String    @default("PENDING") // PENDING | RELEASED | REVERSED
    refType        String?   // SESSION
    refId          String?
    refereeId      String?   // the referred user
    reason         String?
    idempotencyKey String    @unique // "referral:{refereeId}:referrer"
    releaseAt      DateTime
    reversedAt     DateTime?
    createdAt      DateTime  @default(now())
    @@index([therapistId, status])
    @@index([refType, refId])
  }
  ```
  - `award_referral_for_session()` branches on referrer role: PATIENT → `PointTransaction`
    (unchanged); THERAPIST → `TherapistBonus` PENDING, `releaseAt = now + 7d`.
  - `compute_earnings()` adds bonuses with `status != REVERSED` and `releaseAt <= now` to
    `totalEarned`; unreleased ones go to `onHold`. Monthly chart gets a separate `bonus`
    figure. Payout requests unchanged.
  - `reverse_for_session()` also reverses PENDING bonuses for that session; admin
    deactivate/reject of a therapist reverses PENDING bonuses where they are the referee.
  - `/points/me/referrals` for a therapist reads state/amount from `TherapistBonus`
    (amount shown in Rs, not points).
  - Therapist earnings endpoint + `docs/earnings_payouts.md` show "Referral bonus" lines.
- **D4. Should the referee therapist get anything?** (e.g. reduced platform fee for first
  month). Default: no.
- **D5. Patient referral reward: points (250) or a voucher?** Currently points. Keep?
- **D6. Turn on expiry (C3)?** If yes, how many days?

---

## 4. Proposed implementation order

1. ✅ **Fix bugs A1–A5** + migration (`referralCode @unique`) + backfill script. *(small)*
2. ✅ **D1/D3 therapist cash bonus** — `TherapistBonus` model + migration, award on first
   online-paid completed session, wire into `compute_earnings()`, reversal hooks. *(medium)*
3. ✅ **B1–B4** referral endpoints for both roles. *(small)*
4. **C1, C4, C5** catalog roles, config-driven earn rules, voucher history. *(small)*
5. **Admin D-a … D-e.** *(medium)*
6. **E1–E3 anti-abuse**, **C3 expiry** if approved. *(small–medium)*

Each step: service + router + model + `app/__init__.py` exports + tests (mocked, per
`test/conftest.py`) + update `docs/` and `AGENTS.md`.

### Done in steps 1–2 (beyond the list above)

- B2/B3 partly: `/points/me/referrals` now returns `role` per referral, `rewardType`,
  `awards` per referee role, and therapist states/amounts from `TherapistBonus`.
- Auto-closed visits (sweep for sessions left running) now pay referrals too — they
  were silently skipped before.
- New notification `REFERRAL_BONUS_EARNED`; therapist `REFERRAL_JOINED` copy now says
  "bonus" instead of "points".
- Migrations: `20261113000000_referral_code_unique`, `20261113010000_therapist_bonus`.
  Run `scripts/seed-referral-codes.py` after deploying to backfill codes.

### Done in step 3

- `GET /referrals/validate/{code}?role=` (public, 20/min) — B1. Uses path
  `/referrals/...` (new `referrals_router`), not `/points/...`.
- Codes of non-APPROVED accounts (suspended, or therapist awaiting approval) are
  no longer accepted at signup.
- States `APPLIED` / `INACTIVE` added (B2). `CAPPED` was **not** added: telling
  "capped" apart from "not yet qualified" needs a record of the refusal; revisit
  with admin reporting (D-a) if wanted.
- `shareMessage` from config (B4).
- Fixed: `PUT /points/admin/config` silently dropped the referral tier keys and
  `refereeDiscountNpr` (missing from `PointsConfig`) — admin could not change them.

### Clients (web + mobile)

- API: `refereeDiscount` on `/points/me/referrals`; `expiryDays: null` can now
  switch expiry off; the rewards catalogue refuses duplicate ids, percentages
  outside 1–100 and zero amounts.
- Web admin `/admin/rewards`: every referral amount, cap, points rule, invite
  text and the rewards catalogue are editable (no deploy).
- Web + mobile signup: optional code field with the live check; therapist signup
  now sends the code (it never did).
- Web `/therapist/referrals` and mobile Refer & earn (both roles): live rates,
  share (mobile opens WhatsApp/SMS), referred people with states and amounts;
  earnings show `bonusEarned`. Mobile also clears points/referral data on
  account switch (it leaked across accounts).

### Change: therapists earn points, not cash (2026-11-13)

Replaces D3 option 2 (cash bonus). Decided with the product owner:

- Every referral pays points. Therapist → therapist: on the referee's
  verification (held `holdDays`). Any referrer → patient: on the referee's
  confirmed booking, held until one of their visits completes; cancelled
  booking → taken back and moved to the next booking.
- Therapists redeem points into earnings at admin-set fixed levels
  (`therapistRedemptionLevels`, default 100→Rs 10, 500→Rs 50, 1000→Rs 100);
  the rupees are a released `TherapistBonus` (`REDEMPTION`), withdrawn by payout.
- Removed: `referral_bonus.py` (cash award), `REFERRAL_BONUS_EARNED`,
  `referralAwardsBothSides`.
- Fixed on the way: reversing an award took the points off twice (REVERSED plus
  a negative adjustment).

## 5. Out of scope (unless asked)

- Campaign/segment engine for promos (admin bulk grant covers it).
- Multi-level referrals (referrer of the referrer).
- Shop vouchers (shop has no real checkout yet).
