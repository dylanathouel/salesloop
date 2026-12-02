import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, LargeBinary, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.enums import IndexingStatus, db_enum

if TYPE_CHECKING:
    from app.models.tenant import Tenant
    from app.models.training_chunk import TrainingChunk


class TrainingContent(Base):
    __tablename__ = "training_content"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tenant.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    raw_content: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(String, nullable=False)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    is_embedded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Background indexing (arq worker): status + user-facing error message
    indexing_status: Mapped[IndexingStatus] = mapped_column(
        db_enum(IndexingStatus, "indexing_status"),
        nullable=False,
        default=IndexingStatus.PENDING,
        server_default=IndexingStatus.PENDING.value,
    )
    indexing_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Uploaded PDF kept until the worker extracts its text, then cleared.
    # Deferred: never loaded by listings, only when explicitly accessed.
    source_file: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Relations
    tenant: Mapped["Tenant"] = relationship(back_populates="training_contents")
    chunks: Mapped[list["TrainingChunk"]] = relationship(
        back_populates="training_content", cascade="all, delete-orphan"
    )
