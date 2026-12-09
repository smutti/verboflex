"""Synthetic Qt recovery preserves branch bytes and rejects real conflicts."""

from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from verboflex.localization.importing.core import CanonicalSelector
from verboflex.localization.writing.branch_overlay import overlay_approved_qt
from verboflex.localization.writing.core import WritebackRejected, WriteInsert

from ._support import edit, snapshot
from .test_qt_ts import _document, _source


@given(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=30))
@settings(max_examples=30)
def test_overlay_preserves_every_unrelated_byte(text):
    source = _source(_document())
    operation = edit(source, "k", "Approved")
    extra = (
        b'<message id="extra"><source>Another</source><translation>'
        + text.encode()
        + b"</translation></message>"
    )
    working = source.parser_input.content.replace(b"</context>", extra + b"</context>")
    assert overlay_approved_qt(source, working, (operation,), ()) == working.replace(
        b">Old<", b">Approved<"
    )


@pytest.mark.parametrize(
    "before,after",
    [
        (b">Old<", b">Someone else's edit<"),
        (b"id='k'", b"id='removed'"),
        (b"<translation>", b"<translation type='unfinished'>"),
        (b"<source>Source &amp; text</source>", b"<source>Changed source</source>"),
        (
            b"</context>",
            b"<message id='k'><source>Other</source><translation>Old</translation>"
            b"</message></context>",
        ),
    ],
)
def test_overlay_rejects_conflicting_missing_changed_or_ambiguous_values(before, after):
    source = _source(_document())
    with pytest.raises(WritebackRejected):
        overlay_approved_qt(
            source,
            source.parser_input.content.replace(before, after),
            (edit(source, "k", "Approved"),),
            (),
        )


def test_inserted_qt_approval_is_idempotent_and_preserves_a_rebase():
    source = _source(_document())
    addition = WriteInsert(
        "New source",
        "it",
        CanonicalSelector("scalar", (("context", "Main"), ("identity_kind", "source"))),
        "Nuova",
        "New source",
        "Main",
    )
    working = source.parser_input.content.replace(b">Old<", b">Unrelated branch value<")
    result = overlay_approved_qt(source, working, (addition,), ())
    assert b">Unrelated branch value<" in result and b">Nuova<" in result
    assert overlay_approved_qt(source, result, (addition,), (addition,)) == result
    with pytest.raises(WritebackRejected):
        overlay_approved_qt(source, result.replace(b">Nuova<", b">Conflict<"), (addition,), ())
    with pytest.raises(WritebackRejected):
        overlay_approved_qt(source, working, (addition,), (addition,))


def test_same_source_in_different_contexts_remains_independent():
    content = (
        b'<TS version="2.1" language="it"><context><name>A</name><message><source>Hello</source>'
        b"<translation>Uno</translation></message></context><context><name>B</name>"
        b"<message><source>Hello</source><translation>Due</translation></message></context></TS>"
    )
    source = _source(content)
    selected = edit(source, "Hello", "Approved", context="A")
    assert overlay_approved_qt(source, content, (selected,), ()) == content.replace(
        b">Uno<", b">Approved<"
    )


def test_prior_approval_does_not_authorize_an_unrelated_value_or_replay_old_keys():
    source = _source(_document())
    first = edit(source, "k", "First")
    second = replace(first, replacement_text="Second")
    assert overlay_approved_qt(source, _document(b"First"), (second,), (first,)) == _document(
        b"Second"
    )
    with pytest.raises(WritebackRejected):
        overlay_approved_qt(source, _document(b"Unrelated"), (second,), (first,))


def test_qt_recovery_rejects_other_formats():
    with pytest.raises(WritebackRejected):
        overlay_approved_qt(snapshot(b"<resources/>"), b"<resources/>", (), ())


def test_historical_edits_to_other_keys_are_not_replayed():
    original = _document().replace(
        b"</context>",
        b'<message id="second"><source>Another</source><translation>Before</translation>'
        b"</message></context>",
    )
    source = _source(original)
    earlier = edit(source, "k", "Earlier approval")
    selected = edit(source, "second", "New approval")
    working = original.replace(b">Old<", b">Unrelated subsequent correction<")
    assert overlay_approved_qt(source, working, (selected,), (earlier,)) == working.replace(
        b">Before<", b">New approval<"
    )
