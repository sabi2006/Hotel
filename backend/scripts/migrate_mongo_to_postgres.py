"""One-off copy of the old MongoDB data into PostgreSQL.

    pip install pymongo            # only needed for this script
    python scripts/migrate_mongo_to_postgres.py \
        --mongo-uri mongodb://localhost:27017 --mongo-db hotel_billing \
        --database-url "postgresql://user:pass@host/db?sslmode=require"

``--database-url`` defaults to DATABASE_URL from backend/.env. Existing rows with
the same id are left alone unless you pass ``--replace``; ``--clean`` empties the
target first. A freshly started backend creates a default admin, so use ``--clean``
on a new database.
Delete this script (and uninstall pymongo) once the move is done.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


from app.core import database  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.pgstore import COLLECTIONS, PgClient, encode, encode_datetime  # noqa: E402


def convert(value):
    from datetime import datetime

    from bson import ObjectId as BsonObjectId
    from bson.decimal128 import Decimal128

    if isinstance(value, BsonObjectId):
        return str(value)
    if isinstance(value, Decimal128):
        return float(value.to_decimal())
    if isinstance(value, datetime):
        return encode_datetime(value)
    if isinstance(value, dict):
        return {str(k): convert(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [convert(v) for v in value]
    return encode(value)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--mongo-uri", default="mongodb://localhost:27017")
    parser.add_argument("--mongo-db", default="hotel_billing")
    parser.add_argument("--database-url", default=settings.DATABASE_URL)
    parser.add_argument("--replace", action="store_true", help="overwrite rows that already exist")
    parser.add_argument(
        "--clean",
        action="store_true",
        help="empty the target tables first (removes the auto-created default admin)",
    )
    args = parser.parse_args()

    from pymongo import MongoClient

    source = MongoClient(args.mongo_uri, serverSelectionTimeoutMS=8000)[args.mongo_db]
    names = [n for n in source.list_collection_names() if not n.startswith("system.")]
    unknown = sorted(set(names) - set(COLLECTIONS))
    if unknown:
        print(f"Skipping collections the app does not use: {', '.join(unknown)}")
    names = [n for n in names if n in COLLECTIONS]

    client = PgClient(args.database_url)
    database._client = client
    await client.ping()

    if args.clean:
        for name in COLLECTIONS:
            await client.execute(f'TRUNCATE "{name}"', [])

    conflict = "DO UPDATE SET doc = EXCLUDED.doc" if args.replace else "DO NOTHING"
    for name in sorted(names):
        copied = 0
        for document in source[name].find():
            row_id = str(document.pop("_id"))
            copied += await client.execute(
                f'INSERT INTO "{name}" (id, doc) VALUES (%s, %s::jsonb) ON CONFLICT (id) {conflict}',
                [row_id, convert(document)],
            )
        print(f"{name:15} {source[name].count_documents({}):5} in MongoDB, {copied:5} written")

    await database.ensure_indexes()
    print("Indexes created.")
    await client.close()


if __name__ == "__main__":
    asyncio.run(main())
