"""The SQL the Postgres store generates must parse and bind correctly.

No database is needed: every statement is captured, its ``%s`` placeholders are
renumbered the way the driver sends them, and the text is parsed by the real
Postgres grammar (pglast). A live-database run is available too: set
TEST_DATABASE_URL and the whole suite uses Postgres instead of the in-memory fake.
"""

import asyncio
import re
from datetime import datetime, timezone

import pytest

pglast = pytest.importorskip("pglast")

from app.core.ids import ObjectId  # noqa: E402
from app.core.pgstore import PgClient, decode, encode  # noqa: E402


class Recorder(PgClient):
    def __init__(self):
        super().__init__("postgresql://unused")
        self.statements: list[tuple[str, list]] = []

    async def fetch(self, sql, params):
        self.statements.append((sql, params))
        return [(0,)] if "count(*)" in sql else []

    async def execute(self, sql, params):
        self.statements.append((sql, params))
        return 0


def _check(sql: str, params: list) -> None:
    assert sql.count("%s") == len(params), (sql, params)
    counter = iter(range(1, 1000))
    numbered = re.sub(r"%s", lambda _m: f"${next(counter)}", sql)
    pglast.parse_sql(numbered)  # raises on any syntax error


def _run(coro_factory):
    client = Recorder()
    asyncio.run(coro_factory(client[""]))
    assert client.statements
    for sql, params in client.statements:
        _check(sql, params)
    return client.statements


NOW = datetime(2026, 1, 31, 10, 0, tzinfo=timezone.utc)
OID = ObjectId()


def test_every_query_shape_the_app_uses_parses():
    async def go(db):
        await db.orders.find({"orderStatus": {"$in": ["NEW", "READY"]}, "items.sentToKitchenAt": {"$ne": None}}).sort("createdAt", 1).to_list()
        await db.orders.find({"$or": [{"_id": OID}, {"orderNumber": "A1"}], "createdAt": {"$gte": NOW, "$lte": NOW}}).sort("createdAt", -1).skip(20).limit(10).to_list()
        await db.products.find({"name": {"$regex": r"bi\ ry", "$options": "i"}, "isAvailable": True}).to_list()
        await db.products.find({"image": {"$exists": True, "$ne": None}}).to_list()
        await db.tables.find({"_id": {"$nin": [OID, OID]}, "status": "OCCUPIED"}).to_list()
        await db.tables.find({"_id": {"$in": []}}).to_list()
        await db.users.find_one({"email": "a@b.c"})
        await db.orders.count_documents({"waiterId": OID})
        await db.orders.count_documents({})
        await db.payments.insert_one({"orderId": OID, "paidAt": NOW, "amount": 12.5, "isVoided": False})
        await db.tables.update_one({"_id": OID}, {"$set": {"status": "FREE", "activeOrderId": None, "updatedAt": NOW}})
        await db.tables.update_one({"_id": OID, "activeOrderId": OID}, {"$set": {"status": "FREE"}})
        await db.tables.update_one({"$or": [{"_id": OID}, {"tableNumber": "T1"}]}, {"$set": {"status": "FREE"}})
        await db.tables.update_many({"status": "OCCUPIED"}, {"$set": {"status": "FREE"}})
        await db.notifications.update_many({"recipientUserId": OID, "isRead": False}, {"$set": {"isRead": True}})
        await db.users.find_one_and_update({"_id": OID}, {"$set": {"name": "x"}}, return_document=True)
        await db.counters.find_one_and_update({"_id": "orderNumber"}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
        await db.orders.replace_one({"_id": OID}, {"_id": OID, "items": [{"itemId": OID, "sentToKitchenAt": NOW}]})
        await db.categories.delete_one({"_id": OID})
        await db.users.create_index("email", unique=True)
        await db.payments.create_index("clientRequestId", unique=True, sparse=True)
        await db.orders.create_index([("waiterId", 1), ("createdAt", -1)])

    statements = _run(go)
    assert len(statements) >= 20


def test_update_parameters_are_numbered_before_the_filter():
    async def go(db):
        await db.tables.update_one({"$or": [{"_id": OID}]}, {"$set": {"status": "FREE"}})

    (sql, params), = _run(go)
    assert sql.index("SET") < sql.index("WHERE")
    assert len(params) == 3  # SET document, subquery filter, re-check filter


def test_values_round_trip_through_storage_format():
    stored = encode({"at": NOW, "ids": [OID], "n": 3, "none": None, "nested": {"d": NOW}})
    assert stored["at"] == "2026-01-31T10:00:00.000000Z"
    assert stored["ids"] == [str(OID)]
    back = decode(stored)
    assert back["at"] == NOW and back["nested"]["d"] == NOW
    assert back["ids"] == [str(OID)] and back["none"] is None


def test_naive_datetimes_are_treated_as_utc():
    assert encode(datetime(2026, 1, 31, 10, 0)) == "2026-01-31T10:00:00.000000Z"


def test_ids_are_validated():
    from app.core.ids import InvalidId

    assert ObjectId(str(OID)) == OID
    with pytest.raises(InvalidId):
        ObjectId("not-an-id")
