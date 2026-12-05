# Evaluation corpus — sources and licence

The PDFs in this directory are the fixed corpus the evaluation harness (EAP-49)
retrieves against. They are **not** the demo material: `demo-docs/` holds that, is
gitignored, and contains student credentials. Nothing from `demo-docs/` belongs here.

## What is committed

Each file is a page range taken from a full OpenStax textbook with
`scripts/trim_corpus.py`, then recompressed. The full books are 60–260 MB each,
which GitHub rejects outright above 100 MB; the extracts total 48 MB.

| Tenant | File | Book | Pages taken |
|---|---|---|---|
| `engg` | `engg/engg-college-physics-ch18-19.pdf` | College Physics 2e | 803–886 (ch 18–19) |
| `mba` | `mba/mba-principles-management-ch10-14.pdf` | Principles of Management | 285–454 (ch 10–14) |
| `bba` | `bba/bba-intro-business-ch6-7-9.pdf` | Introduction to Business 2e | 201–264, 309–340 (ch 6, 7, 9) |

Recompression re-encodes embedded images at a lower quality and deflates content
streams. Extracted text is byte-identical to the source — verified at build time —
so retrieval sees exactly what the full book would give it. The figures carry no
retrieval signal, because `scripts/ingest_pdfs.py` reads text through pypdf.

## Why these chapters

The ranges were chosen to make the eval discriminating rather than easy.

- **`mba` ch 10–14 and `bba` ch 6, 7, 9 deliberately overlap.** Both cover
  leadership, organisational structure and employee motivation, in two different
  textbooks. A question put to one tenant has a plausible-looking answer sitting in
  the other tenant's corpus. If row-level security or the retrieval filter leaks,
  these questions catch it — a passing score on unrelated corpora would not.
- **`engg` ch 18 and 19 are both titled around "Electric Field".** Adjacent,
  genuinely confusable material, which is where cosine-only retrieval tends to fail
  and where reranking (EAP-80) should show a measurable gain.
- **`engg` is otherwise unrelated to the other two**, which gives clean
  no-answer-in-corpus cases: a management question asked inside `engg` must produce
  a refusal, not a confident wrong answer.

## Licence and attribution

All three books are published by OpenStax, Rice University, under
**Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International
(CC BY-NC-SA 4.0)** — https://creativecommons.org/licenses/by-nc-sa/4.0/

As the licence requires, access the free originals at:

- College Physics 2e — https://openstax.org/books/college-physics-2e/pages/1-introduction
- Principles of Management — https://openstax.org/books/principles-management/pages/1-introduction
- Introduction to Business 2e — https://openstax.org/books/introduction-business-2e/pages/1-introduction

Three obligations follow from that licence and apply to this directory:

1. **Attribution** — this file. Keep it with the PDFs.
2. **NonCommercial** — these extracts may not be used commercially. If this platform
   is ever sold or put behind a paid tier, the corpus has to be replaced. Public-domain
   alternatives that carry no such restriction: NASA NTRS and NIST publications
   (US federal works), and the World Bank Open Knowledge Repository (CC BY 3.0 IGO).
3. **ShareAlike** — anything derived from these PDFs carries the same licence. That
   covers the extracts themselves and any committed text or embedding fixtures built
   from them. It does not extend to the platform's source code, which is separate.
