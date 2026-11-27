"""PostgreSQL document store.

Each collection is one table, ``(id text primary key, doc jsonb)``. The class API
mirrors the small slice of the document-database driver the app uses (``find``,
``find_one``, ``insert_one``, ``update_one``, ``find_one_and_update`` ...), so the
routers and services keep their query style while the data lives in Postgres.

Supported filter operators: equality, ``$ne $in $nin $gt $gte $lt $lte $exists
$regex($options) $or $and``. Supported updates: ``$set`` and ``$inc``. A filter
key with one dot (``"items.sentToKitchenAt"``) matches inside an array of objects.

Storage format: datetimes are stored as fixed-width UTC ISO strings
(``2026-01-31T10:00:00.000000Z``) and revived on read, so range queries and
ordering are plain string/number comparisons. Ids are 24-char hex strings.
"""

from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable

import asyncpg

from app.core.ids import ObjectId

COLLECTIONS = (
    "auditLogs",
    "categories",
    "counters",
    "notifications",
    "orders",
    "payments",
    "products",
    "settings",
    "tables",
    "tips",
    "users",
)

_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_DATETIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")


class DuplicateKeyError(Exception):
    """A unique index would be violated."""


# --------------------------------------------------------------------------- #
# Encoding
# --------------------------------------------------------------------------- #
def encode_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def encode(value: Any) -> Any:
    """Python value -> JSON-safe value."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, datetime):
        return encode_datetime(value)
    if isinstance(value, Enum):
        return encode(value.value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, dict):
        return {str(k): encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [encode(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def decode(value: Any) -> Any:
    """JSON value -> Python value (datetime strings are revived)."""
    if isinstance(value, str):
        if len(value) == 27 and _DATETIME.match(value):
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, dict):
        return {k: decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [decode(v) for v in value]
    return value


def _row_to_doc(row_id: str, doc: dict) -> dict:
    result = decode(doc)
    result["_id"] = ObjectId(row_id) if ObjectId.is_valid(row_id) else row_id
    return result


def _split(document: dict) -> tuple[str | None, dict]:
    body = {k: v for k, v in document.items() if k != "_id"}
    raw_id = document.get("_id")
    return (None if raw_id is None else str(raw_id)), encode(body)


# --------------------------------------------------------------------------- #
# Filter -> SQL
# --------------------------------------------------------------------------- #
def _field(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"Unsupported field name: {name!r}")
    return name


def _json(value: Any) -> Any:
    """A jsonb parameter. The connection's jsonb codec serialises it."""
    return encode(value)


def _expr_eq(expr: str, value: Any, params: list) -> str:
    if value is None:
        return f"({expr} IS NULL OR {expr} = 'null'::jsonb)"
    params.append(_json(value))
    return f"{expr} = %s::jsonb"


def _expr_cond(expr: str, condition: Any, params: list, *, is_id: bool = False) -> str:
    """SQL for ``condition`` applied to the jsonb expression ``expr``."""
    if not (isinstance(condition, dict) and any(str(k).startswith("$") for k in condition)):
        if is_id:
            if condition is None:
                return "FALSE"
            params.append(str(condition))
            return "id = %s"
        return _expr_eq(expr, condition, params)

    parts: list[str] = []
    for op, operand in condition.items():
        if op == "$options":
            continue
        if op == "$eq":
            parts.append(_expr_cond(expr, operand, params, is_id=is_id))
        elif op == "$ne":
            parts.append(f"NOT ({_expr_cond(expr, operand, params, is_id=is_id)})")
        elif op in ("$in", "$nin"):
            values = list(operand)
            if not values:
                inner = "FALSE"
            elif is_id:
                params.append([str(v) for v in values])
                inner = "id = ANY(%s)"
            else:
                inner = "(" + " OR ".join(_expr_eq(expr, v, params) for v in values) + ")"
            parts.append(inner if op == "$in" else f"NOT ({inner})")
        elif op in ("$gt", "$gte", "$lt", "$lte"):
            symbol = {"$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<="}[op]
            if is_id:
                params.append(str(operand))
                parts.append(f"id {symbol} %s")
            else:
                params.append(_json(operand))
                parts.append(f"({expr} IS NOT NULL AND {expr} {symbol} %s::jsonb)")
        elif op == "$exists":
            if is_id:
                parts.append("TRUE" if operand else "FALSE")
            else:
                parts.append(f"{expr} IS NOT NULL" if operand else f"{expr} IS NULL")
        elif op == "$regex":
            flag = "~*" if "i" in str(condition.get("$options", "")) else "~"
            text_expr = "id" if is_id else f"({expr} #>> '{{}}')"
            params.append(str(operand))
            parts.append(f"{text_expr} {flag} %s")
        else:
            raise NotImplementedError(f"Unsupported query operator {op}")
    return "(" + " AND ".join(parts) + ")" if parts else "TRUE"


