"""Generates natural-language descriptions of a discovered schema with Groq.

Only structure is sent (names, types, keys, comments): never row data. Large schemas are described
in batches so a request always fits the model's context.
"""

import json
import logging
import uuid
from datetime import UTC, datetime

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.ai.llm.client import GroqClient
from app.ai.llm.errors import LLMError
from app.ai.prompts.schema import SCHEMA_DESCRIBER_SYSTEM, clean_untrusted, schema_user_prompt
from app.connectors.types import SchemaMetadata, TableInfo
from app.core.config import Settings
from app.core.db import Database
from app.repositories.connections import ConnectionRepository

log = logging.getLogger("datamind.describer")

MAX_COLUMNS_PER_TABLE = 60


class TableDescription(BaseModel):
    table: str = Field(description="Exact table name from the input")
    description: str = Field(max_length=600)


class SchemaDescription(BaseModel):
    overview: str = Field(max_length=1200)
    tables: list[TableDescription]


def compact_schema(tables: list[TableInfo], meta: SchemaMetadata) -> str:
    names = {t.name for t in tables}
    out = {
        "tables": [
            {
                "name": clean_untrusted(t.name, 128),
                "kind": t.kind,
                "primary_key": t.primary_key,
                "columns": [
                    {
                        k: v
                        for k, v in {"name": clean_untrusted(c.name, 128), "type": c.type, "comment": clean_untrusted(c.comment, 120)}.items()
                        if v
                    }
                    for c in t.columns[:MAX_COLUMNS_PER_TABLE]
                ],
                "comment": clean_untrusted(t.comment, 200),
            }
            for t in tables
        ],
        "relationships": [
            f"{r.from_table}({','.join(r.from_columns)}) -> {r.to_table}({','.join(r.to_columns)})"
            for r in meta.relationships
            if r.from_table in names or r.to_table in names
        ][:100],
    }
    return json.dumps(out, ensure_ascii=False)


class SchemaDescriber:
    def __init__(self, settings: Settings, llm: GroqClient, db: Database) -> None:
        self._s, self._llm, self._db = settings, llm, db

    @property
    def enabled(self) -> bool:
        return self._s.schema_descriptions_enabled and self._llm.configured

    async def describe(self, meta: SchemaMetadata) -> tuple[str, dict[str, str]]:
        batch = self._s.schema_description_batch_tables
        overview, per_table = "", {}
        known = {t.name for t in meta.tables}
        for i in range(0, len(meta.tables), batch):
            chunk = meta.tables[i : i + batch]
            result = await self._llm.structured(
                [SystemMessage(SCHEMA_DESCRIBER_SYSTEM), HumanMessage(schema_user_prompt(compact_schema(chunk, meta)))],
                SchemaDescription,
            )
            overview = overview or result.overview
            for td in result.tables:
                if td.table in known:  # ignore hallucinated names
                    per_table[td.table] = td.description.strip()
        return overview.strip(), per_table

    async def run_for_connection(self, connection_id: uuid.UUID) -> str:
        """Background job. Returns the final status. Never raises for provider problems."""
        async with self._db.session() as s:
            snap = await ConnectionRepository(s).get_snapshot(connection_id)
            if snap is None:
                return "MISSING"
            version = snap.version
            meta = SchemaMetadata.from_dict(snap.metadata_json)
        if not self.enabled:
            return await self._finish(connection_id, version, "DISABLED")
        if not meta.tables:
            return await self._finish(connection_id, version, "READY", overview="No tables were discovered.", tables={})
        try:
            overview, tables = await self.describe(meta)
        except LLMError as exc:
            log.warning("schema description failed for %s: %s", connection_id, exc.extensions["code"])
            return await self._finish(connection_id, version, "FAILED")
        return await self._finish(connection_id, version, "READY", overview=overview, tables=tables)

    async def mark_pending(self, connection_id: uuid.UUID) -> bool:
        """Flag the snapshot PENDING; False when descriptions will not be produced."""
        if not self.enabled:
            return False
        async with self._db.session() as s:
            snap = await ConnectionRepository(s).get_snapshot(connection_id)
            if snap is None:
                return False
            snap.description_status = "PENDING"
            await s.commit()
        return True

    async def _finish(self, connection_id, version, status, overview=None, tables=None) -> str:
        async with self._db.session() as s:
            snap = await ConnectionRepository(s).get_snapshot(connection_id)
            if snap is None or snap.version != version:  # schema refreshed meanwhile: result is stale
                return "STALE"
            snap.description_status = status
            if status == "READY":
                snap.ai_description = overview
                snap.table_descriptions = tables
                snap.description_model = self._s.groq_model
                snap.described_at = datetime.now(UTC)
            await s.commit()
        return status
