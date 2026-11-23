# Therapist bio and portfolio (SCRUM-150)

Code: `app/services/portfolio_rules.py` (lists, limits, content rules, file rules),
`app/services/portfolio.py` (database work), `app/routers/therapist_portfolio.py`
(routes), `app/models/portfolio.py` (shapes). Tests: `test/test_portfolio_rules.py`,
`test/test_therapist_bio_profile.py`, `test/test_therapist_portfolio.py`.
Migration `20261123130000_therapist_portfolio` (hand written; apply it with
`prisma migrate deploy`).

Errors on these routes carry `detail: {message, code, field?}`; the apps translate
`code`. Field-shape errors (`experience` out of range) are the usual 422 with
`errors: [{field, message}]`.

## Bio fields: `PUT /therapists/me/profile`

| Field | Rule |
|---|---|
| `headline` | at most 80 characters; no phone number, email or link; `""` clears it |
| `bio` | at most 500 characters and no contact details, **checked only when the bio changes** (an older, longer bio does not block other edits) |
| `specialties` | 1 to 5, from the list below; a value the therapist already has may stay. `specialty` is set to the first, `User.specialty` follows |
| `languages` | at least one code of `ne`, `en`, `hi` |
| `experience` | 0 to 60 |

A client that sends only `specialty` (web, older apps) still works: `specialties`
becomes `[specialty]`. Packages and the listing filter keep matching on
`specialty`, so only the **first** specialty decides which packages a therapist
can deliver.

Specialty keys (stored as the English text): `Sports & post-surgery`, `Neuro`,
`Pediatric`, `Orthopaedic`, `Elderly care`. Older values (`Geriatric`,
`Musculoskeletal`, ...) are kept as they are by the migration and stay selectable
for the therapist who has them.

A verified therapist who changes their `name` raises an admin notification (the
licence and ID carry a legal name).

`GET /therapists/me/profile` adds `headline`, `specialties`, `languages`,
`certifications`, `workPhotos`, `workPhotoConsent`, `documentSlots`, `limits`;
each of `documents` gains `slot` and `uploadedAt`.
`GET /therapists/me/portfolio/options` lists specialties (`key`, `label`,
`labelNe`), languages, document slots and the limits.

## Documents

Slots: `NMC_LICENSE`, `CITIZENSHIP_ID`, `EDUCATION_CERT` (required) and
`EXPERIENCE_CERT` (optional). Required means shown as required: a therapist
approved before the slots existed is not blocked, and the signup gate is
unchanged.

`POST /therapists/me/documents/{slot}` (multipart `file`; JPG, PNG or PDF, 5 MB)
adds a `Verification` row with `Pending review` and returns
`{document, reviewEtaHours: 48}`. It never changes the account's status. A
verified file of the slot stays the valid one (`documentSlots[].activeDocument`)
until the new one is verified; files of the slot that were never verified
(waiting, rejected) are taken over at once (`supersededAt`). Verifying a document
takes over the earlier files of its slot. The file of a superseded document is
deleted 30 days later (a sweep run on each upload; the row keeps its history).
The admin queue hides superseded rows.

A verdict on a document of an approved therapist only sends them
`DOCUMENT_VERIFIED` / `DOCUMENT_REJECTED`. See `therapist_verification_access.md`
for the file-access rule.

## Certifications

`POST /therapists/me/certifications` (multipart: `title`, `issuer`, `year?`,
`showOnPublicProfile` default true, `file?`), `PUT .../{id}` (what is sent changes;
`clearYear=true` removes the year; a different title, issuer, year or file puts it
back in review), `DELETE .../{id}`. Title and issuer: 1 to 120 characters, no
contact details; year 1950 to this year; at most 20; the same title, issuer and
year twice is 409. Files follow the 5 MB JPG/PNG/PDF rule and are readable only by
the owner and admins. Patients see title, issuer, year and `verified`
(`status == Verified`) of those with `showOnPublicProfile`, never the file.

Admin: `GET /admin/therapists/{id}/portfolio`,
`PUT /admin/therapists/{id}/certifications/{certId}` (`{status: Verified | Rejected |
Pending review, note?}`).

## Work photos

`POST /therapists/me/work-photos` (multipart `file` JPG or PNG, 5 MB; `consent`):
re-encoded to a 1024 px JPEG and a 256 px thumbnail (EXIF and GPS are dropped),
stored as `work-<token>.jpg` and `work-thumb-<token>.jpg`, live at once. At most 6
(409 `WORK_PHOTO_LIMIT`; counted under a row lock). `consent=true` (no patient shown
without their consent) is required with the first photo and remembered
(`Therapist.workPhotoConsentAt`). `DELETE /therapists/me/work-photos/{id}`.
Admins remove one with `DELETE /admin/therapists/{id}/work-photos/{photoId}`.
Work photos never become the avatar and are public to any signed-in user like the
profile photo.

## Public profile

`GET /therapists/{id}` adds `headline`, `specialties`, `languages`, `verified`
(account approved), `certifications` and `workPhotos`. Listings carry `headline`,
`specialties` and `languages` but leave `verified` null and the other two empty.
