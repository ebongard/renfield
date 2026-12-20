"""
Pydantic schemas for Chat Upload API.
"""
from typing import Literal

from pydantic import BaseModel


class ChatUploadResponse(BaseModel):
    id: int
    filename: str
    file_type: str | None
    file_size: int | None
    status: str
    text_preview: str | None
    error_message: str | None
    created_at: str


class IndexRequest(BaseModel):
    knowledge_base_id: int


# /upload/{id}/index outcome: handed to the document worker, handed to it
# again because the KB's copy of the same file had failed, or the KB already
# holds the same file and the upload was linked to it.
INDEX_STATUS_QUEUED = "queued"
INDEX_STATUS_REQUEUED = "requeued"
INDEX_STATUS_DUPLICATE = "duplicate"


class IndexResponse(BaseModel):
    success: bool
    status: Literal["queued", "requeued", "duplicate"] | None = None
    document_id: int | None = None
    knowledge_base_id: int | None = None
    chunk_count: int | None = None
    message: str


class PaperlessResponse(BaseModel):
    success: bool
    paperless_task_id: str | None = None
    message: str


class EmailForwardRequest(BaseModel):
    to: str
    subject: str | None = None
    body: str | None = None


class EmailForwardResponse(BaseModel):
    success: bool
    message: str


class CleanupResponse(BaseModel):
    success: bool
    deleted_count: int
    deleted_files: int
    message: str


class SimbaCategoriesResponse(BaseModel):
    """Categories → allowed document types for the Simba tax-portal transfer."""
    categories: dict[str, list[str]]


class SimbaUploadRequest(BaseModel):
    category: str
    type: str
    month: int | None = None
    year: int | None = None
    description: str | None = None
    comment: str | None = None


class SimbaUploadResponse(BaseModel):
    success: bool
    message: str


class SimbaSuggestResponse(BaseModel):
    """Category/type suggested from the document content (null when unknown)."""
    category: str | None = None
    type: str | None = None
