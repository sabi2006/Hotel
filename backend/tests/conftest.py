import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import database  # noqa: E402
from tests.fake_store import FakeClient  # noqa: E402


def _new_test_client():
    """In-memory by default. With TEST_DATABASE_URL set, the same tests run against a
    real PostgreSQL database (its tables are emptied before every test)."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return FakeClient()

    import asyncio

    from app.core.pgstore import COLLECTIONS, PgClient

    async def reset() -> None:
        admin = PgClient(url)
        await admin.ping()  # creates the tables
        for name in COLLECTIONS:
            await admin.execute(f'TRUNCATE "{name}"', [])
        await admin.close()

    asyncio.run(reset())
    return PgClient(url)


@pytest.fixture()
def client():
    """App wired to a test database.

    Setting the module-level client short-circuits the connection step, so the
    real production code paths run unmodified against the stand-in (or Postgres).
    """
    database._client = _new_test_client()
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
    database._client = None


@pytest.fixture()
def fake_db(client):
    """Direct access to the in-memory collections.

    Lets a test set up state that a later phase would create - for example
    occupying a table before orders exist.
    """
    return database._client["ignored"]


@pytest.fixture()
def edit_doc(client):
    """Change one document of a collection (the one matching ``where``) from inside a test.

    Lets a test stand in for a later phase (seat a party, mark an item ready)
    without caring whether the database is the in-memory fake or PostgreSQL.
    """

    def edit(collection: str, mutate, where: dict | None = None) -> None:
        db = database._client["ignored"]

        async def run() -> None:
            document = await db[collection].find_one(where or {})
            mutate(document)
            await db[collection].replace_one({"_id": document["_id"]}, document)

        client.portal.call(run)

    return edit
