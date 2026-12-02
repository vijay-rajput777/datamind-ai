"""LangChain tools that let an agent explore a discovered schema without receiving all of it up front.

They operate on metadata only (no database access, no row data), so they are safe to expose to the
model. Phase 5 agents bind these via ``bind_tools``.
"""

import json
from collections.abc import Sequence

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from app.ai.prompts.schema import clean_untrusted
from app.connectors.types import SchemaMetadata, TableInfo

MAX_RESULTS = 25


class _NoArgs(BaseModel):
    pass


class _TableArgs(BaseModel):
    table: str = Field(description="Exact table or collection name, as returned by list_tables")


class _SearchArgs(BaseModel):
    keyword: str = Field(min_length=2, max_length=64, description="Word to look for in table and column names")


def _qualified(t: TableInfo) -> str:
    return f"{t.schema}.{t.name}" if t.schema else t.name


def _find(meta: SchemaMetadata, name: str) -> TableInfo | None:
    name = name.strip().strip('"`').lower()
    for t in meta.tables:
        if name in (t.name.lower(), _qualified(t).lower()):
            return t
    return None


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def build_schema_tools(meta: SchemaMetadata, descriptions: dict[str, str] | None = None) -> list[BaseTool]:
    descriptions = descriptions or {}

    def list_tables() -> str:
        rows = [
            {"table": _qualified(t), "kind": t.kind, "columns": len(t.columns), "description": descriptions.get(t.name)}
            for t in meta.tables[:200]
        ]
        return _dump({"tables": rows, "truncated": len(meta.tables) > 200 or meta.truncated})

    def describe_table(table: str) -> str:
        t = _find(meta, table)
        if t is None:
            return _dump({"error": f"Unknown table {clean_untrusted(table, 64)!r}. Call list_tables."})
        return _dump(
            {
                "table": _qualified(t),
                "kind": t.kind,
                "description": descriptions.get(t.name),
                "primary_key": t.primary_key,
                "columns": [
                    {"name": c.name, "type": c.type, "nullable": c.nullable, "comment": clean_untrusted(c.comment)}
                    for c in t.columns
                ],
                "foreign_keys": [
                    {"columns": f.columns, "references": f"{f.ref_table}({', '.join(f.ref_columns)})"} for f in t.foreign_keys
                ],
            }
        )

    def find_relationships(table: str) -> str:
        t = _find(meta, table)
        if t is None:
            return _dump({"error": f"Unknown table {clean_untrusted(table, 64)!r}. Call list_tables."})
        rels = [
            {
                "from": f"{r.from_table}({', '.join(r.from_columns)})",
                "to": f"{r.to_table}({', '.join(r.to_columns)})",
                "inferred": r.inferred,
            }
            for r in meta.relationships
            if t.name in (r.from_table, r.to_table)
        ]
        return _dump({"table": _qualified(t), "relationships": rels[:MAX_RESULTS]})

    def search_schema(keyword: str) -> str:
        k = keyword.strip().lower()
        hits = []
        for t in meta.tables:
            cols = [c.name for c in t.columns if k in c.name.lower()]
            if k in t.name.lower() or cols:
                hits.append({"table": _qualified(t), "matching_columns": cols[:10]})
            if len(hits) >= MAX_RESULTS:
                break
        return _dump({"matches": hits})

    def tool(fn, desc, args):
        return StructuredTool.from_function(fn, name=fn.__name__, description=desc, args_schema=args)

    return [
        tool(list_tables, "List all tables/collections with a short description.", _NoArgs),
        tool(describe_table, "Columns, types, keys and foreign keys of one table.", _TableArgs),
        tool(find_relationships, "Tables related to a given table (declared and inferred joins).", _TableArgs),
        tool(search_schema, "Find tables/columns whose names contain a keyword.", _SearchArgs),
    ]


def tool_names(tools: Sequence[BaseTool]) -> list[str]:
    return [t.name for t in tools]