_NEGATED = {"$ne": "$eq", "$nin": "$in"}


def _dotted_cond(path: str, condition: Any, params: list) -> str:
    """``"items.field"`` over an array of objects, with document-database semantics.

    Positive conditions match when any element satisfies them. ``$ne``/``$nin``
    are the negation of the positive form. Matching ``null`` also matches a missing
    or non-array path.
    """
    outer, inner = (_field(p) for p in path.split("."))
    array = f"doc->'{outer}'"
    elements = (
        f"jsonb_array_elements(CASE WHEN jsonb_typeof({array}) = 'array' "
        f"THEN {array} ELSE '[]'::jsonb END)"
    )

    def positive(cond: Any) -> str:
        element_params: list = []
        sql = _expr_cond(f"e->'{inner}'", cond, element_params)
        params.extend(element_params)
        clause = f"EXISTS (SELECT 1 FROM {elements} AS e WHERE {sql})"
        if _matches_null(cond):
            clause = f"({clause} OR {array} IS NULL OR jsonb_typeof({array}) <> 'array')"
        return clause

    if isinstance(condition, dict) and any(str(k).startswith("$") for k in condition):
        parts = []
        for op, operand in condition.items():
            if op in _NEGATED:
                parts.append(f"NOT ({positive({_NEGATED[op]: operand})})")
            else:
                parts.append(positive({op: operand}))
        return "(" + " AND ".join(parts) + ")"
    return positive(condition)


def _matches_null(condition: Any) -> bool:
    if isinstance(condition, dict):
        return condition.get("$eq", "x") is None or (
            "$in" in condition and any(v is None for v in condition["$in"])
        )
    return condition is None


def build_where(query: dict | None, params: list) -> str:
    if not query:
        return "TRUE"
    parts: list[str] = []
    for key, condition in query.items():
        if key in ("$or", "$and", "$nor"):
            subs = [build_where(sub, params) for sub in condition]
            if not subs:
                parts.append("FALSE" if key == "$or" else "TRUE")
                continue
            joiner = " OR " if key == "$or" else " AND "
            clause = "(" + joiner.join(subs) + ")"
            parts.append(f"NOT {clause}" if key == "$nor" else clause)
        elif key == "_id":
            parts.append(_expr_cond("id", condition, params, is_id=True))
        elif "." in key:
            parts.append(_dotted_cond(key, condition, params))
        else:
            parts.append(_expr_cond(f"doc->'{_field(key)}'", condition, params))
    return "(" + " AND ".join(parts) + ")"


def _order_by(sort: list[tuple[str, int]]) -> str:
    pieces = []
    for key, direction in sort:
        descending = direction < 0
        target = "id" if key == "_id" else f"doc->'{_field(key)}'"
        pieces.append(f"{target} {'DESC NULLS LAST' if descending else 'ASC NULLS FIRST'}")
    pieces.append("id")
    return " ORDER BY " + ", ".join(pieces)


# --------------------------------------------------------------------------- #
# Update -> SQL
# --------------------------------------------------------------------------- #
def build_update(update: dict, params: list) -> str:
    """SQL expression for the new ``doc`` value."""
    expression = "doc"
    for op in update:
        if op not in ("$set", "$inc"):
            raise NotImplementedError(f"Unsupported update operator {op}")

    increments = update.get("$inc")
    if increments:
        pieces = []
        for name, amount in increments.items():
            _field(name)
            params.append(amount)
            pieces.append(f"'{name}', COALESCE((doc->>'{name}')::numeric, 0) + %s::float8")
        expression = f"({expression} || jsonb_build_object({', '.join(pieces)}))"

    changes = update.get("$set")
    if changes:
        for name in changes:
            _field(name)
        params.append(_json(changes))
        expression = f"({expression} || %s::jsonb)"
    return expression


def _apply_python(document: dict, update: dict) -> None:
    document.update(update.get("$set", {}))
    for name, amount in update.get("$inc", {}).items():
        document[name] = (document.get(name) or 0) + amount


# --------------------------------------------------------------------------- #
# Results and cursor
# --------------------------------------------------------------------------- #
class Result:
    def __init__(self, inserted_id=None, matched_count=0, modified_count=0, deleted_count=0):
        self.inserted_id = inserted_id
        self.matched_count = matched_count
        self.modified_count = modified_count
        self.deleted_count = deleted_count


