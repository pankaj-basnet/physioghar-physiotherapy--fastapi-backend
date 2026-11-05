-- Accounts created through Google Sign-In get a random password nobody knows,
-- so "change password" (which demands the current one) is unusable for them.
-- hasPassword=false lets such a user set a first password while signed in.
--
-- Every existing account defaults to true: they signed up with a password, or
-- were issued an emailed temporary one.
ALTER TABLE "User" ADD COLUMN "hasPassword" BOOLEAN NOT NULL DEFAULT true;
