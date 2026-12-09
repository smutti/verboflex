"""Product permissions, database-only HTTP intake and explicit PR publication."""

from uuid import uuid4

import pytest
from sqlalchemy import select

from tests.api.test_submission_reviews import review_api as review_api
from tests.integration.test_branch_workflow import Remote, approve, republish, run
from tests.integration.test_preview_jobs import clean_preview_database as clean_preview_database
from tests.integration.test_preview_jobs import preview_session_factory as preview_session_factory
from tests.legacy_product_fixtures import mirror_fixture_role
from verboflex.models.branch_workflow import BranchJob
from verboflex.models.role import Role
from verboflex.models.user import User


def configure(client, seed):
    url = f"/api/v1/products/{seed.product_id}/branch-workflow"
    response = client.put(
        url,
        json={
            "mapping_id": str(seed.mapping_id),
            "work_branch": "feature/translations",
            "target_branch": "main",
        },
    )
    assert response.status_code == 200, response.text
    return url


def test_reviewer_is_project_wide_and_required_before_opening(review_api):
    from verboflex.models.product import Product

    client, seed, _, factory = review_api
    settings = f"/api/v1/admin/products/{seed.product_id}/pull-request-reviewer"
    with factory.begin() as session:
        product = session.get_one(Product, seed.product_id)
        product.pr_reviewer_name = product.pr_reviewer_uuid = None
    assert client.get(settings).json() == {"reviewer": None}
    url = configure(client, seed)
    remote = Remote(seed, factory)
    job = approve(factory, seed, "Synthetic change")
    assert run(factory, remote, job) == ("committed", None)
    assert client.get(url).json()["can_create_pr"] is False
    blocked = client.post(url + "/pull-request")
    assert blocked.status_code == 409 and blocked.json()["detail"] == "reviewer_required"
    reviewer = {"name": "Fixture person", "uuid": str(uuid4())}
    assert client.put(settings, json={**reviewer, "uuid": "no-account"}).status_code == 422
    assert client.put(settings, json={**reviewer, "name": "   "}).status_code == 422
    assert client.put(settings, json=reviewer).json() == {"reviewer": reviewer}
    assert client.get(settings).json() == {"reviewer": reviewer}
    assert client.get(url).json()["pr_reviewer_name"] == reviewer["name"]
    assert client.get(url).json()["can_create_pr"]
    assert client.post(url + "/pull-request").status_code == 202
    with factory() as session:
        pr = session.scalars(select(BranchJob).where(BranchJob.kind == "pull_request")).one().id
    assert run(factory, remote, pr) == ("open", None)
    assert str(remote.prs[0].reviewer_uuid) == reviewer["uuid"]
    assert (
        client.put(settings, json={"name": "Replacement", "uuid": str(uuid4())}).status_code == 200
    )
    assert client.post(url + "/pull-request").json()["open_pr_url"]
    assert len(remote.prs) == 1


def test_only_admins_can_set_the_project_reviewer(review_api):
    from verboflex.auth.principal import Principal, get_current_principal
    from verboflex.main import app
    from verboflex.schemas.users import RoleName

    client, seed, _, _ = review_api
    settings = f"/api/v1/admin/products/{seed.product_id}/pull-request-reviewer"
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        seed.actor_id,
        "review@example.test",
        "Project reviewer",
        (RoleName.PRODUCT_MANAGER_REVIEWER,),
        False,
    )
    assert client.get(settings).status_code == 403
    assert client.put(settings, json={"name": "Someone", "uuid": str(uuid4())}).status_code == 403


def test_api_configure_approve_history_then_explicit_pr(review_api):
    client, seed, sent, factory = review_api
    url = configure(client, seed)
    remote = Remote(seed, factory)
    assert (
        client.get(f"/api/v1/translations/{seed.value_ids[0]}").json()["approval_commits_enabled"]
        is True
    )
    job_id = approve(factory, seed, "Sintetica")
    waiting = client.get(url).json()
    assert waiting["items"][0]["state"] == "queued"
    assert waiting["waiting_changes"] == 1
    assert waiting["can_create_pr"] is False
    assert client.post(url + "/pull-request").status_code == 409
    assert run(factory, remote, job_id) == ("committed", None)
    ready = client.get(url).json()
    assert ready["can_create_pr"] is True
    assert ready["items"][0]["commit_url"].startswith("https://bitbucket.org/")
    assert "authority" not in str(ready) and "intent" not in str(ready)
    result = client.post(url + "/pull-request")
    assert result.status_code == 202, result.text
    assert result.json()["creating_pr"] is True
    assert result.json()["items"][0]["kind"] == "pull_request"
    assert result.json()["items"][0]["state"] == "queued"
    assert remote.prs == []  # HTTP must not call Bitbucket.
    assert sent == []  # No legacy submission job.
    duplicate = client.post(url + "/pull-request")
    assert duplicate.status_code == 409
    with factory() as s:
        assert len(list(s.scalars(select(BranchJob).where(BranchJob.kind == "pull_request")))) == 1


