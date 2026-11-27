"""Database access: a PostgreSQL document store (see ``pgstore``)."""

import asyncio
import logging

from app.core.config import settings
from app.core.pgstore import DuplicateKeyError, PgClient  # noqa: F401  (re-exported)

logger = logging.getLogger("hotel.database")

# The active client. Tests assign an in-memory stand-in here to skip the connection.
_client: PgClient | None = None


def _new_client() -> PgClient:
    return PgClient(settings.DATABASE_URL, max_size=settings.DB_POOL_MAX)


async def connect_to_db() -> None:
    global _client
    if _client is None:
        _client = _new_client()
    # Connects, creates the tables if needed and proves the database answers.
    await _client.ping()
    logger.info("Connected to PostgreSQL")


async def close_db() -> None:
    global _client
    if _client is not None:
        await _client.close()
        _client = None


def get_database():
    """The database handle. The pool opens itself on first query, so a cold
    serverless start works even if the startup hook did not run."""
    global _client
    if _client is None:
        _client = _new_client()
    return _client[settings.DATABASE_NAME]


async def ensure_indexes() -> None:
    """Indexes required by the modules implemented so far.

    They are independent, so they are created concurrently: on a cold start that
    is one round trip of latency instead of about thirty in a row.
    """
    db = get_database()
    await asyncio.gather(
        db.users.create_index("email", unique=True),
        db.users.create_index([("role", 1), ("isActive", 1)]),

        db.categories.create_index("name", unique=True),
        db.categories.create_index("displayOrder"),

        db.products.create_index("name"),
        db.products.create_index([("categoryId", 1), ("isAvailable", 1)]),

        db.tables.create_index("tableNumber", unique=True),
        db.tables.create_index("status"),

        db.orders.create_index("orderNumber", unique=True),
        db.orders.create_index("invoiceNumber", unique=True),
        db.orders.create_index([("tableId", 1), ("orderStatus", 1)]),
        db.orders.create_index([("waiterId", 1), ("createdAt", -1)]),
        db.orders.create_index("createdAt"),
        # Open-orders lists, the kitchen board and table reconciliation all filter
        # on status and sort by time; without this each poll scans every order.
        db.orders.create_index([("orderStatus", 1), ("createdAt", -1)]),

        db.payments.create_index("orderId"),
        db.payments.create_index([("paidAt", -1)]),
        db.payments.create_index([("method", 1), ("isVoided", 1)]),
        # Sparse, so the many payments taken without a key do not collide on null.
        # This is what actually stops two simultaneous taps both inserting.
        db.payments.create_index("clientRequestId", unique=True, sparse=True),

        db.tips.create_index("orderId"),
        db.tips.create_index([("waiterId", 1), ("createdAt", -1)]),
        db.tips.create_index([("createdAt", -1)]),

        db.auditLogs.create_index([("createdAt", -1)]),
        db.auditLogs.create_index([("entityType", 1), ("entityId", 1)]),
        db.auditLogs.create_index("action"),

        db.notifications.create_index([("recipientUserId", 1), ("createdAt", -1)]),
        db.notifications.create_index([("recipientUserId", 1), ("isRead", 1)]),
    )
