-- Email OTP hardening.
--
-- "code" now holds an HMAC-SHA256 hash keyed with SECRET_KEY over salt + code,
-- and "salt" is the per-row random salt. A row without a salt is never valid,
-- so codes already in flight at deploy time (plaintext, valid for a few
-- minutes) stop working and users simply request a new one.
--
-- "verifiedAt" is set only when a code is successfully verified. "used" alone
-- (superseded by a newer code, or consumed) no longer authorises a signup or a
-- password reset.
ALTER TABLE "EmailVerification" ADD COLUMN "salt" TEXT,
ADD COLUMN "verifiedAt" TIMESTAMP(3);
