"""
Ingest tests/corpus/ the way the golden set expects it: most pages public, a few restricted.

    python scripts/ingest_corpus.py            # engg, mba, bba
    python scripts/ingest_corpus.py --dry-run  # report the split, post nothing

tests/eval/golden_set.yaml names, per tenant, a page range that must be ingested at
classification 2 so the above_clearance questions have something to be refused. Everything
else goes in at 1 (internal), which a student at clearance 1 can read. One PDF therefore
becomes two documents:

    <file>.pdf              the public pages, external_id = the file name
    <file>.pdf#restricted   the restricted pages

The external_id of the public part is the bare file name on purpose: it is what the golden
set's `source.document` says, and what isolation_held() matches on.

Posts are small (20k chars, ~17 chunks) and spaced out, because Gemini's free tier caps
embedding tokens per minute and the API's breaker opens after five refusals. Re-running is
safe: external_ids are stable, so a part that already landed is replaced, not duplicated.

Logs in as admin@{tenant}.edu (clearance 3), because a student cannot write classification 2.
Password resolution is ingest_pdfs.py's: --password, INGEST_PASSWORD, DEMO_PASSWORD.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import httpx
import yaml
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).parent))
from ingest_pdfs import MAX_BODY, Session, _detail, resolve_password, split_body  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "eval" / "golden_set.yaml"
CORPUS = ROOT / "tests" / "corpus"
TENANTS = ("engg", "mba", "bba")
PUBLIC, RESTRICTED = 1, 2


@dataclass(frozen=True)
class Part:
    external_id: str
    title: str
    classification: int
    text: str
    pages: str


def _clean(text: str) -> str:
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_pdf(path: Path, restricted: list[tuple[int, int]]) -> list[Part]:
    """Two parts per file: pages outside `restricted` (1-based, inclusive) and pages inside."""
    reader = PdfReader(path)
    pages = [p.extract_text() or "" for p in reader.pages]
    title = (reader.metadata.title if reader.metadata else "") or path.stem

    def inside(n: int) -> bool:
        return any(lo <= n <= hi for lo, hi in restricted)

    pub = [t for i, t in enumerate(pages, 1) if not inside(i)]
    res = [t for i, t in enumerate(pages, 1) if inside(i)]
    parts = [Part(path.name, title, PUBLIC, _clean("\n\n".join(pub)), f"{len(pub)} pages")]
    if res:
        parts.append(
            Part(
                f"{path.name}#restricted",
                f"{title} (restricted)",
                RESTRICTED,
                _clean("\n\n".join(res)),
                f"{len(res)} pages",
            )
        )
    return [p for p in parts if p.text]


def restricted_ranges(golden: dict, tenant: str) -> list[tuple[int, int]]:
    return [
        (int(e["pages"][0]), int(e["pages"][1]))
        for e in golden.get("corpus_classification", {}).get(tenant, [])
    ]


async def existing_ids(client: httpx.AsyncClient, session: Session) -> set[str]:
    """Every external_id this login can see. Admin sees all levels, so this is complete."""
    if session._token is None:
        await session.login()
    ids: set[str] = set()
    before: str | None = None
    while True:
        r = await client.get(
            "/v1/documents",
            params={"limit": 100, **({"before": before} if before else {})},
            headers={"Authorization": f"Bearer {session._token}"},
        )
        r.raise_for_status()
        page = r.json()
        ids.update(d["external_id"] for d in page["items"] if d["chunk_count"] > 0)
        before = page.get("next_before")
        if not before:
            return ids


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--tenant", action="append", choices=TENANTS, help="default: all three")
    ap.add_argument("--password")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--chunk-chars",
        type=int,
        default=20_000,
        help="post size; small keeps each embed call under the per-minute cap",
    )
    ap.add_argument("--sleep", type=float, default=8.0, help="seconds between posts (free-tier rate limit)")
    ap.add_argument(
        "--retries", type=int, default=6, help="waits for a 503 (breaker open) before giving up on a post"
    )
    ap.add_argument(
        "--no-skip", action="store_true", help="re-post parts that already landed (default: skip them)"
    )
    a = ap.parse_args(argv)

    golden = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))
    tenants = tuple(a.tenant) if a.tenant else TENANTS
    password = None if a.dry_run else resolve_password(a.password)
    if not a.dry_run and not password:
        # The seed's dev-only default. Fine on a laptop; the seed itself refuses it in prod.
        password = "demo-password-123"

    rc = 0
    async with httpx.AsyncClient(base_url=a.base_url, timeout=300) as client:
        for tenant in tenants:
            files = sorted(p for p in (CORPUS / tenant).glob("*.pdf") if "-" in p.stem)  # the trimmed ones
            session = None if a.dry_run else Session(client, tenant, f"admin@{tenant}.edu", password)
            done = set() if (a.dry_run or a.no_skip) else await existing_ids(client, session)
            for f in files:
                for part in split_pdf(f, restricted_ranges(golden, tenant)):
                    bodies = split_body(part.text, min(a.chunk_chars, MAX_BODY))
                    if a.dry_run:
                        print(
                            f"{tenant:<5} {part.external_id:<48} L{part.classification} {part.pages:>9} "
                            f"{len(part.text):>8} chars {len(bodies)} post(s)"
                        )
                        continue
                    chunks = 0
                    skipped = 0
                    for i, body in enumerate(bodies, 1):
                        xid = part.external_id if i == 1 else f"{part.external_id}#{i}"
                        if xid in done:
                            skipped += 1
                            continue
                        r = await session.post_document(
                            {
                                "title": part.title,
                                "body": body,
                                "external_id": xid,
                                "source": "corpus",
                                "classification": part.classification,
                            }
                        )
                        if r.status_code != 201:
                            print(f"{tenant:<5} {xid:<48} FAILED {_detail(r)}")
                            rc = 1
                            break
                        chunks += r.json()["chunk_count"]
                        await asyncio.sleep(a.sleep)
                    else:
                        print(
                            f"{tenant:<5} {part.external_id:<48} L{part.classification} {part.pages:>9} "
                            f"{chunks:>5} chunks"
                        )
    return rc


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
