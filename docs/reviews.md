# Reviews

A patient rates a completed visit once. The rules live in
`app/services/review_rules.py` as pure functions; the routes, the session lists
and the rating push all call them, so they cannot disagree.

## Rules

| Rule | Value | Setting |
|---|---|---|
| Reviews per session | one (unique `Review.sessionId`) | |
| Rating window | 14 days from the visit's end (`Session.endedAt`), or from the session date when it has no end time. The deadline itself is still inside the window. | `REVIEW_RATING_WINDOW_DAYS` |
| Edit window | 48 hours from `Review.createdAt`. Editing never extends it. | `REVIEW_EDIT_WINDOW_HOURS` |
| Tags | `ON_TIME`, `FRIENDLY_RESPECTFUL`, `HELPED_MY_PAIN`, `CLEAR_EXPLANATION`, `PROFESSIONAL`; any subset, no duplicates, the same for every star value. Unknown or repeated keys are a 422. | |
| Reviewer name | `showName` false: `Verified patient`. True: first name plus last initial (`Sita K.`), or the first name when the account has one word. | |

A patient can review a session when its status is `COMPLETED`, it has no review
and now is not past `rateUntil`. Moderation, reporting a review and therapist
replies do not exist.

The therapist's `rating` (one decimal, halves rounded up) and `reviews` count are
recomputed from the review rows after every create and edit.

## Session review state

Every session a patient reads from `GET /sessions` and `GET /sessions/{id}` has:

* `reviewState`: `NONE` (not completed; also what a therapist or admin sees),
  `RATABLE`, `RATED` or `CLOSED` (completed, never rated, window over).
* `rateUntil`: ISO instant or null (null for `NONE`).
* `myReview`: `{id, rating, editableUntil, canEdit}` or null.

The reviews of a whole page of sessions are read with one query.

## Endpoints (`/api/v1`)

| Method and path | Who | Notes |
|---|---|---|
| `GET /reviews/to-rate` | patient | One row per ratable session, newest first: `sessionId, therapistId, therapistName, therapistPhoto, sessionDate, sessionType, rateUntil`. `limit` (0 = all). |
| `GET /reviews/therapists-to-rate` | patient | Alias of the above for released apps (marked deprecated). It now returns a row per session, not per therapist. |
| `POST /reviews` | patient | `{sessionId, rating 1-5, comment? <= 2000, tags?, showName?}` -> `201`. 404 not the caller's session; 400 `Only a completed session can be reviewed` or `The rating window for this session has closed`; 409 `This session has already been reviewed` (also when two requests race on the unique key); 422. |
| `PUT /reviews/{id}` | patient (owner) | Partial `{rating?, comment?, tags?, showName?}`; sets `editedAt`. `comment: null` clears the comment; `rating`, `tags` and `showName` cannot be null; an empty body is a 422. 404 not the caller's review; 400 `The edit window for this review has closed`. |
| `GET /reviews` | patient | The patient's own reviews, `{reviews, total}`. |
| `GET /therapists/{id}/reviews` | as `GET /therapists/{id}` | `sort=newest\|highest\|lowest`, `limit` (default 10, max 50), `cursor`. Returns `{summary, items, nextCursor}`. |
| `GET /therapists/me/reviews` | therapist | The same page plus the legacy `reviews`, `total`, `averageRating` (read by released apps). `limit` keeps its old default 20 and cap 100, and `skip` still works. |

`ReviewOut` (`POST`, `PUT`, `GET /reviews`): `id, sessionId, patientId, therapistId,
therapistName, rating, comment, tags, showName, createdAt, editedAt,
editableUntil, canEdit`. `patientId` is not in the contract; it stays because
released apps read it.

### Review page

`summary` is `{average, count, distribution: {"5".."1"}, topTags: [{tag, count}]}`:
average to one decimal, all five distribution keys always present, the four most
counted tags (equal counts keep the order of the tag list above). `items` are
`{id, rating, comment, tags, displayName, verifiedVisit: true, createdAt}`; a
reviewer's id, full name and photo are never in the public page.

Sorting `highest` and `lowest` break ties on `createdAt` descending and then `id`,
so a page boundary never splits equal rows. `nextCursor` is opaque (it carries
the sort and the id of the last row); pass it back with the same `sort`. A cursor
for another sort, or garbage, is a 400 `Invalid cursor`. Prisma resumes after the
cursor row under the same ordering.

Query cost: two reads however long the page. The summary is one `find_many` of
every review of the therapist, counted in Python by `summarize_reviews`; the page
is a second `find_many` with the reviewers loaded through `include`. No per-row
queries.

## Push

When a visit completes the patient gets `SESSION_RATE_REQUEST` if the session is
`RATABLE`, else the plain `SESSION_COMPLETED`. `refType` `SESSION`, `refId` the
session id. See [push_notifications.md](push_notifications.md).

## Known limits

* The summary reads every review of a therapist on each request. Fine for the
  review counts a therapist has today; past a few thousand reviews move it to a
  SQL aggregate (`group by rating`, `unnest(tags)`).
* The edit and rating windows are computed on the fly from timestamps; changing
  the settings moves every deadline, past ones included.
* A review is removed with its session or its patient (cascade). The therapist's
  aggregates are recomputed on create, edit and the session-delete route, not on
  a patient account deletion.
* `Therapist.rating` values stored before this change were rounded half-to-even
  (4.25 stored as 4.2); they correct themselves on that therapist's next review
  or edit.
* Two reviews written at the same instant can leave `Therapist.rating` and
  `.reviews` stale until the next review or edit: the recompute reads every
  review and then writes, outside a transaction.
* Migration `20261110000000_review_tags` declares `tags TEXT[] NOT NULL`; a
  review once claimed Prisma expects it nullable, but `prisma migrate diff`
  against a real Postgres after `migrate deploy` is empty, so it is left as is.
