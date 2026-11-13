from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.payouts import load_earnings

NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)


def _db(sessions):
    return SimpleNamespace(
        session=SimpleNamespace(find_many=AsyncMock(return_value=sessions)),
        payment=SimpleNamespace(find_many=AsyncMock(return_value=[])),
        payoutrequest=SimpleNamespace(find_many=AsyncMock(return_value=[])),
        therapistbonus=SimpleNamespace(find_many=AsyncMock(return_value=[])),
    )


def _visit(sid, package=None):
    return SimpleNamespace(
        id=sid, fee=1500.0, status="COMPLETED", endedAt=NOW, date=NOW, packagePurchaseId=package
    )


async def test_payments_are_looked_up_by_session_and_by_package_purchase():
    db = _db([_visit("v1"), _visit("v2", package="pk1"), _visit("v3", package="pk1")])

    await load_earnings(db, "t1", NOW)

    where = db.payment.find_many.await_args.kwargs["where"]
    assert {"sessionId": {"in": ["v1", "v2", "v3"]}} in where["OR"]
    assert {"packagePurchaseId": {"in": ["pk1"]}} in where["OR"]
    assert "status" in where


async def test_without_package_visits_only_the_session_lookup_is_made():
    db = _db([_visit("v1")])

    await load_earnings(db, "t1", NOW)

    where = db.payment.find_many.await_args.kwargs["where"]
    assert where["OR"] == [{"sessionId": {"in": ["v1"]}}]


async def test_no_sessions_means_no_payment_query():
    db = _db([])

    await load_earnings(db, "t1", NOW)

    db.payment.find_many.assert_not_awaited()
