"""Databricks-backed persistence for the CNC 15 app.

:class:`Cnc15Repository` is a small data-access object (repository) over the
CNC 15 SQLAlchemy models. It supersedes the earlier module-level service
functions so the persistence surface is one cohesive, injectable object —
callers hold a repository instance instead of importing loose functions, which
also makes it trivial to substitute a fake in tests.

Databricks/Delta has no ``INSERT ... ON CONFLICT``, so the upserts are
read-modify-write within a single session (the pattern
``apps.audit_log.services`` uses): look the row up by its natural key, mutate it
if present, otherwise insert. Every method runs its unit of work in a Databricks
worker thread via :func:`core.db.run_db`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db import run_db

from apps.cnc15.models import (
    TERMINAL_SUCCESS_STATUSES,
    Cnc15Attachment,
    Cnc15Case,
    Cnc15ProcessingEvent,
)
from apps.cnc15.schemas import AttachmentIn, CaseIn


class CaseOutcome(StrEnum):
    """How an incoming ServiceNow case related to what we already had."""

    NEW = "NEW"                      # first time this case ID (sys_id) is seen
    STATUS_CHANGED = "STATUS_CHANGED"  # known case whose ServiceNow state moved
    UNCHANGED = "UNCHANGED"          # known case, same state


@dataclass
class CaseUpsertResult:
    """Result of :meth:`Cnc15Repository.upsert_case` — lets the caller branch on
    new vs. existing cases and react to a ServiceNow status transition."""

    case: Cnc15Case
    outcome: CaseOutcome
    previous_state: str | None


class Cnc15Repository:
    """Persistence gateway for CNC 15 cases, attachments and processing events."""

    @staticmethod
    def _utcnow() -> datetime:
        return datetime.now(timezone.utc)

    # --- cases --------------------------------------------------------------
    async def upsert_case(self, case: CaseIn) -> CaseUpsertResult:
        """Insert a new case, or update an existing one in place, reporting
        whether it was newly seen and whether its ServiceNow ``state`` changed.

        * A ``sys_id`` never seen before        -> ``CaseOutcome.NEW``.
        * A known ``sys_id`` with a new ``state`` -> ``CaseOutcome.STATUS_CHANGED``.
        * A known ``sys_id``, same ``state``     -> ``CaseOutcome.UNCHANGED``.
        """

        def _work(session: Session) -> CaseUpsertResult:
            row = session.scalar(
                select(Cnc15Case).where(Cnc15Case.sys_id == case.sys_id)
            )
            if row is None:
                outcome = CaseOutcome.NEW
                previous_state = None
                row = Cnc15Case(sys_id=case.sys_id)
                session.add(row)
            else:
                # Capture the stored state BEFORE the update overwrites it.
                previous_state = row.state
                outcome = (
                    CaseOutcome.STATUS_CHANGED
                    if previous_state != case.state
                    else CaseOutcome.UNCHANGED
                )
            for key, value in case.model_dump(exclude={"sys_id"}).items():
                setattr(row, key, value)
            session.flush()
            session.expunge(row)
            return CaseUpsertResult(
                case=row, outcome=outcome, previous_state=previous_state
            )

        result = await run_db(_work)
        transition = (
            f" ({result.previous_state} -> {case.state})"
            if result.outcome == CaseOutcome.STATUS_CHANGED
            else ""
        )
        logger.info(
            "[cnc15] Case {} ({}) -> {}{}",
            case.ticket_number,
            case.sys_id,
            result.outcome,
            transition,
        )
        return result

    async def list_cases(self, limit: int = 200) -> list[Cnc15Case]:
        def _work(session: Session) -> list[Cnc15Case]:
            rows = list(
                session.scalars(
                    select(Cnc15Case)
                    .order_by(Cnc15Case.updated_at.desc())
                    .limit(limit)
                )
            )
            for row in rows:
                session.expunge(row)
            return rows

        return await run_db(_work)

    # --- attachments / duplicate detection ----------------------------------
    async def is_duplicate(
        self, case_sys_id: str, attachment_sys_id: str, checksum: str
    ) -> bool:
        """Return ``True`` if this (case, attachment, checksum) triple already
        reached a terminal success state on a prior run."""

        def _work(session: Session) -> bool:
            stmt = (
                select(Cnc15Attachment.id)
                .where(
                    Cnc15Attachment.case_sys_id == case_sys_id,
                    Cnc15Attachment.attachment_sys_id == attachment_sys_id,
                    Cnc15Attachment.checksum == checksum,
                    Cnc15Attachment.processing_status.in_(TERMINAL_SUCCESS_STATUSES),
                )
                .limit(1)
            )
            return session.scalar(stmt) is not None

        return await run_db(_work)

    async def upsert_attachment(self, attachment: AttachmentIn) -> Cnc15Attachment:
        """Insert the attachment, or update it in place on its natural key
        (``case_sys_id``, ``attachment_sys_id``, ``checksum``)."""

        def _work(session: Session) -> Cnc15Attachment:
            checksum = attachment.checksum or ""
            row = session.scalar(
                select(Cnc15Attachment).where(
                    Cnc15Attachment.case_sys_id == attachment.case_sys_id,
                    Cnc15Attachment.attachment_sys_id == attachment.attachment_sys_id,
                    Cnc15Attachment.checksum == checksum,
                )
            )
            if row is None:
                row = Cnc15Attachment(
                    case_sys_id=attachment.case_sys_id,
                    attachment_sys_id=attachment.attachment_sys_id,
                    checksum=checksum,
                )
                session.add(row)
            data = attachment.model_dump(
                exclude={"case_sys_id", "attachment_sys_id", "checksum"}
            )
            for key, value in data.items():
                setattr(row, key, value)
            # Only stamp the download time once the attachment actually reached a
            # downloaded/uploaded state — a merely "found" row has not been fetched.
            if attachment.processing_status in TERMINAL_SUCCESS_STATUSES:
                row.downloaded_at = self._utcnow()
            session.flush()
            session.expunge(row)
            return row

        row = await run_db(_work)
        logger.info(
            "[cnc15] Upserted attachment {} ({}) status={}",
            attachment.file_name,
            attachment.attachment_sys_id,
            attachment.processing_status,
        )
        return row

    async def list_attachments(self, limit: int = 500) -> list[Cnc15Attachment]:
        def _work(session: Session) -> list[Cnc15Attachment]:
            rows = list(
                session.scalars(
                    select(Cnc15Attachment)
                    .order_by(Cnc15Attachment.downloaded_at.desc())
                    .limit(limit)
                )
            )
            for row in rows:
                session.expunge(row)
            return rows

        return await run_db(_work)

    # --- processing events (audit trail) ------------------------------------
    async def log_event(
        self,
        correlation_id: str,
        status: str,
        message: str = "",
        case_sys_id: str | None = None,
        attachment_sys_id: str | None = None,
        ticket_number: str | None = None,
    ) -> Cnc15ProcessingEvent:
        def _work(session: Session) -> Cnc15ProcessingEvent:
            row = Cnc15ProcessingEvent(
                correlation_id=correlation_id,
                case_sys_id=case_sys_id,
                attachment_sys_id=attachment_sys_id,
                ticket_number=ticket_number,
                status=str(status),
                message=message or None,
            )
            session.add(row)
            session.flush()
            session.expunge(row)
            return row

        return await run_db(_work)

    async def list_events(
        self, limit: int = 500, correlation_id: str | None = None
    ) -> list[Cnc15ProcessingEvent]:
        def _work(session: Session) -> list[Cnc15ProcessingEvent]:
            stmt = select(Cnc15ProcessingEvent)
            if correlation_id:
                stmt = stmt.where(
                    Cnc15ProcessingEvent.correlation_id == correlation_id
                )
            stmt = stmt.order_by(Cnc15ProcessingEvent.created_at.desc()).limit(limit)
            rows = list(session.scalars(stmt))
            for row in rows:
                session.expunge(row)
            return rows

        return await run_db(_work)

    # --- reporting ----------------------------------------------------------
    async def stats(self) -> dict:
        """Aggregate counters for dashboards / the execution summary."""

        def _work(session: Session) -> dict:
            total_cases = (
                session.scalar(select(func.count()).select_from(Cnc15Case)) or 0
            )
            total_attachments = (
                session.scalar(select(func.count()).select_from(Cnc15Attachment)) or 0
            )
            by_status = {
                status: count
                for status, count in session.execute(
                    select(
                        Cnc15Attachment.processing_status, func.count()
                    ).group_by(Cnc15Attachment.processing_status)
                ).all()
            }
            total_runs = (
                session.scalar(
                    select(
                        func.count(func.distinct(Cnc15ProcessingEvent.correlation_id))
                    )
                )
                or 0
            )
            return {
                "total_cases": total_cases,
                "total_attachments": total_attachments,
                "attachments_by_status": by_status,
                "total_runs": total_runs,
            }

        return await run_db(_work)
