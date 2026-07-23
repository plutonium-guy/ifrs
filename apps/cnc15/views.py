"""HTTP routes for the CNC 15 app (auto-mounted at ``/api/cnc15``).

Read-only reporting over the Databricks-backed audit trail plus a trigger for
the ingest run. Persistence goes through :class:`~apps.cnc15.repository.Cnc15Repository`
and the download → blob flow through :class:`~scripts.cnc15_ingest.Cnc15Ingestor`.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, status

from apps.cnc15.repository import Cnc15Repository
from apps.cnc15.schemas import (
    AttachmentOut,
    CaseOut,
    Cnc15Stats,
    IngestResult,
    ProcessingEventOut,
)
from scripts.cnc15_ingest import Cnc15Ingestor

router = APIRouter()

#: Stateless gateways — safe to share across requests.
_repository = Cnc15Repository()


@router.post("/ingest", response_model=IngestResult, status_code=status.HTTP_201_CREATED)
async def ingest(
    blob_folder_root: str = "cnc15",
    triggered_by: str | None = None,
    environment: str | None = None,
    dry_run: bool = False,
) -> IngestResult:
    """Run the happy-path ingest: download CNC 15 attachments → Blob Storage.

    Every case, attachment and transition is recorded in the Databricks audit
    trail (``cnc15_processing_event`` + one ``audit_log`` row for the run). Use
    ``dry_run=true`` to exercise the full flow without the blob upload.
    """
    return await Cnc15Ingestor(repository=_repository).run(
        blob_folder_root=blob_folder_root,
        triggered_by=triggered_by,
        environment=environment,
        dry_run=dry_run,
    )


@router.get("/cases", response_model=list[CaseOut])
async def list_cases(limit: int = Query(200, ge=1, le=1000)) -> list[CaseOut]:
    rows = await _repository.list_cases(limit=limit)
    return [CaseOut.model_validate(r) for r in rows]


@router.get("/attachments", response_model=list[AttachmentOut])
async def list_attachments(
    limit: int = Query(500, ge=1, le=2000),
) -> list[AttachmentOut]:
    rows = await _repository.list_attachments(limit=limit)
    return [AttachmentOut.model_validate(r) for r in rows]


@router.get("/events", response_model=list[ProcessingEventOut])
async def list_events(
    limit: int = Query(500, ge=1, le=2000),
    correlation_id: str | None = None,
) -> list[ProcessingEventOut]:
    rows = await _repository.list_events(limit=limit, correlation_id=correlation_id)
    return [ProcessingEventOut.model_validate(r) for r in rows]


@router.get("/stats", response_model=Cnc15Stats)
async def stats() -> Cnc15Stats:
    return Cnc15Stats.model_validate(await _repository.stats())
