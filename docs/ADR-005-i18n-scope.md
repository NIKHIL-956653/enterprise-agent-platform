# ADR-005 — The i18n foundation ships; the bilingual build stops

**Status:** accepted · **Date:** 2026-12-01 · **Ticket:** EAP-75 · **Migration:** none
**Supersedes:** the v2.0.0 bilingual plan (M6–M10, EAP-L1→L29)

## Context

ADR-005 was reserved for "i18n as data, not branches", the closing ticket of M6 (EAP-L6).
That ADR is not being written. This one takes the number instead, because the decision
worth recording is no longer *how* to build the bilingual product — it is that we are not
building it.

Four of the twenty-nine tickets shipped: EAP-L1→L4, merged and released inside **v1.1.0**,
the pilot release. They make language a stored field rather than a behaviour:

| What landed | Where | Size |
|---|---|---|
| `Language` enum, Unicode-script `detect()` with a confidence flag | `src/eap/i18n/language.py`, `detect.py` | 172 lines |
| Locale formatting — digits, AED in both languages, Asia/Dubai datetimes, bidi isolates | `src/eap/i18n/format.py` | 260 lines |
| Payload language resolution | `src/eap/i18n/payload.py` | 36 lines |
| `language` columns on tenants, users, agent_runs, document_chunks + five named CHECKs | migration `0011` | 93 lines |
| `(tenant_id, language, created_at DESC)` index | migration `0015` | 27 lines |
| Language on run creation, `GET /v1/runs?language=`, UI column and filter | 11 backend files, 3 frontend files | — |

Tests: 1,013 lines across four files, all passing.

The remaining twenty-five tickets — M7's bilingual concierge through M10 — were never
started. No code exists for them.

Two things forced the question. First, an honest assessment of what this repository
demonstrates scored **platform engineering 9 and engineering discipline 8.5, but GenAI
depth 5.5 and evidence of real use 3**. Second, the work that would move those two numbers
was sitting *inside* the bilingual plan: EAP-49, the eval harness, had been routed to
M8/EAP-L16→L21, and EAP-48, hybrid retrieval, was deferred behind it.

So the bilingual build was not merely a different priority. It was the thing blocking the
two weakest areas, with twenty-five tickets of lead time in front of them.

## Options

1. **Finish M6 (L5, L6), then stop.** Two tickets to a clean milestone boundary. Costs the
   Arabic-aware chunker and a message catalogue that nothing would consume, because M7 —
   the first ticket that would read the catalogue — is cancelled.
2. **Revert EAP-L1→L4 out of main.** Requires a new migration to drop four columns, an
   index and five named CHECK constraints from a schema `v1.1.0` already references;
   unpicking fourteen files; and deleting 1,013 lines of passing tests, taking the suite
   from 436 to roughly 310. Gains nothing measurable.
3. **Stop now, keep what shipped, record it here.** Close the sprint at L4, drop L5 and L6,
   delete the v2 roadmap, and re-point M6–M10 at evaluation, retrieval, agent quality,
   production and cost.
4. **Carry on to v2.0.0.** Twenty-five tickets before the eval harness starts.

## Decision

Option 3.

Option 2 is the one worth arguing against explicitly, because "we changed direction" reads
as a reason to revert. It is not. What is on main is not a half-built translation feature
that will confuse a reader. It is a platform where `language` is a first-class column on
tenants, users, runs and chunks, with locale-correct money and datetime formatting and a
tested script detector. Every piece of it stands on its own:

- `format.py` renders AED and Asia/Dubai datetimes correctly. This deployment is in the
  UAE. That is useful whether or not a second language ever arrives.
- `0011`'s five hand-written CHECKs are the reason the language columns cannot fall into
  the `Enum(native_enum=False)` trap that `tenants.status`, `users.role` and
  `agent_runs.status` are still in (EAP-94).
- `0015`'s composite index makes a filtered run page the same single range scan as an
  unfiltered one.
- `detect.py` is the one piece with no consumer if Arabic never arrives. It is 116
  well-tested lines and costs nothing to carry.

Reverting would spend several days and lose 29% of the test suite to make the repository
*less* capable. The cost of keeping it is one paragraph of explanation — this one.

Option 1 fails for a simpler reason: L6's message catalogue exists to be read by M7. With
M7 cancelled, finishing L6 ships a YAML file with no reader and a parity test that guards
nothing.

## Consequences

- **Sprint 6 keeps its number but loses its milestone letter.** Sprints are chronological
  and that history is honest; "M6" belonged to a v2 milestone track that no longer exists,
  and the work it produced was released in v1.1.0, a v1 release. Calling it M6 of v2 was
  always the inaccuracy. The new M6–M10 start at Sprint 7.
- **The EAP-L series ends at L4 and is never reused.** L5 and L6 are marked dropped in the
  backlog with their reasons. L7→L29 are deleted rather than left standing as a
  twenty-five-ticket plan nobody intends to execute.
- **v2.0.0 is no longer a planned version.** The next minor releases continue the v1 line.
- **EAP-49 and EAP-48 return to the main series.** Both were real tickets deferred out of
  Sprint 4; they are now M6 and M7 respectively rather than items buried in a cancelled
  roadmap.
- **Arabic remains reachable.** Nothing here is a one-way door: the columns, the detector
  and the formatter are exactly the foundation a future bilingual build would need. The
  decision is about sequence, not capability.
- **`v1.1.0` is tagged as part of this change.** The Releases section has described it
  since 2026-11-04 but no tag existed, the same drift that affected `v1.0.0` before it.
- **This ADR has no migration and no code.** It is the record of a reversal, filed where
  the reversal would otherwise be invisible.

## Tests

None. No code changes in this ticket. The existing 1,013 lines of i18n tests continue to
run unchanged, and the suite stays at 436 passing.
