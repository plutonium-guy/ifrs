"""CNC 15 happy-path ingest: download attachments → save to Blob Storage.

Object model
------------
* :class:`ServiceNowResponseAdapter` — isolates every assumption about the
  *shape* of the ServiceNow responses. ``apps.snow_api_utils.models`` is not in
  this checkout, so this is the single place to adjust when the real models are
  available.
* :class:`Cnc15Ingestor` — orchestrates one run. Its collaborators (repository,
  ServiceNow service, blob uploader, adapter) are constructor-injected, so the
  flow is unit-testable with fakes and holds no module-level state.
* :func:`run_ingest` — thin convenience entry point used by the API route
  (``POST /api/cnc15/ingest``) and the Azure Function timer.

Auditing happens at two levels, joined by one ``correlation_id``:

* **Run level** — the whole run is bracketed by
  :func:`apps.audit_log.services.audit_run` (one ``audit_log`` row:
  RUNNING → SUCCESS/FAILED, duration, ``records_processed``).
* **Event level** — the repository appends a ``cnc15_processing_event`` row for
  each transition.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import uuid4

from loguru import logger

from apps.audit_log.services import audit_run
from apps.cnc15.models import AttachmentStatus
from apps.cnc15.repository import CaseOutcome, CaseUpsertResult, Cnc15Repository
from apps.cnc15.schemas import AttachmentIn, CaseIn, IngestResult
from apps.snow_api_utils import services as snow_services
from apps.snow_api_utils.models import GetAttachmentIn, GetCaseIn
from apps.utils.blob_push import BlobUploader


class IngestEvent(StrEnum):
    """``cnc15_processing_event.status`` vocabulary for an ingest run."""

    RUN_STARTED = "RUN_STARTED"
    RUN_COMPLETED = "RUN_COMPLETED"
    CASE_NEW = "CASE_NEW"                       # new case ID seen
    CASE_STATUS_CHANGED = "CASE_STATUS_CHANGED"  # old case ID, state moved
    CASE_SEEN = "CASE_SEEN"                     # old case ID, state unchanged
    SKIPPED_DUPLICATE = "ATTACHMENT_SKIPPED_DUPLICATE"


class ServiceNowResponseAdapter:
    """Isolates every assumption about the ServiceNow response shape.

    Adjust the key tuples / methods here (only) once
    ``apps.snow_api_utils.models`` is present and the real shape is known.
    """

    RECORD_KEYS: tuple[str, ...] = ("result", "records", "data")
    CONTENT_KEYS: tuple[str, ...] = ("content", "data", "file_content", "body", "base64")

    def records(self, response: Any) -> list[dict]:
        """Pull the list of raw records out of a ``CaseApiResponse``."""
        for attr in self.RECORD_KEYS:
            value = getattr(response, attr, None)
            if isinstance(value, list):
                return value
        return response if isinstance(response, list) else []

    def attachment_content(self, record: dict) -> str | None:
        """Return the Base64 file content carried on an attachment record."""
        for key in self.CONTENT_KEYS:
            value = record.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return None

    def build_attachment_request(self, case: CaseIn) -> GetAttachmentIn:
        """Build the getattachment request for a case (keyed by case number)."""
        return GetAttachmentIn(case_number=case.ticket_number)


@dataclass
class _RunContext:
    """Mutable state threaded through one ingest run."""

    correlation_id: str
    result: IngestResult
    blob_folder_root: str
    dry_run: bool


class Cnc15Ingestor:
    """Downloads CNC 15 attachments and uploads them to Blob Storage, fully audited.

    Collaborators are injectable for testing::

        Cnc15Ingestor(
            repository=FakeRepo(),
            snow_service=fake_snow,
            uploader=FakeUploader(),
        )
    """

    def __init__(
        self,
        *,
        repository: Cnc15Repository | None = None,
        adapter: ServiceNowResponseAdapter | None = None,
        uploader: BlobUploader | None = None,
        snow_service: Any = snow_services,
    ) -> None:
        self._repo = repository or Cnc15Repository()
        self._adapter = adapter or ServiceNowResponseAdapter()
        self._uploader = uploader
        self._uploader_ready = False
        self._snow = snow_service

    # --- public API ---------------------------------------------------------
    async def run(
        self,
        *,
        correlation_id: str | None = None,
        blob_folder_root: str = "cnc15",
        triggered_by: str | None = None,
        environment: str | None = None,
        dry_run: bool = False,
    ) -> IngestResult:
        """Fetch CNC 15 cases, download each attachment and upload it to Blob."""
        correlation_id = correlation_id or uuid4().hex
        ctx = _RunContext(
            correlation_id=correlation_id,
            result=IngestResult(correlation_id=correlation_id, dry_run=dry_run),
            blob_folder_root=blob_folder_root,
            dry_run=dry_run,
        )
        logger.info("[cnc15.ingest] Starting ingest run {}", correlation_id)

        # Run-level audit row (RUNNING → SUCCESS/FAILED, with duration + counts).
        async with audit_run(
            process_id=correlation_id,
            process_name="cnc15_ingest",
            triggered_by=triggered_by,
            environment=environment,
        ) as run:
            await self._repo.log_event(
                correlation_id, IngestEvent.RUN_STARTED, message=f"dry_run={dry_run}"
            )

            cases_response = await self._snow.get_case(GetCaseIn())
            for case_record in self._adapter.records(cases_response):
                await self._process_case(case_record, ctx)

            run.succeed(
                output_state=ctx.result.model_dump(),
                records_processed=ctx.result.attachments_uploaded,
            )
            await self._repo.log_event(
                correlation_id, IngestEvent.RUN_COMPLETED, message=self._summary(ctx.result)
            )

        logger.success(
            "[cnc15.ingest] Ingest {} complete: {}", correlation_id, self._summary(ctx.result)
        )
        return ctx.result

    # --- per-case -----------------------------------------------------------
    async def _process_case(self, case_record: dict, ctx: _RunContext) -> None:
        case = CaseIn.from_servicenow_record(case_record)

        # New case ID -> first sighting. Old case ID -> also check whether its
        # ServiceNow status moved since we last saw it. Either way we go on to
        # (re)scan its attachments below.
        upsert = await self._repo.upsert_case(case)
        ctx.result.cases_seen += 1
        event, detail = self._classify_case(upsert, case, ctx.result)
        await self._repo.log_event(
            ctx.correlation_id,
            event,
            message=detail,
            case_sys_id=case.sys_id,
            ticket_number=case.ticket_number,
        )

        # A case can carry multiple attachments — process each independently.
        # Dedup on (case, attachment, checksum) means a returning (old) case only
        # uploads genuinely new attachments and skips ones already sent.
        attachments_response = await self._snow.get_attachment(
            self._adapter.build_attachment_request(case)
        )
        for att_record in self._adapter.records(attachments_response):
            await self._process_attachment(case, att_record, ctx)

    @staticmethod
    def _classify_case(
        upsert: CaseUpsertResult, case: CaseIn, result: IngestResult
    ) -> tuple[str, str]:
        """Map a case outcome to (event, detail) and bump the matching counter."""
        if upsert.outcome == CaseOutcome.NEW:
            result.cases_new += 1
            return IngestEvent.CASE_NEW, f"state={case.state}"
        if upsert.outcome == CaseOutcome.STATUS_CHANGED:
            result.cases_status_changed += 1
            return IngestEvent.CASE_STATUS_CHANGED, f"{upsert.previous_state} -> {case.state}"
        result.cases_unchanged += 1
        return IngestEvent.CASE_SEEN, f"state={case.state}"

    # --- per-attachment -----------------------------------------------------
    async def _process_attachment(
        self, case: CaseIn, att_record: dict, ctx: _RunContext
    ) -> None:
        attachment = AttachmentIn.from_servicenow_record(att_record, case.ticket_number)
        attachment.case_sys_id = attachment.case_sys_id or case.sys_id
        ctx.result.attachments_found += 1

        payload = self._adapter.attachment_content(att_record)
        if not payload:
            logger.warning(
                "[cnc15.ingest] No content for attachment {} on {} — skipping",
                attachment.file_name,
                case.ticket_number,
            )
            return

        content = self._decode(payload, attachment, case)
        # Checksum the decoded bytes; it is part of the dedup natural key.
        attachment.checksum = hashlib.sha256(content).hexdigest()
        attachment.file_size = attachment.file_size or len(content)

        # Skip anything already uploaded on a prior run (idempotent re-runs).
        if await self._repo.is_duplicate(
            attachment.case_sys_id, attachment.attachment_sys_id, attachment.checksum
        ):
            ctx.result.attachments_skipped_duplicate += 1
            await self._repo.log_event(
                ctx.correlation_id,
                IngestEvent.SKIPPED_DUPLICATE,
                message=f"file={attachment.file_name}",
                case_sys_id=attachment.case_sys_id,
                attachment_sys_id=attachment.attachment_sys_id,
                ticket_number=case.ticket_number,
            )
            return

        if ctx.dry_run:
            attachment.processing_status = AttachmentStatus.DOWNLOADED
        else:
            attachment.blob_url = await self._upload(content, case, attachment, ctx)
            attachment.processing_status = AttachmentStatus.UPLOADED_TO_BLOB

        await self._repo.upsert_attachment(attachment)
        ctx.result.attachments_uploaded += 1
        await self._repo.log_event(
            ctx.correlation_id,
            attachment.processing_status,
            message=f"file={attachment.file_name} blob={attachment.blob_url or '-'}",
            case_sys_id=attachment.case_sys_id,
            attachment_sys_id=attachment.attachment_sys_id,
            ticket_number=case.ticket_number,
        )

    # --- helpers ------------------------------------------------------------
    @staticmethod
    def _decode(payload: str, attachment: AttachmentIn, case: CaseIn) -> bytes:
        try:
            return base64.b64decode(payload.strip(), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(
                f"Invalid Base64 for attachment {attachment.file_name} "
                f"on {case.ticket_number}"
            ) from exc

    async def _upload(
        self, content: bytes, case: CaseIn, attachment: AttachmentIn, ctx: _RunContext
    ) -> str:
        uploader = await self._ensure_uploader()
        blob_folder = (
            f"{ctx.blob_folder_root}/{case.ticket_number}/{attachment.attachment_sys_id}"
        )
        # Blob SDK is synchronous — run it off the event loop.
        return await asyncio.to_thread(
            uploader.upload_data,
            content,
            attachment.file_name,
            blob_folder,
            attachment.content_type or "application/octet-stream",
        )

    async def _ensure_uploader(self) -> BlobUploader:
        """Lazily build the uploader and verify the container once per run."""
        if self._uploader is None:
            self._uploader = BlobUploader()
        if not self._uploader_ready:
            await asyncio.to_thread(self._uploader.ensure_container)
            self._uploader_ready = True
        return self._uploader

    @staticmethod
    def _summary(r: IngestResult) -> str:
        return (
            f"cases={r.cases_seen} (new={r.cases_new} "
            f"changed={r.cases_status_changed} unchanged={r.cases_unchanged}) "
            f"found={r.attachments_found} uploaded={r.attachments_uploaded} "
            f"skipped={r.attachments_skipped_duplicate}"
        )


async def run_ingest(**kwargs: Any) -> IngestResult:
    """Convenience entry point — one run of :class:`Cnc15Ingestor`.

    Used by the API route (``POST /api/cnc15/ingest``) and the Azure Function
    timer. Accepts the same keyword arguments as :meth:`Cnc15Ingestor.run`.
    """
    return await Cnc15Ingestor().run(**kwargs)
