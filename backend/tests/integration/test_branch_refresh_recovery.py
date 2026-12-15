"""Saved approval publication survives compatible imports and Qt branch rebases."""

# ruff: noqa: F811

from sqlalchemy import select

from tests.integration.test_branch_workflow import Remote, approve, run, save_draft
from tests.integration.test_preview_jobs import (  # noqa: F401
    clean_preview_database,
    preview_session_factory,
)
from tests.integration.test_writeback_authority import _run, seed_writeback_authority
from verboflex.models.branch_workflow import BranchJob
from verboflex.services.branch_workflow import configure

QT = (
    b'<TS version="2.1" language="it"><context><name>Menu</name>'
    b'<message><location filename="menu.cpp" line="10"/><source>hello</source>'
    b"<translation>Ciao</translation></message></context></TS>"
)
PATH = "labels_it.ts"


def setup_qt(factory, monkeypatch, *, content=QT):
    from tests.integration import test_writeback_authority as fixtures
    from verboflex.integrations.bitbucket.client import BitbucketProviderReadError

    class QtSource(fixtures.RefreshSource):
        async def read_repository_source_file(self, session, **kwargs):
            if kwargs["path"] not in self.files:
                raise BitbucketProviderReadError(kind="not_found")
            return await super().read_repository_source_file(session, **kwargs)

    monkeypatch.setattr(fixtures, "RefreshSource", QtSource)
    seed = seed_writeback_authority(
        factory,
        monkeypatch,
        members=1,
        files={PATH: content, "labels_en.ts": content.replace(b'language="it"', b'language="en"')},
    )
    with factory.begin() as s:
        configure(
            s,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            mapping_id=seed.mapping_id,
            work_branch="feature/translations",
            target_branch="main",
        )
    return seed, Remote(seed, factory)


def refreshed(factory, seed, remote, files):
    seed.adapter.files = dict(files)
    seed.adapter.commit_hashes = ["b" * 40]
    remote.versions["b" * 40] = dict(files)
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"


def test_queued_approval_survives_an_unchanged_import(preview_session_factory, monkeypatch):
    from tests.integration.test_branch_workflow import setup

    factory = preview_session_factory
    seed, remote = setup(factory, monkeypatch)
    job = approve(factory, seed, "Saved approval")
    refreshed(factory, seed, remote, seed.adapter.files)
    assert run(factory, remote, job) == ("committed", None)
    assert len(remote.commits) == 1


def test_qt_rebase_preserves_unrelated_values_and_moved_locations(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    seed, remote = setup_qt(factory, monkeypatch)
    job = approve(factory, seed, "Approved")
    remote.head = "c" * 40
    working = QT.replace(b'line="10"', b'line="20"').replace(
        b"</context>",
        b"<message><source>branch-only</source><translation>Keep &amp; this</translation>"
        b"</message></context>",
    )
    remote.versions[remote.head] = {**seed.adapter.files, PATH: working}
    assert run(factory, remote, job) == ("committed", None)
    assert remote.versions[remote.head][PATH] == working.replace(b">Ciao<", b">Approved<")


def test_qt_already_present_after_import_releases_queue_without_empty_commit(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    seed, remote = setup_qt(factory, monkeypatch)
    job = approve(factory, seed, "Approved")
    files = {**seed.adapter.files, PATH: QT.replace(b">Ciao<", b">Approved<")}
    refreshed(factory, seed, remote, files)
    remote.head = "b" * 40
    assert run(factory, remote, job) == ("committed", None)
    assert remote.commits == []
    with factory() as s:
        assert s.get_one(BranchJob, job).commit_hash == "b" * 40
    later = approve(factory, seed, "Next approval")
    save_draft(factory, seed, "Never publish this draft")
    assert run(factory, remote, later) == ("committed", None)
    assert remote.versions[remote.head][PATH] == QT.replace(b">Ciao<", b">Next approval<")
    assert len(remote.commits) == 1


def test_qt_new_import_can_adopt_changed_unrelated_bytes_after_earlier_commit(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    seed, remote = setup_qt(factory, monkeypatch)
    first = approve(factory, seed, "First")
    assert run(factory, remote, first) == ("committed", None)
    working = remote.versions[remote.head][PATH].replace(b'line="10"', b'line="30"')
    refreshed(factory, seed, remote, {**seed.adapter.files, PATH: working})
    remote.head = "b" * 40
    second = approve(factory, seed, "Second")
    assert run(factory, remote, second) == ("committed", None)
    assert remote.versions[remote.head][PATH] == working.replace(b">First<", b">Second<")


def test_qt_reimport_does_not_authorize_overwriting_conflicting_branch_text(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    seed, remote = setup_qt(factory, monkeypatch)
    job = approve(factory, seed, "Approved")
    refreshed(factory, seed, remote, seed.adapter.files)
    remote.head = "c" * 40
    remote.versions[remote.head] = {
        **seed.adapter.files,
        PATH: QT.replace(b">Ciao<", b">External<"),
    }
    assert run(factory, remote, job) == ("blocked", "source_file_changed")
    assert remote.commits == []


def test_qt_two_queued_approvals_use_their_own_previous_value(preview_session_factory, monkeypatch):
    factory = preview_session_factory
    seed, remote = setup_qt(factory, monkeypatch)
    first = approve(factory, seed, "First")
    second = approve(factory, seed, "Second")
    refreshed(factory, seed, remote, seed.adapter.files)
    assert run(factory, remote, first) == ("committed", None)
    assert run(factory, remote, second) == ("committed", None)
    assert remote.versions[remote.head][PATH] == QT.replace(b">Ciao<", b">Second<")
    with factory() as s:
        assert set(s.scalars(select(BranchJob.state))) == {"committed"}


def test_qt_approval_finishes_encodes_and_replays_without_an_empty_commit(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    original = QT.replace(b"<translation>", b'<translation type="unfinished">')
    seed, remote = setup_qt(factory, monkeypatch, content=original)
    text = 'Press "Start" & don\'t wait'
    first = approve(factory, seed, text)
    assert run(factory, remote, first) == ("committed", None)
    expected = QT.replace(b">Ciao<", b">Press &quot;Start&quot; &amp; don&apos;t wait<")
    assert remote.versions[remote.head][PATH] == expected
    assert remote.versions[remote.head]["labels_en.ts"] == seed.adapter.files["labels_en.ts"]
    again = approve(factory, seed, text)
    assert run(factory, remote, again) == ("committed", None)
    assert len(remote.commits) == 1
    later = approve(factory, seed, 'Press "Next"')
    assert run(factory, remote, later) == ("committed", None)
    assert remote.versions[remote.head][PATH] == QT.replace(b">Ciao<", b">Press &quot;Next&quot;<")
    assert len(remote.commits) == 2


def test_qt_matching_approved_text_still_publishes_status_and_entity_changes(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    original = QT.replace(b"<translation>", b'<translation type="unfinished">').replace(
        b">Ciao<", b'>Press "Start"<'
    )
    seed, remote = setup_qt(factory, monkeypatch, content=original)
    job = approve(factory, seed, 'Press "Start"')
    assert run(factory, remote, job) == ("committed", None)
    assert len(remote.commits) == 1
    assert remote.versions[remote.head][PATH] == QT.replace(b">Ciao<", b">Press &quot;Start&quot;<")
