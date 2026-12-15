"""Shared due-time policy for dispatch and atomic history-observation claims."""

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from verboflex.models.branch_workflow import BranchJob


def observation_due(job: BranchJob, now: datetime) -> bool:
    interval = timedelta(hours=1) if job.error_code == "rate_limited" else timedelta(minutes=15)
    return job.updated_at < now - interval


def observation_due_clause(now: datetime) -> ColumnElement[bool]:
    return (BranchJob.updated_at < now - timedelta(minutes=15)) & or_(
        BranchJob.error_code.is_(None),
        BranchJob.error_code != "rate_limited",
        BranchJob.updated_at < now - timedelta(hours=1),
    )


def publication_pending_clause(terminal_states: tuple[str, ...]) -> ColumnElement[bool]:
    """Reserve the shared provider for runnable writes, not permanently blocked backlogs."""
    candidate, predecessor = aliased(BranchJob), aliased(BranchJob)
    blocked_by_predecessor = (
        select(predecessor.id)
        .where(
            predecessor.workflow_id == candidate.workflow_id,
            predecessor.sequence < candidate.sequence,
            predecessor.state.not_in(terminal_states),
        )
        .correlate(candidate)
        .exists()
    )
    return (
        select(candidate.id)
        .where(
            or_(
                candidate.state.in_(("running", "sending")),
                (candidate.state == "queued") & ~blocked_by_predecessor,
            )
        )
        .exists()
    )
