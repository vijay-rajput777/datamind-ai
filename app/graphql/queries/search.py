import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.common import clamp_page_size, parse_uuid


@strawberry.type
class DocumentPassage:
    document_id: strawberry.ID
    filename: str
    page: int | None
    chunk_index: int | None
    text: str
    score: float | None


@strawberry.type
class SearchQuery:
    @strawberry.field(
        permission_classes=[IsAuthenticated],
        description="Semantic (and keyword) search over your READY documents; no AI model is called. "
        "Omit documentIds to search all of them. Errors: NOT_FOUND, DOCUMENT_NOT_READY, RATE_LIMITED.",
    )
    async def search_documents(
        self, info: Info, query: str, document_ids: list[strawberry.ID] | None = None, first: int = 5
    ) -> list[DocumentPassage]:
        ctx = info.context
        principal = await ctx.require_principal()
        passages = await ctx.search.search(
            principal, query, [parse_uuid(d, "documentIds") for d in document_ids or []], clamp_page_size(first, ctx.settings.rag_max_top_k)
        )
        return [
            DocumentPassage(
                document_id=strawberry.ID(p.document_id), filename=p.filename, page=p.page, chunk_index=p.chunk_index, text=p.text, score=p.score
            )
            for p in passages
        ]
