import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prisma import Json, Prisma

KNEE = {
    "name": "Knee Replacement Therapy",
    "specialties": ["Post-operative", "Sports & post-surgery", "Musculoskeletal"],
    "tag": "Post-surgery · Home visits",
    "icon": "Activity",
    "price": 6000,
    "cadence": "from 1 week · 4 sessions",
    "blurb": "Guided recovery with a licensed physiotherapist at your home.",
    "points": [
        "Pain and swelling control",
        "Stair practice and balance work",
        "Home exercise plan",
    ],
    "sortOrder": 0,
    "durationOptions": [
        {"weeks": 1, "sessions": 4, "sessionsPerWeek": 4, "price": 6000},
        {"weeks": 2, "sessions": 8, "sessionsPerWeek": 4, "price": 11000},
        {"weeks": 3, "sessions": 12, "sessionsPerWeek": 4, "price": 15500},
    ],
    "weeklyPlan": [
        {
            "title": "Week 1 · Protect & mobilise",
            "description": "Pain and swelling control, gentle knee bending exercises, assisted walking with support.",
        },
        {
            "title": "Week 2 · Strengthen",
            "description": "Thigh and hip strengthening, stair practice, balance work and a home exercise plan.",
        },
        {
            "title": "Week 3 · Return to routine",
            "description": "Longer walks, independent stairs, and a plan for keeping your strength.",
        },
    ],
}


def durations_for(price: int) -> list[dict]:
    """Three durations for a package priced per month of 12 or so sessions."""
    per_visit = round(price / 8, -2)
    return [
        {"weeks": 1, "sessions": 3, "sessionsPerWeek": 3, "price": int(per_visit * 3)},
        {"weeks": 2, "sessions": 6, "sessionsPerWeek": 3, "price": int(per_visit * 6 * 0.95)},
        {"weeks": 4, "sessions": 12, "sessionsPerWeek": 3, "price": int(per_visit * 12 * 0.9)},
    ]


def plan_for(item: dict) -> list[dict]:
    return [
        {"title": f"Stage {i} · Focus", "description": point}
        for i, point in enumerate(item["points"], start=1)
    ]

SEED_DATA = [
    {
        "name": "Stroke & Neuro Recovery",
        "specialties": ["Neurological", "Geriatric & neuro"],
        "tag": "Most requested from abroad",
        "icon": "Brain",
        "price": 24000,
        "cadence": "per month \u00b7 12 sessions",
        "blurb": "Structured neuro-rehab for stroke, Parkinson's and spinal cord recovery at home.",
        "points": [
            "Gait, balance and speech-support coordination",
            "Weekly progress report shared with family abroad",
            "Same therapist for the whole plan",
        ],
        "featured": True,
        "sortOrder": 1,
    },
    {
        "name": "Sports Injury Comeback",
        "specialties": ["Sports & post-surgery", "Musculoskeletal"],
        "tag": "Return to play",
        "icon": "Activity",
        "price": 16000,
        "cadence": "per month \u00b7 8 sessions",
        "blurb": "ACL, rotator cuff, ankle and hamstring rehab with a graded return-to-sport plan.",
        "points": [
            "Strength and mobility testing at week 1 and 4",
            "Home exercise plan in the app",
            "Sports physio with clinic experience",
        ],
        "featured": False,
        "sortOrder": 2,
    },
    {
        "name": "Elderly Mobility & Fall Prevention",
        "specialties": ["Geriatric & neuro", "General"],
        "tag": "For parents at home",
        "icon": "HeartHandshake",
        "price": 19000,
        "cadence": "per month \u00b7 10 sessions",
        "blurb": "Keep aging parents walking safely \u2014 strength, balance and home-safety guidance.",
        "points": [
            "Home hazard check on the first visit",
            "Family video call after every 3rd session",
            "Caregiver training included",
        ],
        "featured": False,
        "sortOrder": 3,
    },
]


async def main():
    db = Prisma(auto_register=True)
    await db.connect()

    for item in [KNEE, *SEED_DATA]:
        options = item.get("durationOptions") or durations_for(item["price"])
        plan = item.get("weeklyPlan") or plan_for(item)
        existing = await db.package.find_first(where={"name": item["name"]})
        if existing:
            # Older rows predate durations; without them they cannot be bought.
            # Older rows predate specialties; without them every therapist is offered.
            if not getattr(existing, "specialties", None):
                await db.package.update(
                    where={"id": existing.id}, data={"specialties": item["specialties"]}
                )
                print(f"UPDATED {item['name']} -- added specialties")
            if not existing.durationOptions:
                await db.package.update(
                    where={"id": existing.id},
                    data={"durationOptions": Json(options), "weeklyPlan": Json(plan)},
                )
                print(f"UPDATED {item['name']} -- added durations")
            else:
                print(f"SKIP  {item['name']} -- already exists (id={existing.id})")
            continue

        row = {**item, "durationOptions": Json(options), "weeklyPlan": Json(plan)}
        created = await db.package.create(data=row)
        print(f"CREATED {created.name} -- id={created.id}, price={created.price}")

    await db.disconnect()
    print("\nPackages seeded.")


if __name__ == "__main__":
    asyncio.run(main())
