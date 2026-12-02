import strawberry
from strawberry.types import Info

from app.core.errors import NotFoundError
from app.graphql.permissions import IsAuthenticated
from app.graphql.types.common import clamp_page_size, decode_cursor, page_info, parse_uuid
from app.graphql.types.database import (
    DatabaseConnection,
    DatabaseConnectionPage,
    DatabaseSchemaType,
    TableDetails,
    TablePage,
    TableSummary,
)


@strawberry.type
class DatabaseQuery:
    @strawberry.field(permission_classes=[IsAuthenticated], description="Your connected databases, newest first.")
    async def database_connections(self, info: Info, first: int = 20, after: str | None = None) -> DatabaseConnectionPage:
        ctx = info.context
        principal = await ctx.require_principal()
        limit = clamp_page_size(first, ctx.settings.graphql_max_page_size)
        offset = decode_cursor(after)
        rows, total = await ctx.connections.list(principal, offset, limit)
        return DatabaseConnectionPage(
            items=[DatabaseConnection.from_model(r) for r in rows],
            page_info=page_info(offset, len(rows), total),
            total_count=total,
        )

    @strawberry.field(permission_classes=[IsAuthenticated], description="Schema summary and relationships (from stored metadata).")
    async def database_schema(self, info: Info, connection_id: strawberry.ID) -> DatabaseSchemaType:
        ctx = info.context
        principal = await ctx.require_principal()
        snap, meta = await ctx.connections.get_schema(principal, parse_uuid(connection_id, "connectionId"))
        return DatabaseSchemaType.build(snap, meta)

    @strawberry.field(permission_classes=[IsAuthenticated], description="Tables/collections, optionally filtered by schema.")
    async def database_tables(
        self, info: Info, connection_id: strawberry.ID, schema: str | None = None, first: int = 50, after: str | None = None
    ) -> TablePage:
        ctx = info.context
        principal = await ctx.require_principal()
        snap, meta = await ctx.connections.get_schema(principal, parse_uuid(connection_id, "connectionId"))
        notes = snap.table_descriptions or {}
        limit = clamp_page_size(first, ctx.settings.graphql_max_page_size)
        offset = decode_cursor(after)
        tables = [t for t in meta.tables if schema is None or t.schema == schema]
        window = tables[offset : offset + limit]
        return TablePage(
            items=[TableSummary.from_info(t, notes.get(t.name)) for t in window],
            page_info=page_info(offset, len(window), len(tables)),
            total_count=len(tables),
        )

    @strawberry.field(permission_classes=[IsAuthenticated], description="Columns, keys and relationships of one table.")
    async def database_table_details(
        self, info: Info, connection_id: strawberry.ID, table: str, schema: str | None = None
    ) -> TableDetails:
        ctx = info.context
        principal = await ctx.require_principal()
        snap, meta = await ctx.connections.get_schema(principal, parse_uuid(connection_id, "connectionId"))
        for t in meta.tables:
            if t.name == table and (schema is None or t.schema == schema):
                rels = [
                    r
                    for r in meta.relationships
                    if (r.from_table == t.name and r.from_schema == t.schema) or (r.to_table == t.name and r.to_schema == t.schema)
                ]
                return TableDetails.from_info(t, rels, (snap.table_descriptions or {}).get(t.name))
        raise NotFoundError("Table not found")
