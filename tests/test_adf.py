# tests/test_adf.py — ADF conversion and flattening
# Author: David Malko

"""Offline tests for ADF helpers: text->ADF, ADF->text, and attribution."""

from jira_tool.adf import text_to_adf
from jira_tool.restore import (
    _adf_with_attribution,
    _body_versions,
    _extract_text_from_adf,
    _without_files,
)


def test_text_to_adf_basic():
    adf = text_to_adf("hello")
    assert adf["type"] == "doc"
    assert adf["version"] == 1
    assert adf["content"][0]["content"][0]["text"] == "hello"


def test_text_to_adf_empty():
    adf = text_to_adf("")
    assert adf == {"version": 1, "type": "doc", "content": []}


def test_text_to_adf_multiline_makes_paragraphs():
    adf = text_to_adf("line1\nline2")
    paras = [c for c in adf["content"] if c["content"]]
    assert len(paras) == 2


def test_extract_text_roundtrip():
    adf = text_to_adf("first\nsecond")
    text = _extract_text_from_adf(adf)
    assert "first" in text and "second" in text


def test_extract_text_from_nested_adf():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "A"}]},
            {"type": "paragraph", "content": [{"type": "text", "text": "B"}]},
        ],
    }
    assert _extract_text_from_adf(adf) == "A\nB"


def test_adf_with_attribution_preserves_adf_body():
    """Regression: an ADF dict body must NOT be stringified into the text."""
    body = text_to_adf("real comment text")
    result = _adf_with_attribution("[Originally by X]", body)

    flat = _extract_text_from_adf(result)
    assert "[Originally by X]" in flat
    assert "real comment text" in flat
    # The bug produced "{'type': 'doc'...}" in the text — ensure it's gone.
    assert "'type'" not in flat
    assert "{" not in flat


def test_adf_with_attribution_plain_text_body():
    result = _adf_with_attribution("[by X]", "plain string body")
    flat = _extract_text_from_adf(result)
    assert "[by X]" in flat
    assert "plain string body" in flat


def test_adf_with_attribution_empty_body():
    result = _adf_with_attribution("[by X]", None)
    flat = _extract_text_from_adf(result)
    assert flat.strip() == "[by X]"
    # Attribution is always the first paragraph.
    assert result["content"][0]["content"][0]["text"] == "[by X]"


# ----------------------------------------------------------------------
# Files inside a text, and the simpler versions of a refused text
# ----------------------------------------------------------------------

def _text(text):
    return {"type": "text", "text": text}


def _file(alt=None, kind="media", **attrs):
    return {"type": kind, "attrs": {"type": "file", "id": "1", **({"alt": alt} if alt else {}), **attrs}}


def test_picture_with_a_caption_becomes_one_paragraph():
    caption = {"type": "caption", "content": [_text("Before "), _text("the fix")]}
    node = {"type": "mediaSingle", "attrs": {}, "content": [_file("a.png"), caption]}
    assert _without_files(node) == {
        "type": "paragraph",
        "content": [
            _text("[attached file: a.png]"), _text(" "), _text("Before "), _text("the fix"),
        ],
    }


def test_group_of_files_becomes_one_paragraph():
    node = {"type": "mediaGroup", "content": [_file("a.pdf"), _file()]}
    assert _without_files(node) == {
        "type": "paragraph",
        "content": [_text("[attached file: a.pdf]"), _text(" "), _text("[attached file]")],
    }


def test_file_inside_a_list_and_a_line_of_text():
    line = {"type": "paragraph", "content": [_text("see "), _file("a.txt", "mediaInline")]}
    doc = {
        "type": "doc", "version": 1,
        "content": [{"type": "bulletList", "content": [{"type": "listItem", "content": [line]}]}],
    }
    [bullets] = _without_files(doc)["content"]
    [paragraph] = bullets["content"][0]["content"]
    assert paragraph["content"] == [_text("see "), _text("[attached file: a.txt]")]


def test_linked_pictures_and_plain_nodes_stay_as_they_are():
    linked = {
        "type": "mediaSingle",
        "content": [{"type": "media", "attrs": {"type": "external", "url": "https://x/a.png"}}],
    }
    doc = {"type": "doc", "version": 1, "content": [linked, {"type": "rule"}]}
    assert _without_files(doc) == doc


def test_versions_of_a_text_end_with_plain_text():
    bold = {"type": "paragraph", "content": [{**_text("hi"), "marks": [{"type": "strong"}]}]}
    picture = {"type": "mediaSingle", "content": [_file("a.png")]}
    doc = {"type": "doc", "version": 1, "content": [bold, picture]}
    first, second, third = _body_versions(doc)
    assert first == doc
    assert second["content"][0] == bold
    assert third == text_to_adf("hi\n[attached file: a.png]")


def test_plain_text_keeps_names_and_links():
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
        {"type": "mention", "attrs": {"id": "x", "text": "@Ann"}}, _text(" "),
        {"type": "emoji", "attrs": {"shortName": ":smile:", "text": "😄"}}, _text(" "),
        {"type": "inlineCard", "attrs": {"url": "https://example.com"}},
    ]}]}
    assert _extract_text_from_adf(doc) == "@Ann 😄 https://example.com"