def test_publication_status_includes_older_open_pr_and_blocker_on_every_page(review_api):
    client, seed, _, factory = review_api
    url = configure(client, seed)
    first = approve(factory, seed, "Synthetic")
    with factory.begin() as session:
        job = session.get_one(BranchJob, first)
        job.state, job.error_code = "blocked", "provider_unavailable"
        fields = dict(workflow_id=job.workflow_id, actor_id=job.actor_id, membership=job.membership)
        link = "https://bitbucket.org/example/catalog/pull-requests/1"
        session.add(
            BranchJob(
                **fields, kind="pull_request", label="Pull request", state="open", pr_url=link
            )
        )
        for _ in range(60):
            session.add(BranchJob(**fields, kind="commit", label="Waiting", state="queued"))
    current = client.get(url).json()
    assert len(current["items"]) == 50
    assert all(item["state"] == "queued" for item in current["items"])
    for data in [current, client.get(url, params={"before": current["next_before"]}).json()]:
        assert data["open_pr_url"] == link
        assert data["blocked_change"]["id"] == str(first)
        assert data["waiting_changes"] == 60
        assert not data["creating_pr"] and not data["can_create_pr"]


def test_waiting_deadline_is_visible_when_the_change_is_on_an_older_page(review_api):
    from datetime import UTC, datetime, timedelta

    client, seed, _, factory = review_api
    url = configure(client, seed)
    first = approve(factory, seed, "Synthetic")
    deadline = datetime.now(UTC) + timedelta(hours=1)
    with factory.begin() as session:
        job = session.get_one(BranchJob, first)
        job.retry_at, job.error_code = deadline, "rate_limited"
        for _ in range(51):
            session.add(
                BranchJob(
                    workflow_id=job.workflow_id,
                    actor_id=job.actor_id,
                    membership=job.membership,
                    kind="commit",
                    label="Waiting",
                    state="queued",
                )
            )
    data = client.get(url).json()
    assert not any(item["id"] == str(first) for item in data["items"])
    assert datetime.fromisoformat(data["publication_retry_at"]) == deadline
    assert data["waiting_changes"] == 52 and data["blocked_change"] is None
    assert not data["can_create_pr"]


def test_incompatible_mapping_reports_catalog_change_including_legacy_blocked_job(review_api):
    from dataclasses import replace
    from uuid import uuid4

    from tests.integration.test_writeback_authority import _run
    from verboflex.services.submission_codec import (
        decode_approval_snapshot,
        encode_approval_snapshot,
    )

    client, seed, _, factory = review_api
    url = configure(client, seed)
    remote = Remote(seed, factory)
    job_id = approve(factory, seed, "Synthetic older approval")
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    with factory.begin() as session:
        job = session.get_one(BranchJob, job_id)
        captured = decode_approval_snapshot(job.authority)
        job.authority = encode_approval_snapshot(
            replace(
                captured, mappings=tuple(replace(m, mapping_id=uuid4()) for m in captured.mappings)
            )
        )
    assert run(factory, remote, job_id) == ("blocked", "import_changed")
    with factory.begin() as session:
        session.get_one(BranchJob, job_id).error_code = "authority_changed"
    status = client.get(url).json()
    assert (
        status["blocked_change"]["error_code"]
        == status["items"][0]["error_code"]
        == "import_changed"
    )
    with factory() as session:
        assert session.get_one(BranchJob, job_id).error_code == "authority_changed"
    assert not remote.commits and not remote.prs


def test_equivalent_import_does_not_leave_a_false_publication_blocker(review_api):
    from tests.integration.test_writeback_authority import _run

    client, seed, _, factory = review_api
    url = configure(client, seed)
    remote = Remote(seed, factory)
    job = approve(factory, seed, "Still approved")
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    assert run(factory, remote, job) == ("committed", None)
    status = client.get(url).json()
    assert status["blocked_change"] is None and status["waiting_changes"] == 0
    assert status["items"][0]["state"] == "committed"
    assert len(remote.commits) == 1 and not remote.prs


