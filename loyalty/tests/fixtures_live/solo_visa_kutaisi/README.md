# Kutaisi: source-owned operational rules

Captured anonymously on 2026-12-11 23:34–23:35 UTC (12 December in Moscow).
`capture-metadata.json` records exact URLs, response times, byte sizes and SHA-256.
No account, card number, membership or personal eligibility data was used.

## Ownership and discovery

1. `bank-17817.json` is the complete response of
   `https://bankofgeorgia.ge/api/bog-b/offers-hub/get-offer-details?id=17817`.
   Its `data.offerDetails.longDesc` owns the link
   `https://www.visa.com.ge/en_ge/visa-offers-and-perks/kutaisi-business-lounge-powered-by-visa/177748?sortKey=isFeaturedOffer&&reverse=false`.
2. The public Visa page is a JavaScript shell. Its actual script
   `main.76f1485ff4a1d006.js` constructs the observed offer detail endpoint with
   the offer ID, locale and site ID. `visa-177748.json` is the complete fresh
   response from
   `https://www.visa.com.ge/offers/api/offer/177748?locale=en_ge&siteId=www.visa.com.ge`.
   The registered route is only this public offer, not an arbitrary API crawler.
   Replay verifies the offer ID, canonical page, merchant, Georgian issuing-bank
   scope, card-specific combined quotas and the owned terms link.
3. `merchantTerms.richText` owns the link labelled **Operational Information
   Checklist** to
   `https://www.visa.com.ge/content/dam/VCOM/regional/cemea/georgia/pay-with-visa/promotions/lunge-operational-checklist.pdf`.
   The CMS supplies escaped quotation marks inside this HTML string; only that
   quoting is decoded before validating the exact anchor.
4. `lounge-operational-checklist.pdf` is the unchanged five-page document.
   SHA-256: `95e349a31875ecfc979b2390bfdd7ec91cc2ba6ff1951c967f65c879912d9e61`.
   Native text and rendered pages 1–3 were reviewed together. Georgian answers
   establish entry three hours before departure, a three-hour stay, boarding
   pass plus card/wallet and the waiting list. English and Georgian numbers agree
   on children under six and the USD 35 retail entry price.

## Projection and replay

The adapter attaches one PDF to existing bank campaign 17817. It creates no new
campaign, annual entitlement or archive index. PDF bytes use `pdf_archive` and
the existing `document_details` projection. The bank's 6/10 annual uses are
shared between lounge and Fast Track; two uses per day and no spending
requirement remain bank-owned facts. This is separate from DragonPass.

The bank period (2026-06-03 through 2026-12-31) and Visa period (2026-05-29 through
2027-05-28) remain visible together, with `source_date_conflict`. The attachment
does not return a replacement `valid_until`.

Saved evidence binds the bank-owned fields, canonical Visa/API identity and
owned API body, the PDF URL, exact PDF SHA, and individually hashed native pages.
Replay re-derives conditions from those owned bodies. A missing, foreign,
unreadable or unrecognised mandatory PDF raises an error; it never becomes a
complete bank-only attachment. Valid PDF originals survive parsing failure.

The regression was first observed against the bank-only conditions: the first
test failed because the operating schedule and operational limits were absent.
Additional red/green checks caught an error handler masking the original HTTP
failure and a quota parser accepting lounge-only scope as shared with Fast Track.
