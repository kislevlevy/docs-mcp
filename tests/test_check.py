"""Folder preflight checks that must match indexer prepare failures."""

from __future__ import annotations

from pathlib import Path

from pypdf import PdfWriter

from docs_mcp.check import check_folder, format_report
from docs_mcp.indexer import inspect_text_payload


def _long(text: str) -> str:
    return text + " " + ("enough content to exceed stub_max. " * 4)


def test_inspect_text_payload_matches_indexer_error():
    try:
        inspect_text_payload(b"plain\x00text")
    except ValueError as exc:
        assert str(exc) == "binary content in a text document"
    else:
        raise AssertionError("expected ValueError")
    assert inspect_text_payload("שלום".encode()) == "שלום"
    sparse = (_long("visible").encode() + b"\x00hidden")
    assert "hidden" in inspect_text_payload(sparse)


def test_dense_nuls_in_text_file_would_fail_index(tmp_path: Path):
    (tmp_path / "ok.md").write_text(_long("# Title\n\nbody"), encoding="utf-8")
    (tmp_path / "bad.txt").write_bytes(b"t\x00e\x00x\x00t\x00" * 8)
    (tmp_path / ".DS_Store").write_bytes(b"\x00\x00binary")

    report = check_folder(tmp_path, source="sample")
    assert report.would_fail
    assert report.native == 2
    assert [issue.path for issue in report.issues] == ["bad.txt"]
    assert "binary content in a text document" in report.issues[0].error
    assert "NUL" in report.issues[0].detail
    rendered = format_report(report)
    assert "index WOULD FAIL" in rendered
    assert "bad.txt" in rendered


def test_sparse_nul_in_text_file_is_stripped(tmp_path: Path):
    (tmp_path / "ok.md").write_text(_long("# Title\n\nbody"), encoding="utf-8")
    (tmp_path / "glitch.txt").write_bytes(_long("visible").encode() + b"\x00hidden")
    report = check_folder(tmp_path)
    assert not report.would_fail


def test_invalid_utf8_without_nuls_is_reported(tmp_path: Path):
    (tmp_path / "broken.txt").write_bytes(b"hello \xff world and more text here")
    report = check_folder(tmp_path)
    assert report.would_fail
    assert "UnicodeDecodeError" in report.issues[0].error
    assert "invalid UTF-8" in report.issues[0].detail


def test_clean_text_folder_passes_and_skips_hidden(tmp_path: Path):
    (tmp_path / "doc.md").write_text(_long("# Doc\n\nhello"), encoding="utf-8")
    hidden = tmp_path / ".hidden"
    hidden.mkdir()
    (hidden / "secret.md").write_text(_long("# Secret\n\nnope"), encoding="utf-8")
    (tmp_path / ".DS_Store").write_bytes(b"\x00")

    report = check_folder(tmp_path)
    assert not report.would_fail
    assert report.native == 1
    assert report.skipped >= 2
    assert "would not fail" in format_report(report)


def test_full_prepare_path_finds_the_same_nul_file(tmp_path: Path):
    (tmp_path / "keep.md").write_text(_long("# Keep\n\nstill good"), encoding="utf-8")
    (tmp_path / "bad.txt").write_bytes(b"t\x00e\x00x\x00t\x00" * 8)
    report = check_folder(tmp_path, full=True)
    assert report.would_fail
    assert report.issues[0].path == "bad.txt"
    assert report.issues[0].position is not None


def test_blank_pdf_text_layer_is_not_treated_as_native_text(tmp_path: Path):
    pdf = tmp_path / "slides.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf)
    report = check_folder(tmp_path)
    assert report.native == 0
    assert report.rich == 1
    assert not report.would_fail
