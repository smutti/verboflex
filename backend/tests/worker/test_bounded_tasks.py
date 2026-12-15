"""Real Redis publication ordering, duplicate suppression and lease recovery."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from celery import Task
from celery.beat import ScheduleEntry, Scheduler
from pydantic import RedisDsn

from verboflex.core.config import Settings
from verboflex.worker.bounded_tasks import (
    BACKGROUND_PRIORITY,
    HEADER,
    BoundedTask,
    broker_client,
    lease_key,
    observation_paused,
    pause_observations,
)
from verboflex.worker.celery_app import create_celery_app


@pytest.fixture
def transport():
    url = os.environ.get("VERBOFLEX_TEST_CELERY_REDIS_URL", "redis://127.0.0.1:56379/0")
    app = create_celery_app(Settings(redis_url=RedisDsn(url), service_probe_timeout_seconds=1))
    app.loader.import_default_modules()
    app.finalize()
    queue = "synthetic-bounded-" + uuid4().hex
    app.conf.task_default_queue = queue
    keys = []
    try:
        yield app, queue, keys
    finally:
        with app.connection_for_write() as connection:
            connection.default_channel.queue_delete(queue)
        with broker_client(app) as client:
            if keys:
                client.delete(*keys)
        app.close()


def take(app, queue):
    with app.connection_for_read() as connection:
        message = connection.default_channel.basic_get(queue)
        assert message is not None
        message.ack()
        return message


def complete(task, message):
    args, kwargs, _ = message.payload
    task.push_request(headers=message.headers)
    try:
        task.after_return("SUCCESS", None, message.headers["id"], args, kwargs, None)
    finally:
        task.pop_request()


def test_concurrent_dispatches_publish_one_message_and_completion_allows_next(transport):
    app, queue, keys = transport
    task = app.tasks["verboflex.branch.run"]
    assert isinstance(task, BoundedTask)
    job = str(uuid4())
    key = lease_key(task.name, [job], {})
    keys.append(key)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: task.apply_async(args=(job,)), range(24)))
    assert sum(result is not None for result in results) == 1
    message = take(app, queue)
    with broker_client(app) as client:
        assert 0 < client.ttl(key) <= 600
    assert (
        0
        < (datetime.fromisoformat(message.headers["expires"]) - datetime.now(UTC)).total_seconds()
        <= 600
    )
    complete(task, message)
    assert task.apply_async(args=(job,)) is not None
    complete(task, take(app, queue))


def test_expired_lease_recovers_and_late_completion_cannot_clear_new_owner(transport):
    app, queue, keys = transport
    task = app.tasks["verboflex.branch.run"]
    job = str(uuid4())
    key = lease_key(task.name, [job], {})
    keys.append(key)
    task.apply_async(args=(job,))
    old = take(app, queue)
    with broker_client(app) as client:
        client.expire(key, 0)
    assert task.apply_async(args=(job,)) is not None
    current = take(app, queue)
    complete(task, old)
    with broker_client(app) as client:
        assert client.get(key).decode() == current.headers[HEADER]
    complete(task, current)


def test_failed_broker_send_releases_lease_for_durable_dispatch_retry(transport, monkeypatch):
    app, queue, keys = transport
    task = app.tasks["verboflex.branch.run"]
    job = str(uuid4())
    key = lease_key(task.name, [job], {})
    keys.append(key)

    def fail(*args, **kwargs):
        raise OSError("synthetic broker failure")

    with monkeypatch.context() as patch:
        patch.setattr(Task, "apply_async", fail)
        with pytest.raises(OSError, match="synthetic broker failure"):
            task.apply_async(args=(job,))
    with broker_client(app) as client:
        assert client.get(key) is None
    assert task.apply_async(args=(job,)) is not None
    complete(task, take(app, queue))


def test_new_publication_overtakes_older_history_check_in_real_redis(transport):
    app, queue, keys = transport
    task = app.tasks["verboflex.branch.run"]
    background, publication = str(uuid4()), str(uuid4())
    keys.extend(lease_key(task.name, [job], {}) for job in (background, publication))
    task.apply_async(args=(background,), priority=BACKGROUND_PRIORITY)
    task.apply_async(args=(publication,), priority=0)
    first, second = take(app, queue), take(app, queue)
    assert first.payload[0] == [publication]
    assert second.payload[0] == [background]
    complete(task, first)
    complete(task, second)
    assert app.conf.worker_prefetch_multiplier == 1


def test_beat_coalesces_pending_ticks_and_expires_old_periodic_work(transport):
    app, queue, keys = transport
    task = app.tasks["verboflex.import.reconcile_stale_jobs"]
    keys.append(lease_key(task.name, [], {}))
    scheduler = Scheduler(app=app, lazy=True)
    entry = ScheduleEntry(name="synthetic-dispatch", task=task.name, schedule=10, app=app)
    assert scheduler.apply_async(entry, advance=False) is not None
    assert scheduler.apply_async(entry, advance=False) is None
    message = take(app, queue)
    assert message.properties["priority"] == BACKGROUND_PRIORITY
    assert (
        0
        < (datetime.fromisoformat(message.headers["expires"]) - datetime.now(UTC)).total_seconds()
        <= 60
    )
    complete(task, message)
    assert scheduler.apply_async(entry, advance=False) is not None
    complete(task, take(app, queue))


def test_provider_backoff_is_shared_by_workflow_but_does_not_block_publication(transport):
    app, queue, keys = transport
    workflow, other = uuid4(), uuid4()
    keys.append("verboflex:observation-backoff:" + str(workflow))
    assert not observation_paused(app, workflow)
    pause_observations(app, workflow)
    assert observation_paused(app, workflow)
    assert not observation_paused(app, other)
    task = app.tasks["verboflex.branch.run"]
    job = str(uuid4())
    keys.append(lease_key(task.name, [job], {}))
    assert task.apply_async(args=(job,), priority=0) is not None
    complete(task, take(app, queue))


def test_publication_dispatcher_overtakes_queued_history_work(transport):
    app, queue, keys = transport
    history = app.tasks["verboflex.branch.run"]
    dispatch = app.tasks["verboflex.branch.dispatch"]
    job = str(uuid4())
    keys.extend([lease_key(history.name, [job], {}), lease_key(dispatch.name, [], {})])
    history.apply_async(args=(job,), priority=BACKGROUND_PRIORITY)
    dispatch.apply_async()
    first, second = take(app, queue), take(app, queue)
    assert first.headers["task"] == dispatch.name
    assert first.properties["priority"] == 0
    complete(dispatch, first)
    complete(history, second)


def test_bulk_approval_dispatch_coalesces_for_longer_than_its_worker_time_limit(transport):
    app, queue, keys = transport
    task = app.tasks["verboflex.authoring.approve"]
    job = str(uuid4())
    key = lease_key(task.name, [job], {})
    keys.append(key)
    assert task.apply_async(args=(job,)) is not None
    assert task.apply_async(args=(job,)) is None
    with broker_client(app) as client:
        assert client.ttl(key) > task.time_limit
    complete(task, take(app, queue))
