"""Qt translation-leaf edits over exact canonical message and variant identities."""

from __future__ import annotations

import re
from dataclasses import replace
from unicodedata import category
from xml.sax.saxutils import escape

from verboflex.localization.importing.core import (
    CanonicalParserInput,
    CanonicalValue,
    canonical_selector_bytes,
)
from verboflex.localization.writing.core import (
    ByteEdit,
    ByteEditBuffer,
    WritebackReason,
    WritebackRejected,
    WriteEdit,
    WriteOperation,
    apply_byte_edits,
)
from verboflex.localization.writing.xml_spans import (
    XmlElementSpan,
    editable_leaf,
    index_xml,
    leaf_edit,
)


def require_writable_value(parser_input: CanonicalParserInput, value: CanonicalValue) -> None:
    """Guard read-only source and deleted translations even for exact no-ops."""
    if parser_input.repository_side == "keys" or any(
        node.kind == "qt_ts:translation" and dict(node.fields).get("deleted") is True
        for node in value.structure
    ):
        raise WritebackRejected(WritebackReason.UNSUPPORTED_SHAPE)


def encode_text(text: str, *, cdata: bool) -> bytes:
    if any(
        (category(character) == "Cc" and character not in "\n\r\t")
        or ord(character) in (0xFFFE, 0xFFFF)
        for character in text
    ):
        raise WritebackRejected(WritebackReason.INVALID_REPLACEMENT)
    if cdata:
        # XML normalizes literal CR even in CDATA; entities are literal there.
        # Refuse text requiring a split wrapper instead of changing its shape.
        if "]]>" in text or "\r" in text or "\ufeff" in text:
            raise WritebackRejected(WritebackReason.INVALID_REPLACEMENT)
        return text.encode("utf-8")
    # A literal second BOM is not accepted by the canonical Qt decoder.
    return (
        escape(text, {'"': "&quot;", "'": "&apos;"})
        .replace("\r", "&#13;")
        .replace("\ufeff", "&#65279;")
        .encode("utf-8")
    )


def _at(nodes: tuple[XmlElementSpan, ...], index: object) -> XmlElementSpan:
    if type(index) is not int or not 0 <= index < len(nodes):
        raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
    return nodes[index]


def _translation_leaf(message: XmlElementSpan, value: CanonicalValue) -> XmlElementSpan:
    translations = tuple(child for child in message.children if child.name == "translation")
    if len(translations) != 1:
        raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
    selected = translations[0]
    fields = dict(value.selector.fields)
    address = value.locator.structural_address[:5]
    if value.selector.kind == "qt_numerus" or (
        value.selector.kind == "qt_length_variant" and "form_index" in fields
    ):
        form_index = fields.get("form_index")
        selected = _at(selected.children, form_index)
        if selected.name != "numerusform" or type(form_index) is not int:
            raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
        address += ("numerusform", form_index)
    if value.selector.kind == "qt_length_variant":
        priority = fields.get("priority")
        variants = tuple(
            child
            for child in selected.children
            if child.name == "lengthvariant"
            and dict(child.attributes).get("priority") == str(priority)
        )
        if type(priority) is not int or len(variants) != 1:
            raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
        selected = variants[0]
        address += ("lengthvariant", priority)
    elif value.selector.kind not in {"scalar", "qt_numerus"}:
        raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
    if address != value.locator.structural_address:
        raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
    return selected


def plan_edits(
    parser_input: CanonicalParserInput,
    selections: tuple[tuple[CanonicalValue, WriteEdit], ...],
) -> tuple[ByteEdit, ...]:
    root = index_xml(parser_input.content, allow_ts_doctype=True)
    if root.name != "TS":
        raise WritebackRejected(WritebackReason.UNSUPPORTED_SHAPE)
    messages: dict[tuple[str | int, ...], tuple[int, XmlElementSpan]] = {}
    contexts = (child for child in root.children if child.name == "context")
    for context_index, context in enumerate(contexts):
        children = (child for child in context.children if child.name == "message")
        for message_index, message in enumerate(children):
            address = ("TS", "context", context_index, "message", message_index)
            messages[address] = len(messages), message
    output = ByteEditBuffer()
    for value, edit in selections:
        require_writable_value(parser_input, value)
        matched = messages.get(value.locator.structural_address[:5])
        if matched is None or matched[0] != value.locator.position:
            raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
        message = matched[1]
        identifier = dict(message.attributes).get("id")
        identity_kind = dict(value.selector.fields).get("identity_kind")
        if (
            (identity_kind == "id" and identifier != value.logical_key)
            or (
                identity_kind == "source"
                and (identifier is not None or value.logical_key != value.source_text)
            )
            or identity_kind not in {"id", "source"}
        ):
            raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
        selected = _translation_leaf(message, value)
        leaf, span = editable_leaf(selected, allow_styles=False)
        output.append(
            leaf_edit(leaf, span, encode_text(edit.replacement_text, cdata=span.kind == "cdata"))
        )
    return output.freeze()


