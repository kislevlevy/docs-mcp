"""Check whether a local folder would fail indexing, without embedding."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader

from .config import DOC_EXTENSIONS, RICH_DOCUMENT_EXTENSIONS
from .formats import walk_supported
from .indexer import _prepare_document, inspect_text_payload
from .normalize import normalize_text
from .materialize import materialize_source
from .materialized import IndexDocument, discover_index_documents, native_documents


@dataclass(frozen=True, slots=True)
class Issue:
    path: str
    error: str
    detail: str = ""
    position: int | None = None


@dataclass(slots=True)
class CheckReport:
    root: Path
    source: str
    native: int = 0
    rich: int = 0
    skipped: int = 0
    documents: int = 0
    issues: list[Issue] = field(default_factory=list)

    @property
    def would_fail(self) -> bool:
        return bool(self.issues)


def _nul_detail(raw: bytes, *, limit: int = 8) -> str:
    count = raw.count(b"\x00")
    if not count:
        return ""
    offsets: list[int] = []
    start = 0
    while len(offsets) < limit:
        found = raw.find(b"\x00", start)
        if found < 0:
            break
        offsets.append(found)
        start = found + 1
    shown = ", ".join(str(offset) for offset in offsets)
    extra = "" if count <= limit else f" (and {count - limit} more)"
    return f"{count} NUL byte{'s' if count != 1 else ''} at offset {shown}{extra}"


def _compact_pages(pages: list[int], *, limit: int = 20) -> str:
    if not pages:
        return ""
    ranges: list[tuple[int, int]] = []
    start = prev = pages[0]
    for page in pages[1:]:
        if page == prev + 1:
            prev = page
            continue
        ranges.append((start, prev))
        start = prev = page
    ranges.append((start, prev))
    parts = [str(a) if a == b else f"{a}-{b}" for a, b in ranges]
    if len(parts) > limit:
        rest = len(parts) - limit
        parts = parts[:limit] + [f"... ({rest} more ranges, {len(pages)} pages total)"]
    return ", ".join(parts)


def _native_issue(document: IndexDocument) -> Issue | None:
    try:
        _prepare_document(document)
    except Exception as exc:
        detail = ""
        try:
            raw = document.filesystem_path.read_bytes()
        except OSError:
            raw = b""
        if isinstance(exc, ValueError) and "binary content" in str(exc):
            detail = _nul_detail(raw)
        elif isinstance(exc, UnicodeDecodeError):
            detail = f"invalid UTF-8 at byte {exc.start}"
        return Issue(document.logical_path, f"{type(exc).__name__}: {exc}", detail)
    return None


def _pdf_text_layer_issue(path: Path, rel_path: str) -> Issue | None:
    try:
        reader = PdfReader(path, strict=False)
        if reader.is_encrypted:
            return Issue(rel_path, "encrypted PDFs are not supported")
        bad_pages: list[int] = []
        for page_number, page in enumerate(reader.pages, 1):
            try:
                extracted = page.extract_text() or ""
            except Exception:
                continue
            normalized = normalize_text(extracted, preserve_layout=True)
            try:
                inspect_text_payload(normalized.encode("utf-8"))
            except (ValueError, UnicodeEncodeError, UnicodeDecodeError):
                bad_pages.append(page_number)
    except Exception as exc:
        return Issue(rel_path, f"{type(exc).__name__}: {exc}", "PDF text-layer scan failed")
    if not bad_pages:
        return None
    return Issue(
        rel_path,
        "ValueError: binary content in a text document",
        f"extracted PDF text contains NUL on pages {_compact_pages(bad_pages)}",
    )


def _docx_issue(path: Path, rel_path: str) -> Issue | None:
    raw = path.read_bytes()
    if b"\x00" in raw:
        # OOXML zip files are binary; only extracted text is indexed.
        from .parsers.docx import parse_docx
        from .document import DEFAULT_LIMITS

        try:
            parsed = parse_docx(path, DEFAULT_LIMITS)
        except Exception as exc:
            return Issue(rel_path, f"{type(exc).__name__}: {exc}", "DOCX parse failed")
        pages = [
            block.index
            for block in parsed.blocks
            if "\x00" in block.text
        ]
        if not pages:
            return None
        return Issue(
            rel_path,
            "ValueError: binary content in a text document",
            f"extracted DOCX text contains NUL in {len(pages)} block(s)",
        )
    return None


def _note(progress: Callable[[str], None] | None, message: str) -> None:
    if progress:
        progress(message)


def check_folder(
    root: Path,
    *,
    source: str | None = None,
    full: bool = False,
    materialized_dir: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> CheckReport:
    """Return every file that would abort `index_snapshot` for this folder.

    Default mode does not embed and does not write an index. It checks native
    text files with the same decoder the indexer uses, then scans PDF/DOCX
    extracted text for NUL bytes that would land in generated Markdown.

    `--full` materializes rich documents into a temp directory and runs the
    real prepare path (still no embeddings). `--materialized` checks already
    generated Markdown instead of re-extracting.
    """
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"not a directory: {root}")
    name = source or root.name
    files, skipped = walk_supported(root, "local")
    native_files = [path for path in files if path.suffix.lower() in DOC_EXTENSIONS]
    rich_files = [path for path in files if path.suffix.lower() in RICH_DOCUMENT_EXTENSIONS]
    report = CheckReport(
        root=root,
        source=name,
        native=len(native_files),
        rich=len(rich_files),
        skipped=skipped,
    )

    if full:
        _note(progress, f"materializing {len(rich_files)} rich documents into a temp directory")
        with tempfile.TemporaryDirectory(prefix="docs-mcp-check-") as tmp:
            materialize_source(name, root, Path(tmp))
            documents = discover_index_documents(name, root, Path(tmp))
            report.documents = len(documents)
            for position, document in enumerate(documents, 1):
                _note(progress, f"prepare {position}/{len(documents)} {document.logical_path}")
                issue = _native_issue(document)
                if issue is not None:
                    report.issues.append(
                        Issue(issue.path, issue.error, issue.detail, position)
                    )
        return report

    if materialized_dir is not None:
        documents = discover_index_documents(name, root, materialized_dir)
        report.documents = len(documents)
        for position, document in enumerate(documents, 1):
            _note(progress, f"prepare {position}/{len(documents)} {document.logical_path}")
            issue = _native_issue(document)
            if issue is not None:
                report.issues.append(
                    Issue(issue.path, issue.error, issue.detail, position)
                )
        return report

    documents = sorted(
        native_documents(name, root),
        key=lambda document: document.logical_path,
    )
    report.documents = len(documents)
    for position, document in enumerate(documents, 1):
        _note(progress, f"native {position}/{len(documents)} {document.logical_path}")
        issue = _native_issue(document)
        if issue is not None:
            report.issues.append(Issue(issue.path, issue.error, issue.detail, position))

    for index, path in enumerate(rich_files, 1):
        rel_path = path.relative_to(root).as_posix()
        _note(progress, f"rich {index}/{len(rich_files)} {rel_path}")
        suffix = path.suffix.lower()
        if suffix == ".pdf":
            issue = _pdf_text_layer_issue(path, rel_path)
        elif suffix == ".docx":
            issue = _docx_issue(path, rel_path)
        else:
            continue
        if issue is not None:
            report.issues.append(issue)
    return report


def format_report(report: CheckReport) -> str:
    lines = [
        f"folder: {report.root}",
        f"source: {report.source}",
        f"native text documents: {report.native}",
        f"rich documents: {report.rich}",
        f"skipped hidden/unsupported: {report.skipped}",
        f"checked index documents: {report.documents}",
    ]
    if not report.issues:
        lines.append("result: index would not fail on checked files")
        if report.rich and report.documents == report.native:
            lines.append(
                "note: PDF/DOCX were text-layer scanned only. "
                "Re-run with --full to materialize and prepare generated Markdown."
            )
        return "\n".join(lines)

    lines.append(f"result: index WOULD FAIL ({len(report.issues)} file(s))")
    first = report.issues[0]
    if first.position is not None:
        lines.append(
            f"first abort: document {first.position}/{report.documents} {first.path}"
        )
    for issue in report.issues:
        location = f"#{issue.position} " if issue.position is not None else ""
        lines.append(f"  ! {location}{issue.path}: {issue.error}")
        if issue.detail:
            lines.append(f"      {issue.detail}")
    return "\n".join(lines)
