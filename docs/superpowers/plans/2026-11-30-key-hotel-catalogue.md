# KEY Hotel Catalogue Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development. Use test-driven-development for behavior changes and verification-before-completion before claims.

**Goal:** Update the recurring KEY collector and discounts Sheet for city → exact hotel → programme → scoped privileges, plus separately dated public hotel offers.

**Architecture:** Extend the existing KEY snapshot additively to schema2. A dedicated public collection module validates/indexes the version2 source and fetches bounded public property offer slices. The Python adapter emits hotel/programme records and public campaign records, preserving legacy IDs. Existing Sheets publishers handle the larger validated volume with source-aware limits and existing non-destructive reconciliation.

**Tech Stack:** Node22 built-ins, existing Python normalization/Sheets pipeline, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-11-30-key-hotel-catalogue.md`.

## Global Constraints

- KEY only; no Konsierge/Only Assist changes. Existing PDF archive and user filters/manual columns must survive.
- Use exact public source fixtures; no synthetic commercial text. Do not access member scopes or send messages/reservations.
- Missing programme clauses are unknown, not inherited from another programme. Booking dates, stay dates, blackouts, source asOf and fetched_at are different facts.
- Add explicit coverage; reject malformed catalogue/cross references. Partial offers must not retire prior records. Keep bounded memory, request concurrency/deadlines, data and Sheets size.
- One implementation worker at a time; each task gets its own fresh reviewer. Controller handles release and final independent readback.

## Review Focus

Programme scope isolation; city reference integrity; stable IDs; unknown terms; source-defined offer activity; private/public separation; edition consistency; runtime/volume limits; safe failure/reconciliation; reader clarity and preservation.

## Task 1: Collect the public hotel catalogue and public property offers

**Files:** Create `key/hotel-collection.mjs`, add exact trimmed fixtures under `key/fixtures/`, extend `key/refresh.mjs`, `key/refresh.test.mjs` (and new module test if useful; ensure workflow executes it), `.github/workflows/refresh-key.yml` deadline only if necessary. Do not commit generated full snapshots yet.

- [ ] RED tests from real downloaded catalogue and Rosewood public response for indexing, scope isolation, missing benefit refs, malformed crossreferences and edition mismatch.
- [ ] Preserve legacy output and IDs. Add `hotel_collection` with source `version`, `asOf`, `edition`, cities, destinations, hotels, benefits, offerWindows, `public_offers` and explicit `coverage`; preserve necessary raw/source labels without carrying personal/user state.
- [ ] Fetch catalogue (bounded max15MB) and public-property slices (bounded1MB), no auth identity. Target active offerWindows using source's day semantics, bounded concurrency8, request timeout10s, at most one retry for transient failures, overall public-offer deadline <=800s. Non-retryable access/shape errors are explicit failures; no member endpoints. Report planned/succeeded/failed/notattempted counts and IDs with causes, not full raw errors.
- [ ] Validate literal types/IDs/refs/date shapes and complete receipt edition/hotel consistency, dedupe identical offers, reject conflicting duplicates. Keep booking and stay windows/blackouts and terms as source fields. Activity matches source predicate.
- [ ] Fetch and include complete hotel catalogue even if a public offer slice fails; mark offer coverage partial. Fatal invalid catalogue must not replace last successful snapshot. Write snapshot/status safely only after validation.
- [ ] Add source URLs, catalogue/offer provenance hashes, explicit public-only coverage and correct overall status. remote_ok continues to mean legacy remote overrides only.
- [ ] Test network boundary failures with real response fixtures; avoid hardcoded current whole-catalogue counts as production thresholds. Run Node suite and live build to a scratch output (not checked-in catalog), recording timing/counts/bytes. Commit code/fixture changes and task report.

**Handoff contract:** `hotel_collection` retains source catalogue field names above, `public_offers` each is the validated literal source object, and `coverage` precisely states counts + completeness. Task2 consumes this documented contract; confirm names in report. Live input evidence: `/workspace/scratch/25a892e6a1b0/key-live-inspection/` includes catalogue, collection.js and Rosewood response. Verify `/partners` route against source router before emitting links.

## Task 2: Integrate scoped hotel records and scalable publication

**Files:** `loyalty/adapters.py` (prefer focused `loyalty/key_hotels.py` for new mapping), `loyalty/collect_normalized.py`, relevant source config/runtime, `loyalty/sheets_normalized.py`, shared publisher bounds only where evidenced, `loyalty/unified_normalization.py` / `catalogue_view.py` only for source-specific scope/reader integration, focused tests and operations docs.

- [ ] RED tests from Task1 real fixtures: separate Rosewood Elite/Virtuoso/Tablet Plus;35 no-programme catalogue entries remain explicit; exact city lookup; literal benefits; correct booking/stay dates; no invented rate from2026/$100/thirdnight.
- [ ] Emit stable IDs based on hotel ID and programme identity (not text or index), separate promo IDs. Preserve legacy28 IDs. Include city and programme in reader-facing context while retaining exact hotel name and parent programme/source KEY. Confirm reader dedupe cannot merge hotel/programme scopes or distinct offers. Missing terms have an explicit warning/catalogue status.
- [ ] Collect KEY using actual snapshot completion timestamp and a bounded runtime consistent with Task1; correctly cancel/kill child on timeout. Coverage includes each catalogue and offer denominator. Partial snapshot reports partial and cannot retire prior records.
- [ ] Audit volume using actual complete catalogue; keep all10,056 programme links and no-programme hotels, expected public offers, no old3,000 clipping. Raise bounded budgets only as needed and source-aware, including JSON bytes, Sheets row/cell limits, batch size and derived tables. No broad unlimited budgets.
- [ ] Preserve Sheets formulas/user filters/manual columns/archive and other source lifecycle. Validate no lost rows, no ambiguous per-programme entitlements, no >40k cell, no derivation overflow.
- [ ] Document source shape, public/private coverage and operational limits. Run focused tests, then full Python+Node suite once on completed tree. Produce full live normalized/projection counts and source/date sample evidence in report. Commit.

## Task 3: Verify and publish the reviewed KEY update

**Controller release work:** No new production logic. Whole-branch independent review after Task1/2 task reviews; one fix wave if needed.

- [ ] Verify current main has no conflicting unreviewed changes. Push feature branch, create PR with concrete problem/behavior/test evidence, inspect CI, merge only when gates pass (already authorized update scope).
- [ ] Refresh and persist new KEY snapshot via reviewed source collector; dispatch scoped `sources:key` loyalty sync using existing request mechanism. Avoid recollecting unrelated sources.
- [ ] Read native Sheet metadata/cells and independently confirm programme separation/city/source links/coverage and actual counts, retained PDF archive and user controls. Check visible rendering where available.
- [ ] Final answer in Russian states actual published format/counts/verified status and remaining limits under «Открытия, нюансы и допущения». Do not claim authenticated/private offer coverage.
