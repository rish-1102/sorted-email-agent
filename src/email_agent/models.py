"""Data models shared across the graph."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Category = Literal["priority", "important", "fyi", "discard"]

CATEGORY_ORDER = {"priority": 0, "important": 1, "fyi": 2, "discard": 3}


class Attachment(BaseModel):
    filename: str
    content_type: str
    size_bytes: int
    text: str = ""                 # extracted text (empty if nothing could be read)
    extraction_method: str = ""    # pdf-text | pdf-ocr | docx | text | image-ocr | unsupported | error
    error: str = ""
    summary: str = ""


class EmailRecord(BaseModel):
    id: str                          # stable id (Message-ID or IMAP UID)
    imap_uid: Optional[str] = None
    message_id: str = ""
    references: str = ""
    thread_key: str = ""
    subject: str = ""
    from_name: str = ""
    from_addr: str = ""
    reply_to: list[str] = Field(default_factory=list)
    to: list[str] = Field(default_factory=list)
    cc: list[str] = Field(default_factory=list)
    date: str = ""
    body: str = ""
    headers: dict[str, str] = Field(default_factory=dict)  # selected headers (List-Unsubscribe, Precedence, ...)
    attachments: list[Attachment] = Field(default_factory=list)


# ----- LLM outputs (validated with pydantic) -----

class EmailAnalysis(BaseModel):
    category: Category
    priority_score: int = Field(ge=1, le=5, description="5 = most urgent")
    summary: str
    reason: str
    evidence: list[str] = Field(default_factory=list, description="verbatim quotes from the email supporting the decision")
    action_items: list[str] = Field(default_factory=list)
    deadline: Optional[str] = Field(default=None, description="only if explicitly stated in the email")
    needs_reply: bool = False
    # filled by code after validation (not by the model)
    grounded: bool = True
    unverified_evidence: list[str] = Field(default_factory=list)


class DraftReply(BaseModel):
    subject: str
    body: str
    recipient_confident: bool = False
    recipient_reason: str = ""
    missing_info: list[str] = Field(default_factory=list)


class Draft(BaseModel):
    email_id: str
    to: list[str] = Field(default_factory=list)   # empty => user decides recipients
    cc: list[str] = Field(default_factory=list)
    subject: str
    body: str
    in_reply_to: str = ""
    references: str = ""
    recipient_note: str = ""
    missing_info: list[str] = Field(default_factory=list)
    saved_to: str = ""
