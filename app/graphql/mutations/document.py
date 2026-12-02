import strawberry
from strawberry.file_uploads import Upload
from strawberry.types import Info

from app.documents.validation import read_limited
from app.graphql.permissions import IsAuthenticated
from app.graphql.types.common import parse_uuid
from app.graphql.types.document import DocumentType


@strawberry.type
class DocumentMutation:
    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description=(
            "Upload a PDF, DOCX, TXT, CSV or JSON file (GraphQL multipart request). Returns immediately; "
            "processing is asynchronous: poll documentStatus or subscribe to documentProcessingStatus."
        ),
    )
    async def upload_document(self, info: Info, file: Upload, name: str | None = None) -> DocumentType:
        ctx = info.context
        principal = await ctx.require_principal()
        data = await read_limited(file, ctx.settings.max_upload_mb * 1024 * 1024)
        doc = await ctx.documents.upload(principal, name or file.filename, data, ctx.ip)
        return DocumentType.from_model(doc)

    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Delete the document, its stored file and all its vectors. Retries are safe.",
    )
    async def delete_document(self, info: Info, id: strawberry.ID) -> bool:
        ctx = info.context
        principal = await ctx.require_principal()
        return await ctx.documents.delete(principal, parse_uuid(id), ctx.ip)

    @strawberry.mutation(
        permission_classes=[IsAuthenticated],
        description="Re-run extraction, chunking and indexing for a READY or FAILED document.",
    )
    async def reindex_document(self, info: Info, id: strawberry.ID) -> DocumentType:
        ctx = info.context
        principal = await ctx.require_principal()
        return DocumentType.from_model(await ctx.documents.reindex(principal, parse_uuid(id), ctx.ip))
