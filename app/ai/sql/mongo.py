"""MongoDB read-only query specs. The model proposes a small JSON spec, never arbitrary code.

Spec: {"collection": str, "operation": "find"|"aggregate"|"count", "filter": {}, "projection": {},
       "sort": {}, "pipeline": [], "limit": int}
"""

import json
from dataclasses import dataclass
from typing import Any

from app.ai.sql.validator import QueryRejected, _reject
from app.connectors.types import SchemaMetadata

OPERATIONS = {"find", "aggregate", "count"}
FORBIDDEN_OPERATORS = {
    "$where", "$function", "$accumulator", "$out", "$merge", "$currentOp", "$listSessions", "$listLocalSessions",
    "$collStats", "$indexStats", "$planCacheStats", "$changeStream", "$unionWith", "$graphLookup", "$lookup",
    "$expr", "$jsonSchema",
}
ALLOWED_STAGES = {"$match", "$group", "$project", "$sort", "$limit", "$skip", "$count", "$unwind", "$addFields", "$set", "$sample", "$sortByCount", "$facet", "$bucket", "$bucketAuto"}
MAX_DEPTH = 12


@dataclass(frozen=True)
class MongoQuery:
    collection: str
    operation: str
    filter: dict
    projection: dict | None
    sort: dict | None
    pipeline: list
    limit: int

    def describe(self) -> str:
        spec = {"collection": self.collection, "operation": self.operation}
        if self.operation == "aggregate":
            spec["pipeline"] = self.pipeline
        else:
            spec["filter"] = self.filter
            if self.projection:
                spec["projection"] = self.projection
            if self.sort:
                spec["sort"] = self.sort
        spec["limit"] = self.limit
        return json.dumps(spec, default=str)


def _scan(value: Any, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise _reject("the query is nested too deeply")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise _reject("invalid key")
            if k in FORBIDDEN_OPERATORS:
                raise _reject(f"operator `{k}` is not allowed")
            _scan(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _scan(v, depth + 1)
    elif isinstance(value, str) and len(value) > 2000:
        raise _reject("a value is too long")


def parse_mongo_query(raw: str | dict, schema: SchemaMetadata, max_rows: int) -> MongoQuery:
    try:
        spec = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        raise _reject("it is not valid JSON") from None
    if not isinstance(spec, dict):
        raise _reject("the query must be a JSON object")
    collection = spec.get("collection")
    if not isinstance(collection, str) or collection.lower() not in {t.name.lower() for t in schema.tables}:
        raise _reject("unknown collection")
    collection = next(t.name for t in schema.tables if t.name.lower() == collection.lower())
    op = spec.get("operation", "find")
    if op not in OPERATIONS:
        raise _reject("operation must be find, aggregate or count")
    flt, projection, sort, pipeline = spec.get("filter") or {}, spec.get("projection"), spec.get("sort"), spec.get("pipeline") or []
    if not isinstance(flt, dict) or not isinstance(pipeline, list) or (projection is not None and not isinstance(projection, dict)) or (sort is not None and not isinstance(sort, dict)):
        raise _reject("malformed query fields")
    for part in (flt, projection, sort, pipeline):
        _scan(part)
    for stage in pipeline:
        if not isinstance(stage, dict) or len(stage) != 1 or next(iter(stage)) not in ALLOWED_STAGES:
            raise _reject("pipeline stage not allowed")
    limit = spec.get("limit", max_rows)
    limit = max_rows if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 else min(limit, max_rows)
    if op == "aggregate":
        pipeline = [s for s in pipeline if "$limit" not in s]  # our limit is authoritative
        pipeline.append({"$limit": limit})
    return MongoQuery(collection, op, flt, projection, sort, pipeline, limit)


__all__ = ["MongoQuery", "parse_mongo_query", "QueryRejected"]
