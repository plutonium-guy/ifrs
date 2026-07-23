"""Pydantic request/response schemas for the CNC 15 app.

``CaseIn`` / ``AttachmentIn`` carry the ServiceNow record parsers that used to
live on the standalone dataclasses in ``cnc15_poc/models.py``; the ``*Out``
schemas serialise the Databricks rows for the read-only API.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from apps.cnc15.models import AttachmentStatus


# --------------------------------------------------------------------------- #
# Inbound (parsed from ServiceNow) — persisted via services.upsert_*
# --------------------------------------------------------------------------- #
class CaseIn(BaseModel):
    """A CNC 15 ServiceNow case ready to persist.

    Only ``sys_id``, ``ticket_number`` and ``state`` are mandatory; every other
    ServiceNow field is best-effort so a partially-populated case never blocks
    the pipeline.
    """

    sys_id: str
    ticket_number: str
    state: str
    requester: str = ""
    opened_by: str = ""
    lease_type: str = ""
    entity: str = ""
    company_code: str = ""
    cost_centre: str = ""
    site: str = ""
    description: str = ""
    short_description: str = ""
    assignment_group: str = ""
    created_on: str = ""
    updated_on: str = ""

    @classmethod
    def from_servicenow_record(cls, record: dict) -> "CaseIn":
        """Build a ``CaseIn`` from a raw ServiceNow table-API JSON record.

        ServiceNow reference fields are often returned as
        ``{"value": ..., "display_value": ...}`` dicts; this extracts
        ``display_value`` (falling back to ``value``) for readability, while
        still tolerating plain string fields.
        """

        def _val(field_name: str) -> str:
            raw = record.get(field_name, "")
            if isinstance(raw, dict):
                return str(raw.get("display_value") or raw.get("value") or "")
            return str(raw or "")

        sys_id = _val("sys_id")
        ticket_number = _val("number")
        state = _val("state")
        if not sys_id or not ticket_number or not state:
            raise ValueError(
                f"ServiceNow record is missing a mandatory field "
                f"(sys_id={sys_id!r}, number={ticket_number!r}, state={state!r})"
            )

        return cls(
            sys_id=sys_id,
            ticket_number=ticket_number,
            state=state,
            requester=_val("caller_id") or _val("requested_by"),
            opened_by=_val("opened_by"),
            lease_type=_val("u_lease_type"),
            entity=_val("u_entity"),
            company_code=_val("u_company_code"),
            cost_centre=_val("u_cost_centre"),
            site=_val("u_site"),
            description=_val("description"),
            short_description=_val("short_description"),
            assignment_group=_val("assignment_group"),
            created_on=_val("sys_created_on"),
            updated_on=_val("sys_updated_on"),
        )


class AttachmentIn(BaseModel):
    """An attachment's metadata + processing state, ready to persist."""

    attachment_sys_id: str
    case_sys_id: str
    ticket_number: str
    file_name: str
    content_type: str = ""
    file_size: int = 0
    checksum: str = ""
    local_file_path: str = ""
    blob_url: str = ""
    processing_status: str = AttachmentStatus.FOUND
    error_message: str = ""

    @classmethod
    def from_servicenow_record(cls, record: dict, ticket_number: str) -> "AttachmentIn":
        return cls(
            attachment_sys_id=str(record.get("sys_id", "")),
            case_sys_id=str(record.get("table_sys_id", "")),
            ticket_number=ticket_number,
            file_name=str(record.get("file_name", "")),
            content_type=str(record.get("content_type", "")),
            file_size=int(record.get("size_bytes", 0) or 0),
        )


# --------------------------------------------------------------------------- #
# Outbound (serialised Databricks rows)
# --------------------------------------------------------------------------- #
class CaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    sys_id: str
    ticket_number: str
    state: str
    requester: str | None = None
    opened_by: str | None = None
    lease_type: str | None = None
    entity: str | None = None
    company_code: str | None = None
    cost_centre: str | None = None
    site: str | None = None
    description: str | None = None
    short_description: str | None = None
    assignment_group: str | None = None
    created_on: str | None = None
    updated_on: str | None = None
    created_at: datetime
    updated_at: datetime


class AttachmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    case_sys_id: str
    attachment_sys_id: str
    checksum: str
    ticket_number: str
    file_name: str
    content_type: str | None = None
    file_size: int | None = None
    local_file_path: str | None = None
    blob_url: str | None = None
    processing_status: str
    error_message: str | None = None
    downloaded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ProcessingEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    correlation_id: str
    case_sys_id: str | None = None
    attachment_sys_id: str | None = None
    ticket_number: str | None = None
    status: str
    message: str | None = None
    created_at: datetime


class Cnc15Stats(BaseModel):
    total_cases: int = 0
    total_attachments: int = 0
    attachments_by_status: dict[str, int] = Field(default_factory=dict)
    total_runs: int = 0


class IngestResult(BaseModel):
    """Summary counters for one download → blob-upload ingest run.

    ``correlation_id`` ties every persisted case, attachment and processing
    event (and the top-level ``audit_log`` row) back to this run.
    """

    correlation_id: str
    dry_run: bool = False
    cases_seen: int = 0
    cases_new: int = 0
    cases_status_changed: int = 0
    cases_unchanged: int = 0
    attachments_found: int = 0
    attachments_uploaded: int = 0
    attachments_skipped_duplicate: int = 0
    errors: list[str] = Field(default_factory=list)
