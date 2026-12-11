# Normalized public loyalty collection

The current pipeline is v2: `collect_normalized.py` -> `normalized.json` / `offers.jsonl` -> `sheets_normalized.py`.

- [Data contract and source-specific routes](NORMALIZED.md)
- [Machine-readable offer schema](offer.schema.json)
- [Registered source routes](sources_normalized.json)
- [Daily schedule, manual runs and coverage objective](OPERATIONS.md)
- [Deterministic parser completion audit, 14 November 2026](DETERMINISTIC_AUDIT_20261114.md)

Each record keeps a stable ID, program/partner, benefit, conditions, redemption text, lexical rates and promo codes, source dates/status, actual detail URL or shared-page locator, source-specific tables/fields, observation time and integrity hash. Normalization is **not** automatic confirmation of eligibility, current availability or a combinable final price. Unknown dates remain unknown; inspect conditions text too.

## Extraction blockers versus diagnostics

Owner decision, 2026-10-23: public reads do not request, parse or enforce
`robots.txt`, including auxiliary importers and workflow-inline diagnostics.
A missing/unreadable auxiliary file is not evidence that the target page cannot
be read. Historical robots observations may still be decoded for compatibility;
they are not required to accept newly extracted data.

Access-only probes and incomplete inventories remain visible in source health
but do not veto usable extracted records. Partial results keep their errors and
coverage limits; they are not relabelled complete. The health exit status fails
for an actual collector with no usable result, inconsistent record counts, or an
incomplete execution. Probe-only failures do not fail it. The publisher retains
its independent schema, identity and readback checks; a partial/failed inventory
must never retire unrelated or previously successful records.

Actual target HTTP refusals, authentication challenges, TLS verification,
read-only URL/method constraints, request/credit budgets, pacing and data
provenance validation remain in effect. Removing an auxiliary prerequisite does
not promise that a previously unavailable target will respond successfully.

## Running

```sh
# Ubuntu/Debian: the PDF geometry tests require pdftotext.
sudo apt-get update -qq && sudo apt-get install -y poppler-utils
python -m pip install -r loyalty/requirements.txt
python -m unittest discover -s loyalty/tests -v
node --test key/refresh.test.mjs
python -m playwright install --with-deps chromium
xvfb-run -a python loyalty/collect_normalized.py --limit 500
python loyalty/sheets_normalized.py --input loyalty-output/normalized.json
```

The last command is a dry run. On trusted `main`, changing the unique request ID in `loyalty/request.json` dispatches the configured workflow with publication enabled. The workflow preserves the existing WIF/service-account setup and destination secret; no additional user authorization or long-lived key is required.

## Destination and operation

The public publisher updates `parser_offers` (A:Y managed; Z manual comments) and `parser_coverage` (A:N managed; O manual). Complete validated Mac Mir snapshots also refresh the generated `Акции Мир и СБП` tab (A:H), including its regional observation times and removal of the preceding list's obsolete tail. Partial or older snapshots preserve the last complete list. The subsequent private normalization stage updates the common normalized views in the same spreadsheet. Curated benefits, source audit, Yandex/VG and the old `parser_inbox` / `parser_runs` remain untouched. The old `collect.py` / `sheets_sync.py` v1 entrypoints are retained for compatibility, not used by the current scheduled workflow.

Writes are literal, ID-upserted and read back. Failed/missing source observations never delete or expire old offers; consumers must check latest coverage and row observation times. Green workflow status means the pipeline ran, not that every registered site was fully collected.

Mir visits the anonymous catalogue in a normal browser, follows its visible pagination controls and observes the page's own public responses. Production does not send independent filter API requests. The public SBP/Mir switch is observed, both accessible catalog profiles are traversed and overlapping offer IDs deduplicated. Counts are regional and profile-specific, not an all-Russia/personal-account total. Later-page failures retain earlier-page evidence; regional read failures retain their typed HTTP diagnostics.

### SOLO Club

