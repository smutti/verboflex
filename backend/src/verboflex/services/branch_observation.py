"""Shared due-time policy for dispatch and atomic history-observation claims."""

from datetime import datetime, timedelta

from sqlalchemy import or_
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