def test_all_http_projections_include_verified_target_status(review_api):
    from pydantic import SecretStr

    from tests.integration.test_approval_target import check, target_at
    from verboflex.core.config import Settings, get_settings
    from verboflex.main import app

    client, seed, _, factory = review_api
    app.dependency_overrides[get_settings] = lambda: Settings(
        jwt_secret_key=SecretStr("synthetic-target-status-signing-key" * 2)
    )
    configure(client, seed)
    remote = Remote(seed, factory)
    job = approve(factory, seed, "Approved translation")
    run(factory, remote, job)
    target_at(remote, remote.head)
    check(factory, remote, job)
    group_url = f"/api/v1/translations/{seed.value_ids[0]}"
    detail = client.get(group_url).json()
    assert detail["pending_change"]["target_integrated"] is True
    assert detail["pending_change"]["target_branch"] == "main"
    response = client.get(f"/api/v1/translations?product_id={seed.product_id}&language=it")
    assert response.status_code == 200, response.text
    summaries = response.json()
    assert summaries["items"][0]["pending_change"]["target_integrated"] is True
    # A new approval returns the target immediately in the mutation response,
    # before any commit or background presence check.
    rejected = client.post(
        group_url + "/proposal/state",
        json={
            "expected_version": detail["pending_change"]["version"],
            "target_state": "draft",
        },
    ).json()
    approved = client.post(
        group_url + "/proposal/state",
        json={
            "expected_version": rejected["version"],
            "target_state": "approved",
        },
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["target_branch"] == "main"
    assert approved.json()["target_integrated"] is False


@pytest.mark.parametrize("role", ["translator", "viewer"])
def test_readers_cannot_publish_or_configure(review_api, role):
    client, seed, _, factory = review_api
    url = configure(client, seed)
    with factory.begin() as s:
        s.get(User, seed.actor_id).roles = [s.scalar(select(Role).where(Role.name == role))]
        mirror_fixture_role(s, seed.actor_id)
    assert client.get(url).status_code == 200
    assert client.get(url).json()["can_publish"] is False
    assert client.post(url + "/pull-request").status_code == 403
    assert client.post(url + f"/jobs/{uuid4()}/retry").status_code == 403
    assert (
        client.put(
            url,
            json={
                "mapping_id": str(seed.mapping_id),
                "work_branch": "feature/translations",
                "target_branch": "main",
            },
        ).status_code
        == 403
    )


def test_rejects_foreign_and_dangerous_configuration(review_api):
    client, seed, _, _ = review_api
    url = f"/api/v1/products/{seed.product_id}/branch-workflow"
    for branch in ("main", "../main", "work.lock", "feature//work", 'feature/a"b'):
        result = client.put(
            url,
            json={
                "mapping_id": str(seed.mapping_id),
                "work_branch": branch,
                "target_branch": "main",
            },
        )
        assert result.status_code == 409
    assert client.get(f"/api/v1/products/{uuid4()}/branch-workflow").status_code == 404
    result = client.put(
        url,
        json={
            "mapping_id": str(uuid4()),
            "work_branch": "feature/translations",
            "target_branch": "main",
        },
    )
    assert result.status_code == 409


def test_import_branch_can_also_receive_approvals(review_api):
    client, seed, sent, _ = review_api
    response = client.put(
        f"/api/v1/products/{seed.product_id}/branch-workflow",
        json={
            "mapping_id": str(seed.mapping_id),
            "work_branch": "main",
            "target_branch": "stable/v7",
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["available_mappings"][0]["source_branch"] == data["work_branch"] == "main"
    assert data["target_branch"] == "stable/v7" and not data["items"] and not sent


@pytest.mark.parametrize("blocker", [None, "queued", "committed", "file", "target", "foreign"])
def test_rebind_replaced_source_only_without_retained_history(review_api, blocker):
    from uuid import UUID

    from verboflex.models.audit import AuditEntry
    from verboflex.models.branch_workflow import BranchFile, BranchWorkflow
    from verboflex.models.product import Product

    client, seed, sent, factory = review_api
    url = configure(client, seed)
    workflow_id = client.get(url).json()["workflow_id"]
    if blocker in ("queued", "committed"):
        job = approve(factory, seed, "Retained approval")
        if blocker == "committed":
            assert run(factory, Remote(seed, factory), job)[0] == "committed"
    with factory.begin() as session:
        row = session.get_one(BranchWorkflow, UUID(workflow_id))
        if blocker == "file":
            session.add(
                BranchFile(
                    workflow_id=row.id,
                    path="catalog.xml",
                    baseline_sha256="a" * 64,
                    content_sha256="b" * 64,
                    edits=b"retained",
                )
            )
        if blocker == "foreign":
            other = Product(display_name="Other product", name_key="other product")
            session.add(other)
            session.flush()
            row.product_id = other.id
    mapping_id = republish(factory, seed, source_branch="feature/translations")[0]
    body = {
        "mapping_id": str(mapping_id),
        "work_branch": "feature/translations",
        "target_branch": "another-target" if blocker == "target" else "main",
    }
    response = client.put(url, json=body)
    assert response.status_code == (409 if blocker else 200), response.text
    with factory() as session:
        row = session.get_one(BranchWorkflow, UUID(workflow_id))
        assert row.mapping_id == (seed.mapping_id if blocker else mapping_id)
        audits = list(
            session.scalars(
                select(AuditEntry).where(
                    AuditEntry.entity_id == row.id, AuditEntry.action == "branch.configured"
                )
            )
        )
        assert len(audits) == (1 if blocker else 2)
    if not blocker:
        assert response.json()["workflow_id"] == workflow_id
        assert len(response.json()["workflows"]) == 1
        assert response.json()["workflows"][0]["active"] is True
        assert client.put(url, json=body).json()["workflow_id"] == workflow_id
    assert not sent


def test_legacy_submission_cannot_bypass_configured_workflow(review_api):
    client, seed, sent, _ = review_api
    configure(client, seed)
    result = client.post(
        f"/api/v1/products/{seed.product_id}/submission-reviews",
        json={
            "proposals": [{"proposal_id": str(seed.proposal_id), "expected_version": seed.version}]
        },
    )
    assert result.status_code == 403
    assert not sent


def test_merged_commit_is_not_offered_for_another_pr(review_api):
    client, seed, _, factory = review_api
    url = configure(client, seed)
    remote = Remote(seed, factory)
    job = approve(factory, seed, "Sintetica")
    assert run(factory, remote, job)[0] == "committed"
    client.post(url + "/pull-request")
    with factory.begin() as s:
        pr = s.scalar(select(BranchJob).where(BranchJob.kind == "pull_request"))
        pr.state, pr.commit_hash = "merged", remote.head
    assert client.get(url).json()["can_create_pr"] is False
    assert client.post(url + "/pull-request").status_code == 409


def test_each_source_can_configure_branches_and_pr_requires_exact_selection(review_api):
    client, seed, _, factory = review_api
    url = configure(client, seed)
    first_id = client.get(url).json()["workflow_id"]
    _, mapping_id = republish(factory, seed, extra_mapping=True)
    before = client.get(url).json()
    assert len(before["available_mappings"]) == 2
    assert before["workflows"][0]["active"] is True
    response = client.put(
        url,
        json={
            "mapping_id": str(mapping_id),
            "work_branch": "feature/localization",
            "target_branch": "release/2026",
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    second_id = data["workflow_id"]
    assert second_id != first_id
    assert len(data["workflows"]) == 2
    assert data["work_branch"] == "feature/localization"
    assert data["target_branch"] == "release/2026"
    assert (
        client.get(url, params={"workflow_id": first_id}).json()["work_branch"]
        == "feature/translations"
    )
    assert client.get(url, params={"workflow_id": str(uuid4())}).status_code == 404
    assert client.post(url + "/pull-request").status_code == 409
    assert "Select" in client.post(url + "/pull-request").json()["detail"]
    assert client.post(url + "/pull-request", params={"workflow_id": second_id}).status_code == 409
    assert (
        client.put(
            url,
            json={
                "mapping_id": str(mapping_id),
                "work_branch": "feature/localization",
                "target_branch": "release/2026",
            },
        ).json()["workflow_id"]
        == second_id
    )
    with factory() as session:
        assert not list(session.scalars(select(BranchJob)))


def test_pr_double_click_is_serialized(review_api):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client, seed, _, factory = review_api
    url = configure(client, seed)
    remote = Remote(seed, factory)
    run(factory, remote, approve(factory, seed, "Ready"))
    barrier = Barrier(2)

    def publish():
        barrier.wait(timeout=10)
        return client.post(url + "/pull-request").status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(), range(2)))
    assert sorted(results) == [202, 409]
    with factory() as session:
        job = session.scalars(select(BranchJob.id).where(BranchJob.kind == "pull_request")).one()
    assert run(factory, remote, job)[0] == "open"
    assert len(remote.prs) == 1
