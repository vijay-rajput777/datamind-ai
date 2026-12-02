import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.common import parse_uuid
from app.graphql.types.database import ConnectionTestResult, CreateDatabaseConnectionInput, DatabaseConnection
from app.services.connection_service import NewConnection


@strawberry.type
class DatabaseMutation:
    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Validate, connect, check read-only status, and discover the schema. Nothing is saved if any step fails.",
    )
    async def create_database_connection(self, info: Info, input: CreateDatabaseConnectionInput) -> DatabaseConnection:
        ctx = info.context
        principal = await ctx.require_principal()
        record = await ctx.connections.create(
            principal,
            NewConnection(
                name=input.name, type=input.type, host=input.host, port=input.port, database=input.database,
                username=input.username, password=input.password, ssl_mode=input.ssl_mode, auth_source=input.auth_source,
            ),
            ctx.ip,
        )
        return DatabaseConnection.from_model(record)

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Re-test connectivity and read-only status.")
    async def test_database_connection(self, info: Info, id: strawberry.ID) -> ConnectionTestResult:
        ctx = info.context
        principal = await ctx.require_principal()
        return ConnectionTestResult.from_outcome(await ctx.connections.test(principal, parse_uuid(id)))

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Re-read the external database's metadata.")
    async def refresh_database_schema(self, info: Info, id: strawberry.ID) -> DatabaseConnection:
        ctx = info.context
        principal = await ctx.require_principal()
        return DatabaseConnection.from_model(await ctx.connections.refresh_schema(principal, parse_uuid(id), ctx.ip))

    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Re-run the AI description of the stored schema (asynchronous; poll databaseSchema.descriptionStatus). "
        "Only table/column names, types and comments are sent to the AI provider, never row data.",
    )
    async def regenerate_schema_description(self, info: Info, id: strawberry.ID) -> bool:
        ctx = info.context
        principal = await ctx.require_principal()
        await ctx.connections.regenerate_description(principal, parse_uuid(id))
        return True

    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Revoke access: credentials are destroyed and pools closed, but the record and metadata remain.",
    )
    async def revoke_database_connection(self, info: Info, id: strawberry.ID) -> DatabaseConnection:
        ctx = info.context
        principal = await ctx.require_principal()
        return DatabaseConnection.from_model(await ctx.connections.revoke(principal, parse_uuid(id), ctx.ip))

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Permanently delete the connection, credentials and metadata.")
    async def delete_database_connection(self, info: Info, id: strawberry.ID) -> bool:
        ctx = info.context
        principal = await ctx.require_principal()
        return await ctx.connections.delete(principal, parse_uuid(id), ctx.ip)
