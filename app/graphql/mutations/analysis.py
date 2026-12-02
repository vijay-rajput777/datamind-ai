import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.analysis import AnalysisType, AskDataMindInput
from app.graphql.types.common import parse_uuid


@strawberry.type
class AnalysisMutation:
    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Ask a question about a connected database and/or your documents. Returns immediately with status PENDING; "
        "poll `analysis(id)` (or subscribe in Phase 8). Errors: LLM_NOT_CONFIGURED, CONNECTION_REVOKED, RATE_LIMITED, VALIDATION_FAILED.",
    )
    async def ask_data_mind(self, info: Info, input: AskDataMindInput) -> AnalysisType:
        ctx = info.context
        principal = await ctx.require_principal()
        a = await ctx.analyses.ask(
            principal,
            parse_uuid(input.connection_id, "connectionId") if input.connection_id else None,
            input.question,
            ctx.ip,
            document_ids=[parse_uuid(d, "documentIds") for d in input.document_ids or []],
            all_documents=input.all_documents,
        )
        return AnalysisType.from_model(a)

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Stop a pending or running analysis. Idempotent.")
    async def cancel_analysis(self, info: Info, id: strawberry.ID) -> AnalysisType:
        ctx = info.context
        principal = await ctx.require_principal()
        return AnalysisType.from_model(await ctx.analyses.cancel(principal, parse_uuid(id), ctx.ip))
