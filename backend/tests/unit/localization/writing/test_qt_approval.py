"""Approved Qt publication changes metadata without changing displayed values."""

from verboflex.localization.writing.branch_overlay import overlay_approved_qt
from verboflex.localization.writing.registry import render_file

from ._support import edit, render
from .test_qt_ts import _document, _source


def test_qt_changed_text_encodes_quotes_without_double_escaping_entities():
    source = _source(_document())
    text = 'Press "Start" & don\'t show literal &quot; as a quote'
    result = render(source, edit(source, "k", text))
    assert b"Press &quot;Start&quot; &amp; don&apos;t show literal &amp;quot;" in result.content


def test_approval_finishes_and_normalizes_matching_text_only_in_selected_message():
    before = _document(b'Press "Start" &amp; don\'t', attributes=b' type = "unfinished"')
    sibling = (
        b"<message id='other'><source>Other</source>"
        b"<translation type='unfinished'>Keep \"raw\"</translation></message>"
    )
    before = before.replace(b"</context>", sibling + b"</context>")
    source = _source(before)
    operation = edit(source, "k", 'Press "Start" & don\'t')
    assert render(source, operation).content == before
    result = render_file(source, (operation,), approved=True)
    expected = before.replace(b' type = "unfinished"', b"").replace(
        b'Press "Start" &amp; don\'t', b"Press &quot;Start&quot; &amp; don&apos;t"
    )
    assert result.content == expected
    assert result.changed_edits == (operation,)
    again = _source(expected)
    assert (
        render_file(again, (edit(again, "k", operation.replacement_text),), approved=True).content
        == expected
    )
    assert overlay_approved_qt(source, expected, (operation,), (operation,)) == expected


def test_approval_updates_text_and_removes_only_the_unfinished_attribute():
    source = _source(_document(attributes=b" type='unfinished'"))
    operation = edit(source, "k", "New")
    expected = _document(b"New")
    assert render_file(source, (operation,), approved=True).content == expected
    assert overlay_approved_qt(source, source.parser_input.content, (operation,), ()) == expected
    assert overlay_approved_qt(source, expected, (operation,), (operation,)) == expected
    next_op = edit(source, "k", "Next")
    assert overlay_approved_qt(source, expected, (next_op,), (operation,)) == _document(b"Next")


def test_all_plural_length_variants_must_be_selected_before_finishing_message():
    before = (
        _document()
        .replace(b"<message id='k'>", b"<message id='k' numerus='yes'>")
        .replace(
            b"<translation>Old</translation>",
            b'<translation type="unfinished">'
            b'<numerusform variants="yes"><lengthvariant priority="1">One</lengthvariant>'
            b'<lengthvariant priority="2">1</lengthvariant></numerusform>'
            b'<numerusform variants="yes"><lengthvariant priority="1">Many</lengthvariant>'
            b'<lengthvariant priority="2">N</lengthvariant></numerusform>'
            b"</translation>",
        )
    )
    source = _source(before)
    operations = tuple(
        edit(source, "k", text, form_index=form, priority=priority)
        for form, priority, text in [(0, 1, "Single"), (0, 2, "1"), (1, 1, "Several"), (1, 2, "N")]
    )
    partial = render_file(source, operations[:1], approved=True).content
    assert b'type="unfinished"' in partial
    result = render_file(source, operations, approved=True).content
    assert result == before.replace(b' type="unfinished"', b"").replace(
        b">One<", b">Single<"
    ).replace(b">Many<", b">Several<")


def test_status_only_approval_of_empty_self_closing_translation():
    before = _document().replace(
        b"<translation>Old</translation>", b'<translation type="unfinished" />'
    )
    source = _source(before)
    assert render_file(source, (edit(source, "k", ""),), approved=True).content == before.replace(
        b' type="unfinished"', b""
    )


def test_quoted_cdata_is_escaped_without_changing_its_displayed_contents():
    source = _source(
        _document(
            b'<![CDATA[Use "Start" & don\'t decode &quot;]]>', attributes=b' type="unfinished"'
        )
    )
    operation = edit(source, "k", 'Use "Start" & don\'t decode &quot;')
    expected = _document(b"Use &quot;Start&quot; &amp; don&apos;t decode &amp;quot;")
    assert render_file(source, (operation,), approved=True).content == expected
    assert overlay_approved_qt(source, expected, (operation,), (operation,)) == expected
