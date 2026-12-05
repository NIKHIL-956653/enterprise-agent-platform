"""Trim the downloaded OpenStax books down to a committable eval corpus.

The books are 60-260 MB each; GitHub rejects anything over 100 MB and a repo
should not carry a textbook in its history regardless. This keeps a chosen page
range from each and writes it beside the original.

    python scripts/trim_corpus.py --report
    python scripts/trim_corpus.py --extract engg 42 190

--report prints each PDF's page count and top-level outline, so the page ranges
can be chosen from the real chapter boundaries rather than guessed.

--extract writes tests/corpus/<tenant>/<tenant>-p<first>-<last>.pdf and leaves
the source file alone. Pages are 1-based and inclusive, matching what --report
prints and what a PDF reader shows.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pypdf import PdfReader, PdfWriter

CORPUS = Path("tests/corpus")
TENANTS = ("engg", "mba", "bba")
MAX_MB = 25.0  # well under GitHub's 100 MB hard limit, and sane for a clone


def source_pdf(tenant: str) -> Path:
    return CORPUS / tenant / f"{tenant}.pdf"


def mb(path: Path) -> float:
    return path.stat().st_size / 1_000_000


def report() -> int:
    missing = 0
    for tenant in TENANTS:
        src = source_pdf(tenant)
        print(f"\n=== {tenant} ===")
        if not src.exists():
            print(f"  MISSING: {src}")
            missing += 1
            continue

        reader = PdfReader(src)
        print(f"  {src}  {mb(src):.1f} MB  {len(reader.pages)} pages")

        try:
            outline = reader.outline
        except Exception as exc:  # a malformed outline should not stop the report
            print(f"  (no readable outline: {exc})")
            continue

        shown = 0
        for item in outline:
            if isinstance(item, list):
                continue  # nested children; top level is enough to pick ranges
            try:
                page = reader.get_destination_page_number(item) + 1
            except Exception:
                continue
            print(f"  p{page:>5}  {item.title}")
            shown += 1
            if shown >= 60:
                print("  ... (truncated)")
                break
        if shown == 0:
            print("  (no top-level outline entries)")

    return missing


def extract(tenant: str, first: int, last: int) -> int:
    src = source_pdf(tenant)
    if not src.exists():
        print(f"MISSING: {src}", file=sys.stderr)
        return 1

    reader = PdfReader(src)
    total = len(reader.pages)
    if not 1 <= first <= last <= total:
        print(f"bad range {first}-{last}; {tenant} has {total} pages", file=sys.stderr)
        return 1

    writer = PdfWriter()
    for i in range(first - 1, last):
        writer.add_page(reader.pages[i])

    out = src.with_name(f"{tenant}-p{first}-{last}.pdf")
    with out.open("wb") as fh:
        writer.write(fh)

    size = mb(out)
    print(f"wrote {out}  {size:.1f} MB  {last - first + 1} pages")
    if size > MAX_MB:
        print(f"  WARNING: over {MAX_MB:.0f} MB - take fewer pages", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report", action="store_true", help="page counts and outlines")
    ap.add_argument(
        "--extract",
        nargs=3,
        metavar=("TENANT", "FIRST", "LAST"),
        help="write a page range to a new PDF (1-based, inclusive)",
    )
    args = ap.parse_args()

    if args.report:
        return report()
    if args.extract:
        tenant, first, last = args.extract
        if tenant not in TENANTS:
            print(f"tenant must be one of {TENANTS}", file=sys.stderr)
            return 1
        return extract(tenant, int(first), int(last))

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
