import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import IndexingStatus


class TrainingContentCreate(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    content: str = Field(min_length=20)
    content_type: str = "text"


class TrainingContentUpdate(BaseModel):
    """Partial update; a new `content` re-indexes the document in the background."""

    title: str | None = Field(default=None, min_length=2, max_length=200)
    content: str | None = Field(default=None, min_length=20)


class TrainingContentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    raw_content: str
    content_type: str
    is_embedded: bool
    # Background indexing: poll until `indexed` or `failed`
    indexing_status: IndexingStatus
    indexing_error: str | None
    chunk_metadata: dict[str, Any]
    created_at: datetime
