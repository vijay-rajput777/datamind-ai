from datetime import datetime

import strawberry

from app.graphql.types.common import PageInfo
from app.models import Document, DocumentStatus

DocumentStatusEnum = strawberry.enum(DocumentStatus, name="DocumentStatus")


@strawberry.type(description="An uploaded document. Query it with askDataMind once status is READY.")
class DocumentType:
    id: strawberry.ID
    name: str
    content_type: str
    size_bytes: int
    status: DocumentStatusEnum
    error: str | None
    chunk_count: int
    char_count: int
    page_count: int | None
    created_at: datetime
    processed_at: datetime | None
    expires_at: datetime | None = strawberry.field(description="When retention will delete it; null means kept until deleted.")

    @classmethod
    def from_model(cls, d: Document) -> "DocumentType":
        return cls(
            id=strawberry.ID(str(d.id)), name=d.filename, content_type=d.content_type, size_bytes=d.size_bytes,
            status=DocumentStatus(d.status), error=d.error, chunk_count=d.chunk_count, char_count=d.char_count,
            page_count=d.page_count, created_at=d.created_at, processed_at=d.processed_at, expires_at=d.expires_at,
        )


@strawberry.type
class DocumentStatusInfo:
    id: strawberry.ID
    status: DocumentStatusEnum
    is_terminal: bool = strawberry.field(description="True once READY or FAILED; polling can stop.")
    error: str | None
    chunk_count: int
    updated_at: datetime

    @classmethod
    def from_model(cls, d: Document) -> "DocumentStatusInfo":
        status = DocumentStatus(d.status)
        return cls(
            id=strawberry.ID(str(d.id)), status=status,
            is_terminal=status in (DocumentStatus.READY, DocumentStatus.FAILED),
            error=d.error, chunk_count=d.chunk_count, updated_at=d.updated_at,
        )


@strawberry.type
class DocumentPage:
    items: list[DocumentType]
    page_info: PageInfo
    total_count: int