`solo_public_offers` reads the bank's anonymous offers API through one active
profile, `solo_card_products`, corresponding to the
[card-product catalogue](https://bankofgeorgia.ge/en/offers-hub/catalog?productId=3%3B10%3B8%3B9).
Its native filter is `productId=3;10;8;9`, with no `soloCampaign`, category or
brand restriction. It retains complete owned conditions, stable
campaign IDs, dates, card/product restrictions, city scope and linked terms.

The selected products cover SOLO, Mastercard World Elite, Visa Platinum and
Visa Signature. Campaigns marked `soloCampaign=false` are included when they
match this product selection. Their own card, package, spending and activation
conditions remain binding. The single catalogue walk preserves differences
between cards' benefits and limits; catalogue membership does not establish
personal eligibility.

In the fixtures checked on 2026-12-12 (Moscow time), the complete six-page walk
returns 110 unique IDs: all 109 IDs from the former six-profile union, with
unchanged owned fields, plus M Clinic Georgia (`campaign:16545`). After reading
the bank-linked Visa hotel conditions, three reviewed exclusions remain. The
capture produces 107 accepted offers and the separate 18 rule records, for
125 records in total. These are observed
snapshot counts, not fixed expectations for future captures.

M Clinic Georgia is marked `soloCampaign=false`; its text requires payment
with a Wealth Management card. Its literal `Until May 31` wording also
conflicts with the catalogue end date of `31.12.2026`. Both date statements
and the Wealth restriction are retained for review; a matching Mastercard
product does not confirm that a SOLO Club customer can use this offer.

The comparison profile `solo_cards_combined` retains `soloCampaign=true` for
historical and comparative evidence replay. It and the former
`solo`, `visa_travel`, `mastercard_travel`, `visa_platinum_shopping`,
`mastercard_shopping` and `visa_signature_shopping` profiles remain supported
for replay only; scheduled collection uses only `solo_card_products`.
Their mappings are retained in `solo_catalog_profiles.py`.

Coverage records the requested filters, pages and campaign inventory, while
stable campaign IDs prevent duplicate publication. Failed or inconsistent pages
remain visible as partial coverage. Other validated rows can refresh; missing
or blocked rows retain their last complete published conditions and observation
times. An HTTP or parse failure is never interpreted as an empty catalogue.

The current catalogue client ignores legacy `productCode` and `categories`
query keys. The `/catalog/solo` theme and `segment=SOLO` parameter alone also
do not restrict the catalogue to SOLO cards.

A missing English description may use the same campaign's verified Georgian
detail, keeping its language and paired evidence.
Offers whose published conditions do not state a concrete benefit are accounted
for as explicit exclusions. This describes the available evidence, not proof
that the provider has no additional unpublished terms. Named special tariffs may remain without an invented percentage;
disagreeing rates and dates are visibly marked for clarification.

`campaign:15392` (Visa Luxury Hotels) follows the bank's owned Visa link before
classification. It preserves all six listed privileges, availability qualifiers,
booking notice, payment, non-combination and card conditions. Its prior
`no_concrete_partner_benefit` exclusion was incorrect: the bank's short description
did not include the concrete benefits published by Visa. A failed linked read is
an incomplete capture, never a vague-offer exclusion. The further hotel-provider
conditions link remains explicit with `other_linked_terms_not_fetched`.
`campaign:18824` (SOLO x LEAF) remains excluded: the published English and Georgian
tour descriptions state a package and price, without an additional SOLO discount
or bonus. The two not-yet-started campaigns retain their start-date exclusions.

`campaign:17817` (Kutaisi) follows its bank-owned Visa offer and the linked
Operational Information Checklist PDF. The original PDF and its page evidence
are retained with the shared lounge/Fast Track quotas, operational hours, stay,
children, capacity, documents and paid-entry conditions. The bank's end date
remains in force for the bank record; the different Visa period is preserved and
visibly marked as a date conflict. These two source-specific attachments use
projection version 4; versions 1–3 remain supported for historical replay.

`solo_public_rules` separately reads public CMS objects for package cards,
concierge, card-specific insurance and PLUS/MR earning rules. It also reads the
official Visa Georgia pages for DragonPass, international Fast Track, Tbilisi
Fast Track and Visa Concierge, plus their required linked legal PDFs and the
issuer's DragonPass FAQ. The seven card-specific Visa rules supplement the
eleven CMS rules; the two Mastercard airport offers retain their existing
campaign IDs and require their own current issuer FAQ PDFs.
The catalogue consolidation leaves these 18 CMS/Visa rule records and their
separate detailed-terms collection unchanged.

Limits come from owned FAQ answers, card blocks and numbered PDF clauses.
The current bank offer, Visa page and linked PDF remain separately attributed
when they disagree on quotas, validity, spending windows, guests or activation.
Tbilisi access is not labelled free without a literal source price statement.
Airport limits are not inferred from misaligned comparison cells. Wealth terms, resident and
nonresident package branches, points, GEL and USD remain separate. A check mark
does not prove every related charge is waived or that the user is eligible.

PDF links are discovered in current source-owned content. The only cross-host
PDF route is the reviewed bank `/files/<uuid>.pdf` to the same UUID under
`ramad.bog.ge/s3/cms/static/files/`; arbitrary redirects are rejected before
following them. Original bytes are archived by SHA256. A primary document is
linked in the reader, and all required documents, including a second issuer
FAQ where applicable, enter the existing Documents/history catalogue.

Both routes use direct anonymous HTTP in GitHub, without a user browser session
or a Mac job. The existing workflow also runs this pair alone daily at **06:43
UTC / 09:43 Moscow time**, with a separate collection budget and the same
publication queue. The original full-registry schedule remains enabled.
Complete inventories, exclusions, page fingerprints and bounded diagnostics
accompany each capture. Partial captures never retire missing older records;
the independent CMS/Visa groups can refresh successfully while another group
fails. A required PDF failure skips the affected semantic record, preserving
its last complete conditions and observation time instead of publishing a
fresh API-only replacement. Diagnostic events include the failing phase,
request path, native identity and checked selector or HTTP status when known;
public HTTP failures also identify the request/body stage. A bounded exception
chain records types and frame locations without exception messages, source
lines or local variables. Unclassified library failures remain `unknown`;
a secondary Visa-service context-close error cannot hide the original read
failure. The reader uses the existing seven-day observation freshness rule. Future
campaigns stay excluded until their start date. Stable IDs make repeats updates.

```sh
python loyalty/collect_normalized.py --limit 500 \
  --sources solo_public_offers,solo_public_rules
python loyalty/sheets_normalized.py --input loyalty-output/normalized.json
```

The second command validates without writing to Sheets. Curated SOLO rows may
only be disabled after equivalent automated conditions are independently read
back. Additional official Visa limits and unresolved source conflicts remain
separate evidence; partial overlap is not a duplicate.

The independent KEY collector remains unchanged. The public repository/artifacts must never contain spreadsheet exports, destination IDs, Google tokens or personal browser sessions. Artifacts expire after seven days. Following explicit authorization on 2026-09-15, collection runs daily at 05:23 UTC in this repository. The old `LOYALTY_SCHEDULE_ENABLED` opt-in condition is no longer used; the separate existing `LOYALTY_SHEETS_SYNC` publication guard remains. Disable the workflow in Actions to pause it. See `OPERATIONS.md`.

Source access is variable; some registry entries remain probes rather than implemented parsers. Do not infer catalogue completeness from the number of registered routes or from a successful CI badge.