class Cursor:
    def __init__(self, collection: "Collection", query: dict | None):
        self._collection = collection
        self._query = query or {}
        self._sort: list[tuple[str, int]] = []
        self._skip = 0
        self._limit = 0

    def sort(self, key, direction: int = 1) -> "Cursor":
        if isinstance(key, str):
            self._sort = [(key, direction)]
        else:
            self._sort = [(k, d) for k, d in key]
        return self

    def skip(self, count: int) -> "Cursor":
        self._skip = max(0, int(count))
        return self

    def limit(self, count: int) -> "Cursor":
        self._limit = max(0, int(count))
        return self

    async def to_list(self, length: int | None = None) -> list[dict]:
        params: list = []
        sql = f'SELECT id, doc FROM "{self._collection.name}" WHERE {build_where(self._query, params)}'
        if self._sort:
            sql += _order_by(self._sort)
        else:
            sql += " ORDER BY id"
        limit = self._limit if not length else (min(self._limit, length) if self._limit else length)
        if limit:
            sql += " LIMIT %s"
            params.append(limit)
        if self._skip:
            sql += " OFFSET %s"
            params.append(self._skip)
        rows = await self._collection.client.fetch(sql, params)
        return [_row_to_doc(row_id, doc) for row_id, doc in rows]

    def __aiter__(self):
        async def generator():
            for document in await self.to_list():
                yield document

        return generator()


# --------------------------------------------------------------------------- #
# Collection / database / client
# --------------------------------------------------------------------------- #
class Collection:
    def __init__(self, client: "PgClient", name: str):
        if not _IDENT.match(name):
            raise ValueError(f"Unsupported collection name: {name!r}")
        self.client = client
        self.name = name

    def find(self, query: dict | None = None) -> Cursor:
        return Cursor(self, query)

    async def find_one(self, query: dict | None = None) -> dict | None:
        documents = await self.find(query).limit(1).to_list()
        return documents[0] if documents else None

    async def count_documents(self, query: dict | None = None) -> int:
        params: list = []
        rows = await self.client.fetch(
            f'SELECT count(*) FROM "{self.name}" WHERE {build_where(query, params)}', params
        )
        return int(rows[0][0])

    async def insert_one(self, document: dict) -> Result:
        raw_id, body = _split(document)
        row_id = raw_id or str(ObjectId())
        try:
            await self.client.execute(
                f'INSERT INTO "{self.name}" (id, doc) VALUES (%s, %s::jsonb)',
                [row_id, body],
            )
        except asyncpg.UniqueViolationError as error:
            raise DuplicateKeyError(str(error)) from error
        inserted = ObjectId(row_id) if ObjectId.is_valid(row_id) else row_id
        document["_id"] = inserted
        return Result(inserted_id=inserted)

    async def insert_many(self, documents: Iterable[dict]) -> list[Result]:
        return [await self.insert_one(document) for document in documents]

    def _scoped_where(self, query: dict | None, params: list, *, single: bool) -> str:
        """WHERE clause that touches one row (``single``) or every match."""
        if not single or (query and set(query) == {"_id"} and not isinstance(query["_id"], dict)):
            return build_where(query, params)
        # Placeholders are numbered in order of appearance: the subquery first, then
        # the re-check. The re-check applies the filter again to the locked row so a
        # concurrent writer cannot slip past it.
        inner = build_where(query, params)
        where = build_where(query, params)
        return f'id IN (SELECT id FROM "{self.name}" WHERE {inner} ORDER BY id LIMIT 1) AND {where}'

    async def _update(self, query: dict | None, update: dict, *, single: bool, returning: bool):
        params: list = []
        new_doc = build_update(update, params)
        where = self._scoped_where(query, params, single=single)
        sql = f'UPDATE "{self.name}" SET doc = {new_doc} WHERE {where}'
        if returning:
            sql += " RETURNING id, doc"
            return await self.client.fetch(sql, params)
        return await self.client.execute(sql, params)

    async def update_one(self, query: dict, update: dict, upsert: bool = False) -> Result:
        count = await self._update(query, update, single=True, returning=False)
        return Result(matched_count=count, modified_count=count)

    async def update_many(self, query: dict, update: dict) -> Result:
        count = await self._update(query, update, single=False, returning=False)
        return Result(matched_count=count, modified_count=count)

    async def find_one_and_update(
        self, query: dict, update: dict, return_document=True, upsert: bool = False
    ) -> dict | None:
        for _ in range(3):
            rows = await self._update(query, update, single=True, returning=True)
            if rows:
                row_id, doc = rows[0]
                return _row_to_doc(row_id, doc)
            if not upsert:
                return None
            seed = {k: v for k, v in query.items() if not isinstance(v, dict) and not k.startswith("$")}
            _apply_python(seed, update)
            try:
                result = await self.insert_one(dict(seed))
            except DuplicateKeyError:
                continue  # Another request created it first; update that one.
            created = await self.find_one({"_id": result.inserted_id})
            return created
        return None

    async def replace_one(self, query: dict, replacement: dict, upsert: bool = False) -> Result:
        _, body = _split(replacement)
        params: list = [body]
        where = self._scoped_where(query, params, single=True)
        count = await self.client.execute(
            f'UPDATE "{self.name}" SET doc = %s::jsonb WHERE {where}', params
        )
        return Result(matched_count=count, modified_count=count)

    async def delete_one(self, query: dict) -> Result:
        params: list = []
        where = self._scoped_where(query, params, single=True)
        count = await self.client.execute(f'DELETE FROM "{self.name}" WHERE {where}', params)
        return Result(deleted_count=count)

    async def delete_many(self, query: dict | None = None) -> Result:
        params: list = []
        count = await self.client.execute(
            f'DELETE FROM "{self.name}" WHERE {build_where(query, params)}', params
        )
        return Result(deleted_count=count)

    async def create_index(self, keys, unique: bool = False, sparse: bool = False, **_ignored) -> str:
        pairs = [(keys, 1)] if isinstance(keys, str) else [(k, d) for k, d in keys]
        pairs = [(k, d) for k, d in pairs if k != "_id"]
        if not pairs:
            return "_id_"
        columns = ", ".join(
            f"(doc->'{_field(k)}'){' DESC' if d < 0 else ''}" for k, d in pairs
        )
        name = f"ix_{self.name}_" + "_".join(k for k, _ in pairs)
        name = name[:63].lower()
        where = ""
        if sparse:
            where = " WHERE " + " AND ".join(f"doc->'{_field(k)}' IS NOT NULL" for k, _ in pairs)
        kind = "UNIQUE INDEX" if unique else "INDEX"
        await self.client.execute(
            f'CREATE {kind} IF NOT EXISTS "{name}" ON "{self.name}" ({columns}){where}', []
        )
        return name


