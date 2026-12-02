import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.analysis import AnalysisPage, AnalysisType
from app.graphql.types.common import clamp_page_size, decode_cursor, page_info, parse_uuid


@strawberry.type
class AnalysisQuery:
    @strawberry.field(permission_classes=[IsAuthenticated], description="One analysis: status, steps, query, result and answer.")
    async def analysis(self, info: Info, id: strawberry.ID) -> AnalysisType:
        ctx = info.context
        principal = await ctx.require_principal()
        return AnalysisType.from_model(await ctx.analyses.get(principal, parse_uuid(id)))

    @strawberry.field(permission_classes=[IsAuthenticated], description="Your past questions, newest first, optionally for one connection.")
    async def analysis_history(
        self, info: Info, connection_id: strawberry.ID | None = None, first: int = 20, after: str | None = None
    ) -> AnalysisPage:
        ctx = info.context
        principal = await ctx.require_principal()
        limit = clamp_page_size(first, ctx.settings.graphql_max_page_size)
        offset = decode_cursor(after)
        conn = parse_uuid(connection_id, "connectionId") if connection_id else None
        rows, total = await ctx.analyses.history(principal, conn, offset, limit)
        return AnalysisPage(
            items=[AnalysisType.from_model(r) for r in rows], page_info=page_info(offset, len(rows), total), total_count=total
        )
