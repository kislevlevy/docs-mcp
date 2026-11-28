"""MCP server: tools over the hybrid index, Streamable HTTP, stateless.

Everything is served out of the SQLite index — the server never touches the docs
tree, so there is no path-traversal surface and the container needs no docs mount.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
import threading
from typing import Literal

import anyio.to_thread
from mcp import types
from mcp.server import MCPServer
from mcp.server.caching import CacheHint
from pydantic import BaseModel, Field

from . import store
from .config import settings

HEALTH_PATH = "/health"

# ---------------------------------------------------------------- db handles

_local = threading.local()


def db() -> sqlite3.Connection:
    """One read-only connection per thread, reopened after an atomic rebuild."""
    conn = getattr(_local, "conn", None)
    signature = None
    try:
        stat = settings.db_path.stat()
        signature = (stat.st_dev, stat.st_ino)
    except OSError:
        pass
    if conn is None or getattr(_local, "signature", None) != signature:
        if conn is not None:
            conn.close()
        conn = store.connect(settings.db_path, read_only=True)
        _local.conn = conn
        _local.signature = signature
    return conn


def _read(operation, *args, **kwargs):
    """Keep multi-query results on one SQLite snapshot during incremental sync."""
    conn = db()
    conn.execute("SAVEPOINT mcp_read")
    try:
        return operation(conn, *args, **kwargs)
    finally:
        conn.execute("RELEASE mcp_read")


EMPTY_INDEX_HINT = "The documentation index is empty. Run: docs-mcp sync"


def _indexed() -> bool:
    conn = db()
    if not store.schema_ready(conn):
        return False
    return conn.execute("SELECT 1 FROM files LIMIT 1").fetchone() is not None


# ---------------------------------------------------------------- result models


class SourceInfo(BaseModel):
    source: str = Field(description="Identifier to pass to search_docs(source=...).")
    files: int
    chunks: int
    indexed_at: str | None = Field(
        default=None, description="UTC timestamp of the last index run."
    )
    units: list[int] = Field(
        default_factory=list,
        description="Known course units available for filtered search.",
    )
    sample_titles: list[str] = Field(
        default_factory=list, description="A few document titles, to convey scope."
    )
    description: str | None = None
    sync_status: str | None = None
    index_status: str | None = None


class SourceList(BaseModel):
    sources: list[SourceInfo]
    total_files: int
    total_chunks: int


class SearchHit(BaseModel):
    chunk_id: int = Field(
        description="Pass to fetch_chunk to widen context around this hit."
    )
    source: str
    path: str = Field(
        description="Pass to fetch_doc for indexed section text, or use origin_path for all sections."
    )
    heading_path: str = Field(
        description="Heading breadcrumb locating this passage in its document."
    )
    score: float
    unit: int | None = None
    text: str
    origin_path: str | None = None
    origin_media_type: str | None = None
    section_id: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    page_labels: list[str] = Field(default_factory=list)
    content_kinds: list[str] = Field(default_factory=list)
    extraction_methods: list[str] = Field(default_factory=list)


class SearchResults(BaseModel):
    query: str
    hits: list[SearchHit]


class ChunkPassage(BaseModel):
    chunk_id: int
    source: str
    path: str
    heading_path: str
    text: str
    origin_path: str | None = None
    origin_media_type: str | None = None
    section_id: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    page_labels: list[str] = Field(default_factory=list)
    content_kinds: list[str] = Field(default_factory=list)
    extraction_methods: list[str] = Field(default_factory=list)


class ChunkResult(BaseModel):
    passages: list[ChunkPassage]


class DocResult(BaseModel):
    source: str
    path: str
    title: str
    text: str
    offset: int
    total_chars: int
    origin_path: str | None = None
    origin_media_type: str | None = None
    section_id: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    page_labels: list[str] = Field(default_factory=list)
    extraction_methods: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    next_offset: int | None = Field(
        default=None, description="Pass as offset to continue; null when complete."
    )


# ---------------------------------------------------------------- server

mcp = MCPServer(
    "docs",
    title="Documentation Search",
    version="0.1.0",
    instructions=(
        "Searchable third-party documentation. Call list_sources first to see which libraries are "
        "available, then search_docs with one source and a natural-language question. Search is "
        "hybrid: exact identifiers like prefetch_count work as well as prose. "
        "Use fetch_chunk for nearby passages, fetch_doc for indexed text, and fetch_page to inspect PDF formulas."
    ),
    # Content changes only when the indexer runs, so let clients cache aggressively.
    cache_hints={
        "tools/list": CacheHint(ttl_ms=600_000, scope="public"),
        "resources/list": CacheHint(ttl_ms=600_000, scope="public"),
        "resources/templates/list": CacheHint(ttl_ms=600_000, scope="public"),
        "server/discover": CacheHint(ttl_ms=600_000, scope="public"),
        "resources/read": CacheHint(ttl_ms=300_000, scope="public"),
    },
)


@mcp.tool()
async def list_sources() -> SourceList:
    """List the documentation sets available to search.

    Call this first. Each entry's `source` is the filter value for search_docs.
    """
    rows = await anyio.to_thread.run_sync(lambda: _read(store.list_sources))
    if not rows:
        raise ValueError(EMPTY_INDEX_HINT)
    sources = [SourceInfo(**row) for row in rows]
    return SourceList(
        sources=sources,
        total_files=sum(s.files for s in sources),
        total_chunks=sum(s.chunks for s in sources),
    )


@mcp.tool()
async def search_docs(
    query: str,
    source: str,
    limit: int = settings.default_limit,
    units: list[int] | None = None,
) -> SearchResults:
    """Search the documentation and return the most relevant passages.

    Combines keyword and semantic matching, so both natural-language questions
    ("how do I retry a failed task") and exact identifiers ("acks_late",
    "x-death") work. Search is deliberately scoped to exactly one source.
    Pass units to restrict every result to passages with known unit membership.
    """
    if units is not None and (
        not units or len(units) > 100 or any(u < 1 or u > 2147483647 for u in units)
    ):
        raise ValueError(
            "units must contain 1 to 100 positive course unit numbers (up to 2147483647)"
        )
    limit = max(1, min(limit, 50))
    ready, available = await anyio.to_thread.run_sync(
        lambda: (_indexed(), store.known_sources(db()))
    )
    if not ready:
        raise ValueError(EMPTY_INDEX_HINT)
    # An unknown source name would otherwise return silently empty, leaving the
    # caller unable to tell "nothing matched" from "I misspelled the source".
    if source not in available:
        raise ValueError(
            f"Unknown source: {source}. "
            f"Available: {', '.join(available)}. Call list_sources to see them."
        )
    if not query.strip():
        return SearchResults(query=query, hits=[])
    hits = await anyio.to_thread.run_sync(
        lambda: _read(
            store.search, query, sources=[source], limit=limit, units=units or ()
        )
    )
    return SearchResults(
        query=query,
        hits=[
            SearchHit(
                chunk_id=h.chunk_id,
                source=h.source,
                path=h.path,
                heading_path=h.heading_path,
                score=h.score,
                unit=h.unit,
                text=h.text,
                origin_path=h.origin_path,
                origin_media_type=h.origin_media_type,
                section_id=h.section_id,
                page_start=h.page_start,
                page_end=h.page_end,
                page_labels=list(h.page_labels),
                content_kinds=list(h.content_kinds),
                extraction_methods=list(h.extraction_methods),
            )
            for h in hits
        ],
    )


@mcp.tool()
async def fetch_chunk(source: str, chunk_id: int, context: int = 1) -> ChunkResult:
    """Read a passage found by search_docs, plus `context` neighbouring passages.

    Cheaper than fetch_doc when a hit is nearly right but cut off mid-explanation.
    """
    context = max(0, min(context, 5))
    rows = await anyio.to_thread.run_sync(
        lambda: _read(store.get_chunk, source, chunk_id, context)
    )
    if not rows:
        raise ValueError(f"No such chunk_id in source {source!r}: {chunk_id}")
    return ChunkResult(
        passages=[
            ChunkPassage(
                chunk_id=int(r["id"]),
                source=r["source"],
                path=r["rel_path"],
                heading_path=r["heading_path"],
                text=r["text"],
                origin_path=r["origin_path"],
                origin_media_type=r["origin_media_type"],
                section_id=r["section_id"],
                page_start=r["page_start"],
                page_end=r["page_end"],
                page_labels=json.loads(r["page_labels_json"]),
                content_kinds=json.loads(r["content_kinds_json"]),
                extraction_methods=json.loads(r["extraction_methods_json"]),
            )
            for r in rows
        ]
    )


@mcp.tool()
async def fetch_doc(
    source: str, path: str, offset: int = 0, max_chars: int = 40_000
) -> DocResult:
    """Read indexed text by hit path (one section) or origin_path (all sections).

    Long pages are paginated: when `next_offset` is not null, call again with it
    to continue.
    """
    max_chars = max(1_000, min(max_chars, 200_000))
    offset = max(0, offset)

    def load(conn):
        row = store.get_document(conn, source, path)
        if row is None and store.schema_ready(conn):
            order = store.section_order_sql(conn)
            parts = conn.execute(
                f"SELECT * FROM files fl WHERE source=? AND origin_path=? ORDER BY {order}",
                (source, path),
            ).fetchall()
            if parts:
                metadata = dict(parts[0])
                metadata.update(
                    title=path, section_id=None, page_end=parts[-1]["page_end"]
                )
                for key in (
                    "page_labels_json",
                    "extraction_methods_json",
                    "warnings_json",
                ):
                    values = (v for part in parts for v in json.loads(part[key]))
                    metadata[key] = json.dumps(list(dict.fromkeys(values)))
                passages = conn.execute(
                    f"""SELECT c.text FROM chunks c JOIN files fl ON fl.id=c.file_id
                        WHERE fl.source=? AND fl.origin_path=? ORDER BY {order}, c.ord""",
                    (source, path),
                )
                # Keep at most one requested window in memory even for textbooks.
                position = 0
                pieces = []
                for index, passage in enumerate(passages):
                    part = ("\n\n" if index else "") + passage["text"]
                    start = max(offset - position, 0)
                    stop = min(offset + max_chars - position, len(part))
                    if start < stop:
                        pieces.append(part[start:stop])
                    position += len(part)
                return metadata, "".join(pieces), position
        if row is None:
            raise ValueError(
                f"No such document: {source}/{path} (use search_docs to find valid paths)"
            )
        text = store.document_text(conn, int(row["id"]))
        return row, text[offset : offset + max_chars], len(text)

    row, window, total = await anyio.to_thread.run_sync(_read, load)
    end = offset + len(window)
    return DocResult(
        source=source,
        path=path,
        title=row["title"] or path,
        text=window,
        offset=offset,
        total_chars=total,
        origin_path=row["origin_path"],
        origin_media_type=row["origin_media_type"],
        section_id=row["section_id"],
        page_start=row["page_start"],
        page_end=row["page_end"],
        page_labels=json.loads(row["page_labels_json"]),
        extraction_methods=json.loads(row["extraction_methods_json"]),
        warnings=json.loads(row["warnings_json"]),
        next_offset=end if end < total else None,
    )


@mcp.tool()
async def fetch_page(
    source: str, origin_path: str, page: int, format: Literal["image", "text"] = "image"
) -> types.CallToolResult:
    """Read a 1-based physical PDF page by origin_path. Use image to verify formulas, or text for native page text."""

    def render():
        conn = db()
        if not store._table_exists(conn, "pdf_originals"):
            raise ValueError(
                "Page images require an index built with docs-mcp sync --rebuild"
            )
        row = conn.execute(
            """SELECT p.data FROM pdf_originals p JOIN sources s ON s.id=p.source_id
               WHERE s.name=? AND p.origin_path=? AND ? BETWEEN 1 AND p.page_count""",
            (source, origin_path, page),
        ).fetchone()
        if row is None:
            raise ValueError("No such indexed PDF or physical page in this source")
        pages = ["-f", str(page), "-l", str(page)]
        if format == "text":
            command = ["pdftotext", *pages, "-layout", "-enc", "UTF-8", "-", "-"]
        else:
            command = ["pdftoppm", *pages, "-singlefile", "-scale-to", "2000", "-png", "-"]
        try:
            result = subprocess.run(
                command,
                input=row["data"],
                capture_output=True,
                check=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(
                "Page rendering failed. Check the Poppler installation and PDF."
            ) from exc
        if format == "text":
            text = result.stdout.decode("utf-8").strip()
            if not text:
                raise ValueError("Page has no native text. Use fetch_page with format='image'.")
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)])
        if not result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Page renderer returned an empty or invalid image")
        return types.CallToolResult(
            content=[
                types.ImageContent(
                    type="image",
                    mime_type="image/png",
                    data=base64.b64encode(result.stdout).decode("ascii"),
                )
            ]
        )

    return await anyio.to_thread.run_sync(render)


@mcp.resource("docs://{source}/{+path}", mime_type="text/markdown")
async def doc_resource(source: str, path: str) -> str:
    """A documentation page, addressed as docs://<source>/<path>."""

    def load() -> str:
        row = store.get_document(db(), source, path)
        if row is None:
            raise ValueError(f"No such document: {source}/{path}")
        return store.document_text(db(), int(row["id"]))

    return await anyio.to_thread.run_sync(load)


@mcp.custom_route(HEALTH_PATH, methods=["GET"])
async def health(_request):  # noqa: ANN001 - starlette Request
    from starlette.responses import JSONResponse

    ready = await anyio.to_thread.run_sync(_indexed)
    return JSONResponse(
        {"status": "ok" if ready else "empty-index"}, status_code=200 if ready else 503
    )
