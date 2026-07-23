"""SQLAlchemy models for the CNC 15 app (stored in Databricks).

These replace the three SQLite tables in the old ``cnc15_poc/audit_db.py``:

* :class:`Cnc15Case`            — one row per ServiceNow case seen by any run.
* :class:`Cnc15Attachment`      — one row per attachment, deduplicated on the
                                  (case, attachment, checksum) natural key.
* :class:`Cnc15ProcessingEvent` — append-only audit trail of every status
                                  transition, tagged with the run correlation id.

Databricks has no autoincrement, no sequences and Delta enforces no unique
constraints, so the SQLite ``INTEGER PRIMARY KEY AUTOINCREMENT`` and composite
``PRIMARY KEY`` are replaced by the UUID ``id`` from :class:`TimestampedModel`;
natural keys are kept as ordinary indexed columns and uniqueness is enforced in
Python (see :mod:`apps.cnc15.repository`). The SQLite ``first_seen_at`` /
``last_seen_at`` columns are dropped in favour of the inherited ``created_at`` /
``updated_at`` (``updated_at`` auto-bumps on every upsert).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from databricks.sqlalchemy import TIMESTAMP
from sqlalchemy import Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.models import TimestampedModel


class AttachmentStatus(StrEnum):
    """Lifecycle of a single attachment.

    Stored as a plain STRING: Databricks has no enum type, so the constraint
    lives in Python. String *values* are preserved verbatim from the original
    SQLite POC so historical/interoperating data keeps the same vocabulary.
    """

    FOUND = "ATTACHMENT_FOUND"
    DOWNLOADED = "ATTACHMENT_DOWNLOADED"
    UPLOADED_TO_BLOB = "ATTACHMENT_UPLOADED_TO_BLOB"
    DOWNLOAD_FAILED = "ATTACHMENT_DOWNLOAD_FAILED"
    UPLOAD_FAILED = "ATTACHMENT_UPLOAD_FAILED"


#: An attachment counts as a duplicate (already handled) only once it reached a
#: terminal success state; a prior download that failed to upload is retried.
TERMINAL_SUCCESS_STATUSES: frozenset[str] = frozenset(
    {AttachmentStatus.DOWNLOADED, AttachmentStatus.UPLOADED_TO_BLOB}
)


class Cnc15Case(TimestampedModel):
    """A CNC 15 ServiceNow finance case seen by the pipeline."""

    __tablename__ = "cnc15_case"

    #: ServiceNow ``sys_id`` — the natural key (upsert target).
    sys_id: Mapped[str] = mapped_column(String(64), index=True)
    ticket_number: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(64))

    requester: Mapped[str | None] = mapped_column(String(255), nullable=True)
    opened_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lease_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    entity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    company_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cost_centre: Mapped[str | None] = mapped_column(String(64), nullable=True)
    site: Mapped[str | None] = mapped_column(String(128), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    short_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    assignment_group: Mapped[str | None] = mapped_column(String(128), nullable=True)

    #: ServiceNow's own timestamps (kept as text, distinct from ``created_at`` /
    #: ``updated_at`` which track when *we* first/last saw the case).
    created_on: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_on: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def __str__(self) -> str:
        return f"{self.ticket_number} [{self.state}]"


class Cnc15Attachment(TimestampedModel):
    """Metadata + processing state for a single ServiceNow attachment.

    Deduplicated on the natural key (``case_sys_id``, ``attachment_sys_id``,
    ``checksum``); see :meth:`apps.cnc15.repository.Cnc15Repository.upsert_attachment`.
    """

    __tablename__ = "cnc15_attachment"

    case_sys_id: Mapped[str] = mapped_column(String(64), index=True)
    attachment_sys_id: Mapped[str] = mapped_column(String(64), index=True)
    checksum: Mapped[str] = mapped_column(String(128), index=True, default="")
    ticket_number: Mapped[str] = mapped_column(String(64), index=True)

    file_name: Mapped[str] = mapped_column(String(512))
    content_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    local_file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    blob_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    processing_status: Mapped[str] = mapped_column(
        String(64), default=AttachmentStatus.FOUND
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    downloaded_at: Mapped[datetime | None] = mapped_column(TIMESTAMP, nullable=True)

    def __str__(self) -> str:
        return f"{self.ticket_number}/{self.file_name} [{self.processing_status}]"


class Cnc15ProcessingEvent(TimestampedModel):
    """An append-only audit-trail entry for one status transition.

    The UUID ``id`` + ``created_at`` from :class:`TimestampedModel` replace the
    SQLite ``INTEGER PRIMARY KEY AUTOINCREMENT`` and ``created_at`` text column;
    ordering is by ``created_at``.
    """

    __tablename__ = "cnc15_processing_event"

    correlation_id: Mapped[str] = mapped_column(String(64), index=True)
    case_sys_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attachment_sys_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ticket_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(64))
    message: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __str__(self) -> str:
        return f"{self.correlation_id}:{self.status}"
