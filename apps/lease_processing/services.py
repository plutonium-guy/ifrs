"""Persistence services for the lease processing app.

Thin async helpers over the :class:`~apps.lease_processing.models.LeaseJob`
SQLAlchemy model. They replace the original in-memory job store while keeping
the same call surface the views rely on, so the processing business logic
(agents, graph, Azure services) is untouched. Every helper runs its work in a
Databricks worker thread via :func:`core.db.run_db`.
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db import run_db

from apps.lease_processing.models import LeaseJob


class JobStatus(str, Enum):
    uploaded = "uploaded"
    processing = "processing"
    completed = "completed"
    failed = "failed"


async def create_job(job_id: str, file_path: str, filename: str) -> LeaseJob:
    """Create and persist a new job in the ``uploaded`` state."""

    def _work(session: Session) -> LeaseJob:
        job = LeaseJob(
            job_id=job_id,
            file_path=file_path,
            filename=filename,
            status=JobStatus.uploaded.value,
        )
        session.add(job)
        session.flush()
        session.expunge(job)
        return job

    job = await run_db(_work)
    logger.info("[LeaseJob] Created job {}", job_id)
    return job


async def get_job(job_id: str) -> Optional[LeaseJob]:
    """Return the job with ``job_id`` or ``None`` if it does not exist."""

    def _work(session: Session) -> Optional[LeaseJob]:
        job = session.scalar(select(LeaseJob).where(LeaseJob.job_id == job_id))
        if job is not None:
            session.expunge(job)
        return job

    return await run_db(_work)


async def list_jobs(limit: int = 200, offset: int = 0) -> list[LeaseJob]:
    """Return jobs ordered newest-first for the audit log."""

    def _work(session: Session) -> list[LeaseJob]:
        jobs = list(
            session.scalars(
                select(LeaseJob)
                .order_by(LeaseJob.created_at.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        for job in jobs:
            session.expunge(job)
        return jobs

    return await run_db(_work)


async def save_job(job: LeaseJob) -> None:
    """Persist mutations made to a (possibly detached) job instance."""

    def _work(session: Session) -> None:
        session.merge(job)

    await run_db(_work)