def finished_translation(value: CanonicalValue) -> CanonicalValue:
    """Normalize only the approval-owned unfinished-to-active Qt status."""
    return replace(
        value,
        structure=tuple(
            replace(
                node,
                fields=tuple(
                    (key, "active" if key == "status" and field == "unfinished" else field)
                    for key, field in node.fields
                ),
            )
            if node.kind == "qt_ts:translation"
            else node
            for node in value.structure
        ),
    )


def finalize_approved(
    parser_input: CanonicalParserInput, operations: tuple[WriteOperation, ...]
) -> tuple[bytes, tuple[WriteOperation, ...]]:
    """Finalize selected approved values, including text-identical approvals.

    Qt's status belongs to the whole message. Partial plural/length-variant
    selections cannot finish siblings that were not approved. Quoted CDATA is
    converted to escaped text because entities inside CDATA would display literally.
    """
    from verboflex.localization.writing.parsing import inspect_writeback_snapshot

    def identity(value: CanonicalValue | WriteOperation) -> tuple[str, str, bytes]:
        return value.logical_key, value.language, canonical_selector_bytes(value.selector)

    parsed = inspect_writeback_snapshot(parser_input)
    if parsed.issues:
        raise WritebackRejected(WritebackReason.UNSUPPORTED_SHAPE)
    wanted = {identity(op): op for op in operations}
    values = {identity(value): value for value in parsed.values}
    if len(wanted) != len(operations) or not wanted.keys() <= values.keys():
        raise WritebackRejected(WritebackReason.AMBIGUOUS_LOCATOR)
    root = index_xml(parser_input.content, allow_ts_doctype=True)
    messages: dict[tuple[str | int, ...], XmlElementSpan] = {
        ("TS", "context", ci, "message", mi): message
        for ci, context in enumerate(c for c in root.children if c.name == "context")
        for mi, message in enumerate(m for m in context.children if m.name == "message")
    }
    members: dict[tuple[str | int, ...], set[tuple[str, str, bytes]]] = {}
    for value in parsed.values:
        members.setdefault(value.locator.structural_address[:5], set()).add(identity(value))
    patches = ByteEditBuffer()
    touched: set[tuple[str, str, bytes]] = set()
    completed: set[tuple[str | int, ...]] = set()
    for key, op in wanted.items():
        value = values[key]
        require_writable_value(parser_input, value)
        if value.display_text != op.replacement_text:
            raise WritebackRejected(WritebackReason.INVALID_OUTPUT)
        address = value.locator.structural_address[:5]
        message = messages[address]
        translation = next(child for child in message.children if child.name == "translation")
        if (
            address not in completed
            and members[address] <= wanted.keys()
            and dict(translation.attributes).get("type") == "unfinished"
        ):
            opening = parser_input.content[translation.start : translation.start_tag_end]
            revised, count = re.subn(rb"""\s+type\s*=\s*(["'])unfinished\1""", b"", opening)
            if count != 1:
                raise WritebackRejected(WritebackReason.UNSUPPORTED_SHAPE)
            patches.append(ByteEdit(translation.start, translation.start_tag_end, revised))
            completed.add(address)
            touched.update(members[address])
        leaf, span = editable_leaf(_translation_leaf(message, value), allow_styles=False)
        raw = parser_input.content[span.start : span.end]
        if b'"' not in raw and b"'" not in raw:
            continue
        if span.kind == "cdata":
            patches.append(
                ByteEdit(span.start - 9, span.end + 3, encode_text(value.display_text, cdata=False))
            )
        else:
            patches.append(
                ByteEdit(
                    span.start, span.end, raw.replace(b'"', b"&quot;").replace(b"'", b"&apos;")
                )
            )
        touched.add(key)
    if not touched:
        return parser_input.content, ()
    content = apply_byte_edits(parser_input.content, patches.freeze())
    after = inspect_writeback_snapshot(replace(parser_input, content=content))
    expected = tuple(
        finished_translation(value) if value.locator.structural_address[:5] in completed else value
        for value in parsed.values
    )
    if after.issues or after.values != expected:
        raise WritebackRejected(WritebackReason.INVALID_OUTPUT)
    return content, tuple(op for op in operations if identity(op) in touched)
