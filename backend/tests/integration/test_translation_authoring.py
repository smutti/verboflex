"""Structural drafts use real imported authority and the normal submission proof."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from tests.integration.test_preview_jobs import (
    clean_preview_database,  # noqa: F401
    preview_session_factory,  # noqa: F401
)
from tests.integration.test_writeback_authority import seed_writeback_authority
from tests.legacy_product_fixtures import mirror_fixture_role
from verboflex.localization.importing.registry import parse_canonical_snapshot
from verboflex.localization.writing.core import SourceFileSnapshot, WritebackRejected
from verboflex.localization.writing.registry import render_file
from verboflex.models.authoring import AuthoringRequest
from verboflex.models.translation import LocalizationScope
from verboflex.schemas.authoring import AuthoringInput
from verboflex.services import translation_authoring as authoring
from verboflex.services.submission_reviews import list_change_set_candidates
from verboflex.services.writeback import ProposalSelection, WritebackSelection
from verboflex.services.writeback_authority import capture_writeback_authority

__all__ = ["clean_preview_database", "preview_session_factory"]


def draft(factory, seed, **changes):
    with factory.begin() as session:
        options = authoring.destinations(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        destination = next(d for d in options.items if "it" in d.languages)
    data = AuthoringInput(
        scope_id=destination.scope_id,
        execution_id=destination.execution_id,
        file_position=destination.file_position,
        key="new_key",
        language="it",
        forms=[{"text": "Nuova stringa"}],
    )
    return data.model_copy(update=changes)


def test_new_key_draft_approval_candidate_and_exact_render(preview_session_factory, monkeypatch):
    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    request_id = uuid4()
    with factory.begin() as session:
        saved = authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
        assert saved.version == 1
        assert (
            authoring.save(
                session,
                product_id=seed.product_id,
                actor_id=seed.actor_id,
                request_id=request_id,
                data=data,
            ).version
            == 1
        )
    selection = WritebackSelection(seed.actor_id, (ProposalSelection(request_id, 1),))
    with factory.begin() as session, pytest.raises(WritebackRejected):
        capture_writeback_authority(session, selection=selection)
    with factory.begin() as session:
        approved = authoring.transition(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            expected_version=1,
            state="approved",
        )
        assert approved.version == 2
    with factory() as session:
        page = list_change_set_candidates(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        candidate = next(c for c in page.items if c.proposal_id == request_id)
        assert candidate.can_review and candidate.proposed_excerpt == "Nuova stringa"
    with factory.begin() as session:
        captured = capture_writeback_authority(
            session,
            selection=WritebackSelection(seed.actor_id, (ProposalSelection(request_id, 2),)),
        )
        file = captured.files[0]
        content = seed.adapter.files[file.authority.path]
        source = SourceFileSnapshot(file.authority, replace(file.parser_input, content=content))
        rendered = render_file(source, file.edits)
        values = parse_canonical_snapshot(
            replace(file.parser_input, content=rendered.content)
        ).values
        assert any(v.logical_key == "new_key" and v.display_text == "Nuova stringa" for v in values)


def test_missing_qt_translation_uses_the_imported_file_locale_and_hidden_source(
    preview_session_factory, monkeypatch
):
    from cryptography.fernet import Fernet
    from pydantic import SecretStr

    from tests.integration.test_confirmed_layout_refresh import (
        RefreshSource,
        _published_confirmation,
        _run,
    )
    from tests.integration.test_preview_jobs import _create_authority
    from verboflex.core.config import Settings
    from verboflex.integrations.bitbucket.client import BitbucketProviderReadError
    from verboflex.models.user import User
    from verboflex.schemas.translation_workspace import TranslationKeySearchQuery
    from verboflex.services.translation_search import get_translation_group
    from verboflex.services.translation_workspace import search_translation_keys
    from verboflex.worker import import_tasks

    def catalog(locale, sources):
        messages = "".join(
            f"<message><source>{key}</source><translation>{value}</translation></message>"
            for key, value in sources
        )
        return (
            f'<TS version="2.1" language="{locale}"><context><name>Menu</name>'
            f"{messages}</context></TS>"
        ).encode()

    class QtSource(RefreshSource):
        async def read_repository_source_file(self, session, **kwargs):
            if kwargs["path"] not in self.files:
                raise BitbucketProviderReadError(kind="not_found")
            return await super().read_repository_source_file(session, **kwargs)

    factory = preview_session_factory
    source_key = "Open folder"
    adapter = QtSource(
        files={
            "labels_en.ts": catalog("en", [("Menu", "Menu"), (source_key, source_key)]),
            "labels_pt.ts": catalog("pt_BR", [("Menu", "Menu")]),
            "labels_cz.ts": catalog("cs_CZ", [("Menu", "Nabídka")]),
        },
        commit_hashes=["a" * 40],
    )
    product, mapping = _published_confirmation(factory, adapter)
    settings = Settings(
        bitbucket_oauth_client_id="worker-test-client",
        bitbucket_oauth_client_secret=SecretStr("worker-test-secret"),
        bitbucket_token_encryption_keyring=SecretStr(Fernet.generate_key().decode()),
    )
    monkeypatch.setattr(import_tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(import_tasks, "SessionFactory", factory)
    monkeypatch.setattr(import_tasks, "create_repository_read_adapters", lambda _: adapter)
    job = _run(factory, product, mapping)
    assert job.state == "current", (job.error_category, job.error_message)
    _create_authority(factory, role_name="translator")
    with factory() as session:
        actor = session.scalars(select(User.id).where(User.display_name == "Translator")).one()
        files = authoring.destinations(session, product_id=product, actor_id=actor).items
        assert {file.path: file.languages for file in files} == {
            "labels_en.ts": ["en"],
            "labels_pt.ts": ["pt-BR"],
            "labels_cz.ts": ["cs-CZ"],
        }
        target = next(file for file in files if file.path == "labels_pt.ts")
    with factory() as session:
        page = search_translation_keys(
            session,
            principal_id=actor,
            cursor_secret="synthetic-key-page-secret" * 2,
            query=TranslationKeySearchQuery(
                product_id=product,
                q=source_key,
                visible_languages=["pt-BR"],
                language="pt-BR",
                work_status="needs_translation",
            ),
        )
        (key,) = page.items
        (slot,) = key.slots
        assert (slot.language, slot.kind, slot.group_id) == ("pt-BR", "absent", None)
        source = get_translation_group(session, group_id=key.authoring_source_group_id)
        (value,) = source.values
        fields = {field["name"]: field["value"] for field in value.selector_fields}
        data = AuthoringInput(
            scope_id=target.scope_id,
            execution_id=target.execution_id,
            file_position=target.file_position,
            key=key.raw_key,
            parent_key_id=key.translation_key_id,
            language=slot.language,
            context=fields["context"],
            identity_kind=fields["identity_kind"],
            source_text=value.source_text,
            forms=[{"text": "Abrir pasta"}],
        )
    for wrong_language in ("pt", "cs-CZ"):
        with factory.begin() as session, pytest.raises(authoring.AuthoringError, match="Language"):
            authoring.save(
                session,
                product_id=product,
                actor_id=actor,
                request_id=uuid4(),
                data=data.model_copy(update={"language": wrong_language}),
            )
    with factory.begin() as session:
        saved = authoring.save(
            session, product_id=product, actor_id=actor, request_id=uuid4(), data=data
        )
        assert saved.state == "draft" and saved.path == "labels_pt.ts"
        scope = session.get_one(LocalizationScope, target.scope_id)
        _, ref, parser = authoring.resolve_file(session, scope, data)
        snapshot = SourceFileSnapshot(ref, replace(parser, content=adapter.files[ref.path]))
        result = render_file(snapshot, authoring.operations(data, parser.format))
        parsed = parse_canonical_snapshot(replace(parser, content=result.content))
        assert not parsed.issues
        assert {(v.logical_key, v.language, v.display_text) for v in parsed.values} == {
            ("Menu", "pt-BR", "Menu"),
            (source_key, "pt-BR", "Abrir pasta"),
        }


def test_authoring_duplicate_stale_and_foreign_destination_rejected(
    preview_session_factory, monkeypatch
):
    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    request_id = uuid4()
    with factory.begin() as session:
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
    for bad in (
        data.model_copy(update={"execution_id": uuid4()}),
        data.model_copy(update={"key": "hello"}),
        data.model_copy(update={"language": "de"}),
        data.model_copy(update={"expected_version": 5}),
    ):
        with factory.begin() as session, pytest.raises(authoring.AuthoringError):
            authoring.save(
                session,
                product_id=seed.product_id,
                actor_id=seed.actor_id,
                request_id=request_id,
                data=bad,
            )
    with (
        factory.begin() as session,
        pytest.raises(authoring.AuthoringError, match="saved entry already"),
    ):
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=uuid4(),
            data=data,
        )
    with factory.begin() as session:
        assert session.scalar(select(AuthoringRequest.version)) == 1
        assert (
            session.get(LocalizationScope, data.scope_id).active_execution_id == seed.execution_id
        )


def test_new_key_proof_survives_codec_and_import_consumes_only_matching_draft(
    preview_session_factory, monkeypatch
):
    import asyncio

    from tests.integration.test_confirmed_layout_refresh import _run
    from tests.integration.test_writeback_authority import PreparedSource
    from verboflex.models.translation import TranslationKey
    from verboflex.models.translation_constraint import TranslationConstraint
    from verboflex.services.submission_codec import (
        decode_prepared_writeback,
        encode_prepared_writeback,
    )
    from verboflex.services.writeback import prepare_writeback

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed, max_chars=40)
    request_id = uuid4()
    with factory.begin() as session:
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
        authoring.transition(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            expected_version=1,
            state="approved",
        )
    proof = asyncio.run(
        prepare_writeback(
            factory,
            selection=WritebackSelection(seed.actor_id, (ProposalSelection(request_id, 2),)),
            adapter=PreparedSource(seed),
        )
    )
    assert decode_prepared_writeback(encode_prepared_writeback(proof)) == proof
    # Same-content refresh must not erase a structural proposal.
    _run(factory, seed.product_id, seed.mapping_id)
    with factory.begin() as session:
        assert session.get(AuthoringRequest, request_id) is not None
    for file in proof.files:
        seed.adapter.files[file.authority.path] = file.content
    seed.adapter.commit_hashes = ["b" * 40]
    _run(factory, seed.product_id, seed.mapping_id)
    with factory.begin() as session:
        assert session.get(AuthoringRequest, request_id) is None
        key = session.scalar(select(TranslationKey).where(TranslationKey.raw_key == data.key))
        assert key is not None
        rule = session.scalar(
            select(TranslationConstraint).where(TranslationConstraint.translation_key_id == key.id)
        )
        assert rule.max_chars == 40


def test_incomplete_plural_is_draft_but_cannot_be_approved(preview_session_factory, monkeypatch):
    from verboflex.schemas.authoring import AuthoringForm

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed, kind="plural", forms=[AuthoringForm(form="one", text="%d file")])
    request_id = uuid4()
    with factory.begin() as session:
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
    with factory.begin() as session, pytest.raises(authoring.AuthoringError, match="plural forms"):
        authoring.transition(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            expected_version=1,
            state="approved",
        )


def test_viewer_cannot_save_and_translator_cannot_approve(preview_session_factory, monkeypatch):
    from verboflex.models.role import Role
    from verboflex.models.user import User

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    request_id = uuid4()
    common = dict(product_id=seed.product_id, actor_id=seed.actor_id, request_id=request_id)
    with factory.begin() as session:
        session.get(User, seed.actor_id).roles = [
            session.scalar(select(Role).where(Role.name == "viewer"))
        ]
        mirror_fixture_role(session, session.get(User, seed.actor_id).id)
    with factory.begin() as session, pytest.raises(authoring.AuthoringError) as error:
        authoring.save(session, **common, data=data)
    assert error.value.status == 403
    with factory.begin() as session:
        session.get(User, seed.actor_id).roles = [
            session.scalar(select(Role).where(Role.name == "translator"))
        ]
        mirror_fixture_role(session, session.get(User, seed.actor_id).id)
    with factory.begin() as session:
        assert authoring.save(session, **common, data=data).state == "draft"
    with factory.begin() as session, pytest.raises(authoring.AuthoringError) as error:
        authoring.transition(session, **common, expected_version=1, state="approved")
    assert error.value.status == 403


def test_new_key_uses_normal_durable_branch_commit_pr_job(preview_session_factory, monkeypatch):
    from tests.integration.test_submission_jobs import Remote, accepted, run
    from verboflex.models.submission import ChangeSet

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    entry_id = uuid4()
    with factory.begin() as session:
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=entry_id,
            data=data,
        )
        authoring.transition(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=entry_id,
            expected_version=1,
            state="approved",
        )
    seed.proposal_id, seed.version = entry_id, 2
    _, reader, change_set_id = accepted(factory, monkeypatch, seed=seed)
    remote = Remote(factory, change_set_id)
    run(factory, change_set_id, reader, remote)
    assert remote.calls == ["branch", "commit", "pull_request"]
    with factory.begin() as session:
        assert session.get(ChangeSet, change_set_id).status == "succeeded"
        assert session.get(AuthoringRequest, entry_id).state == "approved"


def test_oversize_authoring_batch_rejected_before_payload_hydration(
    preview_session_factory, monkeypatch
):
    from sqlalchemy import event

    from verboflex.services import writeback_authority

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    entry_id = uuid4()
    with factory.begin() as session:
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=entry_id,
            data=data,
        )
    loaded = []

    def note_load(row, context):
        loaded.append(row.id)

    event.listen(AuthoringRequest, "load", note_load)
    monkeypatch.setattr(writeback_authority, "MAX_CANONICAL_AGGREGATE_BYTES", 100)
    try:
        with factory.begin() as session, pytest.raises(WritebackRejected) as error:
            capture_writeback_authority(
                session,
                selection=WritebackSelection(seed.actor_id, (ProposalSelection(entry_id, 1),)),
            )
        assert error.value.reason.value == "limit_exceeded"
        assert loaded == []
    finally:
        event.remove(AuthoringRequest, "load", note_load)


def test_failed_refresh_explains_block_and_preserves_editable_draft_after_recovery(
    preview_session_factory, monkeypatch
):
    from tests.integration.test_confirmed_layout_refresh import _run
    from verboflex.integrations.bitbucket.client import BitbucketProviderReadError

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    data = draft(factory, seed)
    request_id = uuid4()
    with factory.begin() as session:
        saved = authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
    original = seed.adapter.resolve_repository_branch

    async def limited(session, **kwargs):
        raise BitbucketProviderReadError(kind="rate_limited", provider_status=429)

    monkeypatch.setattr(seed.adapter, "resolve_repository_branch", limited)
    assert _run(factory, seed.product_id, seed.mapping_id).state == "import_failed"
    monkeypatch.setattr(seed.adapter, "resolve_repository_branch", original)
    with factory.begin() as session:
        options = authoring.destinations(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        assert options.items == [] and not options.truncated
        assert len(options.blocked_scopes) == 1
        assert options.blocked_scopes[0].scope_id == data.scope_id
        assert options.blocked_scopes[0].code == "source_refresh_required"
        assert "Existing drafts are preserved" in options.blocked_scopes[0].message
        page = authoring.list_requests(session, product_id=seed.product_id, actor_id=seed.actor_id)
        assert page.items == [saved]
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    with factory.begin() as session:
        options = authoring.destinations(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        assert not options.blocked_scopes
        target = next(d for d in options.items if "it" in d.languages)
        assert target.base_language == "en"
        row = session.get_one(AuthoringRequest, request_id)
        assert (
            row.version == 1
            and row.payload["input"]["forms"] == data.model_dump(mode="json")["forms"]
        )
        updated = authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data.model_copy(
                update={
                    "expected_version": 1,
                    "execution_id": target.execution_id,
                    "file_position": target.file_position,
                }
            ),
        )
        assert updated.input.forms == saved.input.forms and not updated.source_changed


def test_source_key_removal_preserves_authoring_until_source_returns(
    preview_session_factory, monkeypatch
):
    from tests.integration.test_confirmed_layout_refresh import _run
    from verboflex.models.translation import TranslationKey

    factory = preview_session_factory
    seed = seed_writeback_authority(factory, monkeypatch)
    original = dict(seed.adapter.files)
    retained = b'<resources><string name="retained">Sample</string></resources>'
    target_path = "app/res/values-it/strings.xml"
    seed.adapter.files[target_path] = retained
    seed.adapter.commit_hashes = ["b" * 40]
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    with factory() as session:
        parent = session.scalar(select(TranslationKey).where(TranslationKey.raw_key == "hello"))
        parent_id = parent.id
    data = draft(factory, seed, key="hello", parent_key_id=parent_id)
    request_id = uuid4()
    with factory.begin() as session:
        saved = authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=data,
        )
    seed.adapter.files = {path: retained for path in original}
    seed.adapter.commit_hashes = ["c" * 40]
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    with factory.begin() as session:
        page = authoring.list_requests(session, product_id=seed.product_id, actor_id=seed.actor_id)
        assert len(page.items) == 1
        assert page.items[0].input == saved.input and page.items[0].version == saved.version
        assert page.items[0].source_changed
        assert session.get_one(TranslationKey, parent_id).is_deleted
        options = authoring.destinations(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        target = next(d for d in options.items if "it" in d.languages)
    updated_input = data.model_copy(
        update={
            "expected_version": 1,
            "execution_id": target.execution_id,
            "file_position": target.file_position,
        }
    )
    with (
        factory.begin() as session,
        pytest.raises(authoring.AuthoringError, match="Original key unavailable"),
    ):
        authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=updated_input,
        )
    seed.adapter.files["app/res/values-en/strings.xml"] = original["app/res/values-en/strings.xml"]
    seed.adapter.commit_hashes = ["d" * 40]
    assert _run(factory, seed.product_id, seed.mapping_id).state == "current"
    with factory.begin() as session:
        assert not session.get_one(TranslationKey, parent_id).is_deleted
        options = authoring.destinations(
            session, product_id=seed.product_id, actor_id=seed.actor_id
        )
        target = next(d for d in options.items if "it" in d.languages)
        updated = authoring.save(
            session,
            product_id=seed.product_id,
            actor_id=seed.actor_id,
            request_id=request_id,
            data=updated_input.model_copy(update={"execution_id": target.execution_id}),
        )
        assert updated.input.forms == saved.input.forms and not updated.source_changed
