"""Durable approval outbox dispatcher and serial branch worker."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, aliased

from verboflex.core.config import get_settings
from verboflex.db.session import SessionFactory
from verboflex.integrations.bitbucket.client import BitbucketHttpAdapter
from verboflex.integrations.bitbucket.writes import BitbucketWriteAdapter
from verboflex.models.branch_workflow import BranchJob
from verboflex.models.review import ReviewActivity, TranslationProposal
from verboflex.services.approval_target import refresh_approval_target
from verboflex.services.bitbucket_oauth import BitbucketOAuthService, BitbucketOAuthTokenExchange
from verboflex.services.branch_jobs import LEASE, TERMINAL, execute_branch_job, refresh_branch_pr
from verboflex.services.branch_observation import observation_due, observation_due_clause
from verboflex.worker.bounded_tasks import (
    BACKGROUND_PRIORITY,
    observation_paused,
    pause_observations,
)
from verboflex.worker.celery_app import app


async def _run(job_id: UUID) -> None:
    with SessionFactory() as s:
        row = s.get(BranchJob, job_id)
        refresh = row is not None and row.state == "open"
        check_target = row is not None and row.state == "committed"
        workflow_id = row.workflow_id if row is not None else None
        if (
            row is not None
            and (refresh or check_target)
            and (
                not observation_due(row, datetime.now(UTC)) or observation_paused(app, workflow_id)
            )
        ):
            return
    settings = get_settings()
    reads = BitbucketHttpAdapter(
        settings=settings,
        credential_leases=BitbucketOAuthService(
            settings=settings, token_exchange=BitbucketOAuthTokenExchange()
        ),
    )
    try:
        if check_target:
            outcome = await refresh_approval_target(
                SessionFactory, job_id=job_id, reads=reads, due_only=True
            )
            if outcome == "rate_limited":
                pause_observations(app, workflow_id)
        elif refresh:
            outcome = await refresh_branch_pr(
                SessionFactory,
                job_id=job_id,
                writes=BitbucketWriteAdapter(reads=reads),
                due_only=True,
            )
            if outcome == "rate_limited":
                pause_observations(app, workflow_id)
        else:
            await execute_branch_job(
                SessionFactory,
                job_id=job_id,
                reads=reads,
                writes=BitbucketWriteAdapter(reads=reads),
            )
    finally:
        await reads.aclose()


@app.task(
    name="verboflex.branch.run", acks_late=True, reject_on_worker_lost=True, ignore_result=True
)  # type: ignore[untyped-decorator]
def run_branch_job(job_id: str) -> None:
    try:
        value = UUID(job_id)
    except ValueError, TypeError:
        return
    asyncio.run(_run(value))


def dispatchable_jobs(session: Session) -> list[UUID]:
    """Only the first unfinished operation per branch can make progress."""
    now = datetime.now(UTC)
    earlier = aliased(BranchJob)
    predecessor = (
        select(earlier.id)
        .where(
            earlier.workflow_id == BranchJob.workflow_id,
            earlier.sequence < BranchJob.sequence,
            earlier.state.not_in(TERMINAL),
        )
        .exists()
    )
    # A per-proposal minute poll exhausts a shared provider budget as approvals grow.
    # Let a throttled publication resume before spending its budget on history.
    paused_publication = (
        select(earlier.id)
        .where(
            earlier.workflow_id == BranchJob.workflow_id,
            or_(earlier.retry_at.is_not(None), earlier.state.in_(("queued", "running", "sending"))),
        )
        .exists()
    )
    due = observation_due_clause(now)
    current_approval = (
        select(ReviewActivity.id)
        .join(TranslationProposal, TranslationProposal.id == ReviewActivity.proposal_id)
        .where(
            ReviewActivity.id == BranchJob.activity_id,
            ReviewActivity.proposal_version == TranslationProposal.version,
            TranslationProposal.state == "approved",
        )
        .exists()
    )
    return list(
        session.scalars(
            select(BranchJob.id)
            .where(
                or_(
                    (~predecessor)
                    & or_(BranchJob.retry_at.is_(None), BranchJob.retry_at <= now)
                    & or_(
                        BranchJob.state == "queued",
                        BranchJob.state.in_(("running", "sending"))
                        & or_(BranchJob.owner.is_(None), BranchJob.updated_at < now - LEASE),
                    ),
                    (BranchJob.state == "committed")
                    & current_approval
                    & or_(BranchJob.owner.is_(None), BranchJob.updated_at < now - LEASE)
                    & due
                    & ~paused_publication,
                    (BranchJob.state == "open")
                    & or_(BranchJob.owner.is_(None), BranchJob.updated_at < now - LEASE)
                    & due
                    & ~paused_publication,
                )
            )
            .order_by(BranchJob.state.in_(TERMINAL), BranchJob.updated_at, BranchJob.sequence)
            .limit(100)
        )
    )


@app.task(name="verboflex.branch.dispatch", ignore_result=True)  # type: ignore[untyped-decorator]
def dispatch_branch_jobs() -> int:
    from verboflex.services.branch_catalog_refresh import refresh_committed_catalogs

    refresh_committed_catalogs(SessionFactory)
    with SessionFactory() as s:
        ids = dispatchable_jobs(s)
        jobs = {
            job.id: (job.state, job.workflow_id)
            for job in s.scalars(select(BranchJob).where(BranchJob.id.in_(ids)))
        }
    sent = 0
    paused: dict[UUID, bool] = {}
    for job_id in ids:
        state, workflow_id = jobs[job_id]
        background = state in ("committed", "open")
        if background:
            if workflow_id not in paused:
                paused[workflow_id] = observation_paused(app, workflow_id)
            if paused[workflow_id]:
                continue
        result = run_branch_job.apply_async(
            args=(str(job_id),), priority=BACKGROUND_PRIORITY if background else 0
        )
        sent += result is not None
    return sent
