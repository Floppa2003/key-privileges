# KEY hotel catalogue format

## Approved scope

The user asks to update the KEY/thekey source format after verifying its new city and hotel catalogue. This is KEY at https://traveltg-bot.netlify.app/, not Konsierge or Only Assist. The update includes the recurring collector, normalizer and existing discounts spreadsheet. Preserve existing source records and user controls.

## Required behavior

1. Retain the 23 legacy programme cards and general specials using their existing IDs. Extend the snapshot to include the public version-2 hotel catalogue at `/assets/collection/catalog.json`.
2. Keep exact source hotel IDs/names, city keys and names, brand/group, programme names and their benefit references. A hotel/programme pair is its own entitlement scope. Missing benefit clauses must remain explicitly unknown. Hotels without programmes remain represented as catalogue entries without invented entitlements.
3. Use the source's observed `/partners?hotel=<id>` route for hotel details (confirm index/router path), and `/partners?offer=<id>` for separate public offers. Preserve raw provenance, catalogue edition/asOf, fresh observation time and hashes.
4. Collect public hotel specials through the UI-observed POST `/.netlify/functions/hotel-collection-offers` with `{scope:'public-property',id:<hotel-id>}` for hotels whose published offerWindows are currently active. Validate edition, hotel association, unique offer IDs, complete date/blackout fields and literal terms. Preserve booking and stay windows separately. The source's active predicate includes booking windows/blackouts and stay end. Do not query authenticated `catalog`/`diamond-filter` scopes or infer personal offer terms from badges.
5. Explicit coverage must distinguish complete hotel indexing, known programme links with/without terms, public offer candidates/succeeded/failed, and excluded private content. Empty static `offers` is not proof of no offers. Failure or partial collection must not retire existing offers or silently publish a truncated catalogue.
6. Publish the exact hotel/programme and offer records into the current normalized/reader pipeline, preserving KEY as the parent source and all other source/manual/document data. Make city and programme visible, searchable and unambiguous in the existing reader format. Do not globally redesign the Sheet or reset user filters.
7. Support the actual source size (5,578 hotels, 10,056 programme links in the observed edition) with explicit bounded sizes, deadlines, concurrency, batching and readback. Do not globally remove safety limits or clamp records to the old 3,000 limit. Reconcile only sources included in the run.
8. Use exact public source fixtures; no invented commercial wording. Fault injection into these fixtures is permitted for malformed data/failure tests. Meaningful regressions cover cross-programme isolation, missing terms, city lookup, date separation, partial/failure preservation, row/byte bounds and actual projection volume.

## Evidence

Public catalogue downloaded 2026-11-30: SHA256 912389359b21611191cb7c3c82ba7968dcefd901b67ee308fe4d643ed44e239b, version2, edition f65917b811e0167be641224a, asOf2026-11-28. Live source contains48 curated cities and2047 additional destinations. Public Rosewood Bangkok response confirms offer01a2140a-a725-7632-b4ea-f3e9da934c40, «Третья ночь в подарок», booking/stay2026-11-25..2026-12-31, minimum3nights, newbookings, nonstacking.

## Acceptance

- Fresh full public hotel catalogue and bounded public offer collection pass validation; report actual coverage/counts, no unsupported completeness claim.
- Legacy IDs retained; Rosewood Bangkok Rosewood Elite/Virtuoso/Tablet Plus stay separate; Four Seasons Bangkok programme terms do not leak across records.
- Full Python/Node regression suite passes; concrete scale/projection check passes; independent review has no unresolved important finding.
- Published code/snapshot and Google Sheet read back after mutation. Existing visible controls and document records retained. Any unavailable private terms or incomplete public offer coverage explicitly reported.
