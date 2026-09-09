#!/usr/bin/env python3
"""Check whether a local docs folder would fail indexing. Does not embed.

Examples:

    uv run python scripts/check_index_folder.py docs/calculus-1
    uv run python scripts/check_index_folder.py docs/calculus-1 --full
    uv run python scripts/check_index_folder.py docs/calculus-1 \\
        --materialized .docs-mcp/materialized --source calculus-1
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from docs_mcp.check import check_folder, format_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Find files that would abort docs-mcp indexing for a local folder. "
            "Does not write an index or run embeddings."
        )
    )
    parser.add_argument("folder", type=Path, help="local source directory to check")
    parser.add_argument(
        "--source",
        help="source name (default: the folder name)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="materialize PDF/DOCX into a temp dir and run the real prepare path",
    )
    parser.add_argument(
        "--materialized",
        type=Path,
        help="check already-generated Markdown under this materialized root",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="only print the final report",
    )
    args = parser.parse_args(argv)
    progress = None if args.quiet else (lambda message: print(message, file=sys.stderr, flush=True))
    try:
        report = check_folder(
            args.folder,
            source=args.source,
            full=args.full,
            materialized_dir=args.materialized,
            progress=progress,
        )
    except (FileNotFoundError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(format_report(report))
    return 1 if report.would_fail else 0


if __name__ == "__main__":
    sys.exit(main())