class Database:
    def __init__(self, client: "PgClient"):
        self._client = client
        self._collections: dict[str, Collection] = {}

    def __getitem__(self, name: str) -> Collection:
        if name not in self._collections:
            self._collections[name] = Collection(self._client, name)
        return self._collections[name]

    def __getattr__(self, name: str) -> Collection:
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]


def _clean_dsn(dsn: str) -> str:
    """Drop URL options asyncpg does not understand (Neon adds channel_binding)."""
    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("channel_binding",)]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _numbered(sql: str) -> str:
    counter = iter(range(1, 100000))
    return re.sub(r"%s", lambda _m: f"${next(counter)}", sql)


async def _init_connection(connection) -> None:
    await connection.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog"
    )


class PgClient:
    """Connection pool plus the schema bootstrap. Connects lazily on first use."""

    def __init__(self, dsn: str, *, max_size: int = 5):
        self._dsn = _clean_dsn(dsn)
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._ready = False
        self._lock: asyncio.Lock | None = None
        self._database = Database(self)

    def __getitem__(self, _name: str) -> Database:
        return self._database

    async def ensure(self) -> asyncpg.Pool:
        if self._ready and self._pool is not None:
            return self._pool
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready and self._pool is not None:
                return self._pool
            pool = await asyncpg.create_pool(
                self._dsn,
                min_size=0,
                max_size=self._max_size,
                max_inactive_connection_lifetime=60,
                timeout=15,
                init=_init_connection,
                # No prepared-statement cache, so pooled (pgbouncer) endpoints of
                # hosted Postgres work.
                statement_cache_size=0,
            )
            async with pool.acquire() as conn:
                await conn.execute("SELECT pg_advisory_lock(727274)")
                try:
                    for name in COLLECTIONS:
                        await conn.execute(
                            f'CREATE TABLE IF NOT EXISTS "{name}" '
                            "(id text PRIMARY KEY, doc jsonb NOT NULL)"
                        )
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(727274)")
            self._pool = pool
            self._ready = True
            return pool

    async def fetch(self, sql: str, params: list) -> list[tuple]:
        pool = await self.ensure()
        rows = await pool.fetch(_numbered(sql), *params)
        return [tuple(row) for row in rows]

    async def execute(self, sql: str, params: list) -> int:
        """Runs a statement and returns the number of rows it touched."""
        pool = await self.ensure()
        status = await pool.execute(_numbered(sql), *params)
        tail = status.rsplit(" ", 1)[-1]
        return int(tail) if tail.isdigit() else 0

    async def ping(self) -> None:
        await self.fetch("SELECT 1", [])

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
        self._pool = None
        self._ready = False


__all__ = ["PgClient", "DuplicateKeyError"]
