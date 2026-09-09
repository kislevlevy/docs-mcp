"""Control-character stripping in extracted text."""

from __future__ import annotations

from docs_mcp.indexer import inspect_text_payload
from docs_mcp.normalize import normalize_text


def test_normalize_text_drops_nul_and_other_c0_controls():
    text = "fx\uf052\x00  \n2. next"
    assert "\x00" not in normalize_text(text, preserve_layout=True)
    assert normalize_text("a\x01b\x7fc", preserve_layout=True) == "abc"


def test_normalize_text_keeps_tabs_and_newlines():
    assert normalize_text("a\tb\nc", preserve_layout=True) == "a\tb\nc"


def test_inspect_strips_sparse_nuls_but_rejects_dense_binary():
    long = ("enough content to exceed stub_max. " * 8).encode() + b"\x00x"
    assert inspect_text_payload(long).endswith("x")
    try:
        inspect_text_payload(b"plain\x00text")
    except ValueError as exc:
        assert str(exc) == "binary content in a text document"
    else:
        raise AssertionError("expected ValueError")
