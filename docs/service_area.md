# Service area: base location and radius

A therapist saves where they work from and how far they travel. The point decides which
patient requests count as inside their area; patients only ever see the area's name and the
radius.

## Data

`Therapist.latitude`, `longitude`, `serviceRadiusKm` (existing) and `baseLocationLabel`
(`"Pulchowk, Lalitpur"`, new, nullable). The label names the point; it is cleared when the
point is moved through the profile or admin routes without a new label.

## Endpoints (therapist, approved)

- `GET /api/v1/therapists/me/service-area` and `PUT` (same response). The PUT body has four
  required fields: `latitude`, `longitude` (inside the Nepal box), `serviceRadiusKm` (1-100),
  `baseLocationLabel` (1-80 characters after trimming and collapsing whitespace). One update
  statement writes all four.
  Response: `baseLocation {label, latitude, longitude} | null`, `serviceRadiusKm`, `areas
  [{name, city, distanceKm, latitude, longitude}]` nearest first (the place's own centre, for a
  map dot), `areasCovered` (always `len(areas)`).
  `areas` are the bundled places within the radius, minus the place the point sits on
  (within 100 m). A place is in when its distance as shown (one decimal) is within the radius,
  so a client can narrow a wider list to a smaller radius and get the server's list for it.
  A point without a radius is listed with the default radius (25 km).
- `GET /api/v1/places/in-range?lat=&lng=&radiusKm=` (any signed-in user, all three required,
  radius 1-100): `{areas, areasCovered}`, the same list for a point that is not saved yet. The
  app asks once per base point and filters on the device while the slider moves.
- `GET /api/v1/places/search?q=&lat=&lng=&limit=` (any signed-in user, limit 1-20, default 8):
  `{items: [{name, city, latitude, longitude, distanceKm|null}]}`. Empty `q` lists the nearest
  places to `lat`/`lng`, or a fixed set of well-known ones.
- Pending or rejected therapists get the usual 403 on all three.

The profile payloads (`GET /therapists/me/profile`) carry `baseLocationLabel`.
`TherapistProfileUpdate` / `TherapistUpdate` accept `latitude` and `longitude` only together.

## Places

`app/data/places_valley.json` (about 100 Kathmandu Valley neighbourhoods: name, city, lat, lng),
read by `app/services/places.py`. The coordinates are approximate neighbourhood centres and
want a local review. Add a place by adding a row.

## Coverage rule

`service_area_check.coverage_decision` is the one rule behind booking, the therapist list's
`covers` and the coverage map. An admin link always covers. A therapist who saved a base point
and a radius, judged against a pinned patient point, is covered by distance alone. Everyone
else (no radius, no point, or no pinned patient point) keeps the any-signal rule: distance,
or the same region / city name. Out of area stays a soft flag (`OUTSIDE_SERVICE_AREA`,
`allowOutsideArea`).

## Privacy

Public therapist responses (`GET /therapists`, `GET /therapists/{id}`, clinic therapist lists,
`PUT /therapists/{id}`) have no `latitude`/`longitude`; they carry `serviceRadiusKm` and
`baseLocationLabel`. `distanceKm` on the list and on the coverage map is rounded to 0.5 km.
The owner's `GET /therapists/me`, `GET /therapists/me/profile`, the service-area routes and
the admin API keep the point.
