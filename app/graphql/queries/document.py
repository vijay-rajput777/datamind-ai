import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.common import clamp_page_size, decode_cursor, page_info, parse_uuid
from app.graphql.types.document import DocumentPage, DocumentStatusEnum, DocumentStatusInfo, DocumentType


@strawberry.type
class DocumentQuery:
    @strawberry.field(permission_classes=[IsAuthenticated], description="Your documents, newest first.")
    async def documents(
        self, info: Info, status: DocumentStatusEnum | None = None, first: int = 20, after: str | None = None
    ) -> DocumentPage:
        ctx = info.context
        principal = await ctx.require_principal()
        limit = clamp_page_size(first, ctx.settings.graphql_max_page_size)
        offset = decode_cursor(after)
        rows, total = await ctx.documents.list(principal, status.value if status else None, offset, limit)
        return DocumentPage(
            items=[DocumentType.from_model(r) for r in rows],
            page_info=page_info(offset, len(rows), total),
            total_count=total,
        )

    @strawberry.field(permission_classes=[IsAuthenticated], description="Processing stage and outcome of one document.")
    async def document_status(self, info: Info, id: strawberry.ID) -> DocumentStatusInfo:
        ctx = info.context
        principal = await ctx.require_principal()
        return DocumentStatusInfo.from_model(await ctx.documents.get(principal, parse_uuid(id)))
