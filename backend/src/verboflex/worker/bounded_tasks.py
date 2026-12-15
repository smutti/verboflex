"""Bound duplicate durable-dispatch messages without making Redis the source of truth."""

import hashlib
import json
import logging
from typing import Any
from uuid import uuid4

from celery import Task  # type: ignore[import-untyped]
from redis import Redis
from redis.exceptions import RedisError

PERIODIC_TASKS = frozenset(
    {
        "verboflex.authoring.dispatch",
        "verboflex.branch.dispatch",
        "verboflex.screenshot.reconcile",
        "verboflex.submission.dispatch_pending",
        "verboflex.preview.reconcile_stale_jobs",
        "verboflex.import.reconcile_stale_jobs",
        "verboflex.mcp.cleanup",
    }
)
PUBLICATION_DISPATCH_TASKS = frozenset(
    {
        "verboflex.branch.dispatch",
        "verboflex.authoring.dispatch",
        "verboflex.submission.dispatch_pending",
    }
)
BACKGROUND_PRIORITY = 9
HEADER = "verboflex_dispatch_lease"
_RELEASE = (
    "if redis.call('GET',KEYS[1])==ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0"
)
logger = logging.getLogger(__name__)


def broker_client(application: Any) -> Redis:
    return Redis.from_url(
        str(application.conf.broker_url),
        socket_connect_timeout=application.conf.broker_connection_timeout,
        socket_timeout=application.conf.broker_connection_timeout,
    )


def lease_key(name: str, args: Any, kwargs: Any) -> str:
    identity = json.dumps([name, args or [], kwargs or {}], sort_keys=True, separators=(",", ":"))
    return "verboflex:dispatch:" + hashlib.sha256(identity.encode()).hexdigest()


def observation_paused(application: Any, workflow_id: object) -> bool:
    with broker_client(application) as client:
        return bool(client.exists("verboflex:observation-backoff:" + str(workflow_id)))


def pause_observations(application: Any, workflow_id: object) -> None:
    """One throttled history check pauses sibling checks, never publication jobs."""
    with broker_client(application) as client:
        client.set("verboflex:observation-backoff:" + str(workflow_id), "1", ex=3600)


class BoundedTask(Task):  # type: ignore[misc]
    """Coalesce pending durable jobs; expired leases recover crashes and uncertain sends."""

    abstract = True

    def apply_async(self, args: Any = None, kwargs: Any = None, **options: Any) -> Any:
        if self.name in PERIODIC_TASKS:
            ttl = 60
            options.setdefault(
                "priority", 0 if self.name in PUBLICATION_DISPATCH_TASKS else BACKGROUND_PRIORITY
            )
        elif self.name in {"verboflex.branch.run", "verboflex.authoring.approve"}:
            ttl = max(600, int(self.time_limit or 0) + 60)
        else:
            ttl = 0
        if not ttl or self.app.conf.task_always_eager:
            return super().apply_async(args, kwargs, **options)
        key, token = lease_key(self.name, args, kwargs), uuid4().hex
        with broker_client(self.app) as client:
            if not client.set(key, token, nx=True, ex=ttl):
                return None
        headers = dict(options.pop("headers", None) or {})
        headers[HEADER] = token
        options["expires"] = ttl
        try:
            return super().apply_async(args, kwargs, headers=headers, **options)
        except Exception:
            try:
                with broker_client(self.app) as client:
                    client.eval(_RELEASE, 1, key, token)
            except RedisError:
                logger.warning("Could not release a failed dispatch lease")
            raise

    def after_return(
        self, status: str, retval: Any, task_id: str, args: Any, kwargs: Any, einfo: Any
    ) -> None:
        token = (self.request.headers or {}).get(HEADER)
        if isinstance(token, str):
            try:
                with broker_client(self.app) as client:
                    client.eval(_RELEASE, 1, lease_key(self.name, args, kwargs), token)
            except RedisError:
                # The durable dispatcher can retry after the bounded lease expires.
                logger.warning("Could not release a completed dispatch lease")
        super().after_return(status, retval, task_id, args, kwargs, einfo)
