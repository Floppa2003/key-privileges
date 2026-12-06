import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  APP_BASE, DATA_URL, CONTRACT_URL, SUPABASE_CONFIG_URL, MINIAPP_CONTENT_URL,
  extractBalancedLiteral,
  extractPartnerContentIds,
  extractRemoteSnapshot,
  extractSupabaseAnonKey,
  normalizePartners,
  parseAppData,
  refresh,
} from './refresh.mjs';
import {
  activePropertyIds, activePublicOffer, collectHotelCollection, HOTEL_CATALOG_URL, PUBLIC_OFFERS_URL,
  validateHotelCatalog, validatePublicReceipt,
} from './hotel-collection.mjs';

test('extractBalancedLiteral handles nested brackets inside strings and comments', () => {
  const src = `const partners = [{name: "x ] }", perks: ["a"]}, /* ] */ {name: 'y'}]; const z = 1;`;
  const literal = extractBalancedLiteral(src, 'partners');
  assert.equal(literal, `[{name: "x ] }", perks: ["a"]}, /* ] */ {name: 'y'}]`);
});

test('parseAppData parses literal catalog and special offers', () => {
  const src = `const partners = [{name: "A", perksRu: ["P"]}];\nconst specialOffers = {ru:["R"], en:["E"]};`;
  const parsed = parseAppData(src);
  assert.equal(parsed.partners[0].name, 'A');
  assert.deepEqual(parsed.specialOffers.ru, ['R']);
});

test('parseAppData rejects executable constructs in extracted data', () => {
  const src = `const partners = [(() => ({name:"A"}))()]; const specialOffers = {ru:[],en:[]};`;
  assert.throws(() => parseAppData(src), /Executable construct rejected/u);
});

test('extractPartnerContentIds reads string array near contract marker', () => {
  const src = `const PARTNER_CONTENT_IDS = Object.freeze(["four-seasons", "marriott"]);`;
  assert.deepEqual(extractPartnerContentIds(src), ['four-seasons', 'marriott']);
});

test('extractSupabaseAnonKey supports named config and publishable key', () => {
  assert.equal(extractSupabaseAnonKey(`const SUPABASE_ANON_KEY = "abc.def.ghi";`), 'abc.def.ghi');
  assert.equal(extractSupabaseAnonKey(`const x = "sb_publishable_123-abc";`), 'sb_publishable_123-abc');
});

test('extractRemoteSnapshot supports known envelope shapes', () => {
  const snapshot = {version: 3, values: {}};
  assert.equal(extractRemoteSnapshot({data: {snapshot}}), snapshot);
  assert.equal(extractRemoteSnapshot({snapshot}), snapshot);
  assert.equal(extractRemoteSnapshot(snapshot), snapshot);
  assert.equal(extractRemoteSnapshot({ok:false, snapshot}), null);
});

test('normalizePartners applies Russian remote overrides and keeps provenance', () => {
  const base = [{
    name: 'Four Seasons Preferred Partner',
    logo: 'assets/x.webp',
    keyBrands: ['Four Seasons'],
    perksRu: ['Base perk 1', 'Base perk 2'],
    sourceLabel: 'Programme',
    sourceUrl: 'https://example.com/source',
    sourceAsOf: '2026-09-01',
    sourceConditions: 'Conditions',
  }];
  const snapshot = {values: {
    'partners.cards.fs.name': {ru: 'Four Seasons PP'},
    'partners.cards.fs.perk.1': {ru: 'Remote perk'},
    'partners.cards.fs.summary': {ru: 'Remote summary'},
  }};
  const [card] = normalizePartners(base, ['fs'], snapshot);
  assert.equal(card.id, 'fs');
  assert.equal(card.name, 'Four Seasons PP');
  assert.deepEqual(card.perks, ['Remote perk', 'Base perk 2']);
  assert.equal(card.summary, 'Remote summary');
  assert.equal(card.source.url, 'https://example.com/source');
  assert.equal(card.remote_overrides_applied, true);
});

const hotelFixtureText = await fs.readFile(new URL('./fixtures/hotel-collection-trimmed.json', import.meta.url), 'utf8');
const rosewoodReceiptText = await fs.readFile(new URL('./fixtures/rosewood-bangkok-public-offers.json', import.meta.url), 'utf8');
const hotelFixture = () => JSON.parse(hotelFixtureText);
const rosewoodReceipt = () => JSON.parse(rosewoodReceiptText);
const ROSEWOOD = '66e274b9-5d6c-4f48-8966-5401c19b9d33';
const FOUR_SEASONS = '58856bb8-ee34-4005-a6d1-b05f64fda45e';
const DAY = '2026-11-30';
const OBSERVED_AT = `${DAY}T11:00:00.000Z`;
const digest = value => createHash('sha256').update(value).digest('hex');

test('indexes exact hotel programme scopes and distinguishes absent terms', () => {
  const input = hotelFixture();
  const { catalog, indexCoverage } = validateHotelCatalog(input);
  assert.deepEqual(catalog.hotels, input.hotels);
  assert.deepEqual(catalog.benefits, input.benefits);
  assert.deepEqual(catalog.cities, input.cities);
  assert.deepEqual(catalog.destinations, input.destinations);
  const rosewood = catalog.hotels.find(h => h.id === ROSEWOOD);
  assert.deepEqual(rosewood.programs.map(p => p.name), ['Rosewood Elite', 'Virtuoso', 'Tablet Plus']);
  assert.equal(rosewood.programs[2].benefits, undefined);
  assert.notDeepEqual(catalog.benefits[rosewood.programs[0].benefits], catalog.benefits[rosewood.programs[1].benefits]);
  assert.notEqual(catalog.hotels.find(h => h.id === FOUR_SEASONS).programs[1].benefits, rosewood.programs[1].benefits);
  assert.deepEqual(indexCoverage, {
    complete: true, cities: 1, destinations: 2, hotels: 4, hotels_without_programmes: 1,
    programme_links: 8, programme_links_with_terms: 7, programme_links_without_terms: 1,
    unique_hotel_programmes: 6, duplicate_programme_links: 2,
  });
  assert.deepEqual(activePropertyIds(catalog, DAY), [FOUR_SEASONS, ROSEWOOD].sort());
  assert.deepEqual(activePropertyIds(catalog, '2026-11-24'), [FOUR_SEASONS]);
  assert.deepEqual(activePropertyIds(catalog, '2026-12-31'), [FOUR_SEASONS, ROSEWOOD].sort());
  assert.deepEqual(activePropertyIds(catalog, '2027-01-01'), [FOUR_SEASONS]);
});

test('preserves the boolean offerOnly flag on public hotel records', () => {
  const input = hotelFixture();
  const city = 'fora-3cc2d759bae0f510';
  input.destinations.push({ key: city, en: 'Rutherford', name: 'Rutherford, California, United States', country: 'United States' });
  const hotel = {
    id: '14786ddf-5123-43c8-ae27-9b5357a648ba', city, name: 'Auberge Du Soleil',
    brand: '', group: '', programs: [], networkOnly: true, offerOnly: true,
  };
  input.hotels.push(hotel);
  for (const flag of [true, false]) {
    hotel.offerOnly = flag;
    assert.equal(validateHotelCatalog(input).catalog.hotels.at(-1).offerOnly, flag);
  }
});

test('rejects broken catalogue cross-references, invalid dates and divergent programme duplicates', () => {
  const invalidCases = [
    [/Invalid hotel offerOnly/u, p => { p.hotels[0].offerOnly = 'true'; }],
    [/Unexpected hotel field/u, p => { p.hotels[0].unrecognized = true; }],
    [/hotel city/u, p => { p.hotels[0].city = 'missing'; }],
    [/duplicate destination key/iu, p => p.destinations.push(p.cities[0])],
    [/duplicate hotel ID/iu, p => p.hotels.push(p.hotels[0])],
    [/benefit reference/u, p => { p.hotels[0].programs[0].benefits = '0000000000000000'; }],
    [/conflicting programme/iu, p => { p.hotels[0].programs[1].benefits = Object.keys(p.benefits)[0] === p.hotels[0].programs[0].benefits ? Object.keys(p.benefits)[1] : Object.keys(p.benefits)[0]; }],
    [/offer window hotel/u, p => { p.offerWindows['00000000-0000-0000-0000-000000000001'] = p.offerWindows[ROSEWOOD]; }],
    [/offer window range/u, p => { p.offerWindows[ROSEWOOD][0][0] = '2026-11-31'; }],
    [/asOf/u, p => { p.asOf = '2026-02-29'; }],
  ];
  for (const [pattern, mutate] of invalidCases) {
    const input = hotelFixture();
    mutate(input);
    assert.throws(() => validateHotelCatalog(input), pattern);
  }
});

test('validates entire Rosewood receipt, keeps dates and literal terms, and applies source activity', () => {
  const input = rosewoodReceipt();
  const validate = receipt => validatePublicReceipt(receipt, input.edition, ROSEWOOD);
  assert.deepEqual(validate(input), input.offers);
  const offer = input.offers[0];
  assert.equal(activePublicOffer(offer, '2026-11-24'), false);
  assert.equal(activePublicOffer(offer, '2026-12-31'), true);
  assert.equal(activePublicOffer(offer, '2027-01-01'), false);
  assert.equal(activePublicOffer({ ...offer, bookBlackouts: [[DAY, DAY]] }, DAY), false);
  assert.equal(activePublicOffer({ ...offer, stay: ['2026-12-15', '2026-12-31'], stayBlackouts: [[DAY, DAY]] }, DAY), true);
  assert.equal(activePublicOffer({ ...offer, stay: ['2026-11-25', '2026-11-29'] }, DAY), false);
  assert.deepEqual(validate({ ...input, offers: [offer, structuredClone(offer)] }), [offer]);
  assert.throws(() => validate({ ...input, edition: '000000000000000000000000' }), /edition mismatch/u);
  assert.throws(() => validate({ ...input, offers: [offer, { ...offer, hotel: FOUR_SEASONS }] }), /offer hotel/u);
  assert.throws(() => validate({ ...input, offers: [offer, { ...offer, terms: [] }] }), /conflicting offer/iu);
  for (const field of ['book', 'stay', 'bookBlackouts', 'stayBlackouts', 'terms']) {
    const incomplete = { ...offer };
    delete incomplete[field];
    assert.throws(() => validate({ ...input, offers: [incomplete] }), /missing offer field/iu);
  }
  assert.throws(() => validate({ ...input, offers: [{ ...offer, bookBlackouts: [['2026-12-18', '2026-12-11']] }] }), /bookBlackouts range/u);
  assert.throws(() => validate({ ...input, offers: [{ ...offer, terms: [null] }] }), /offer terms/u);
  assert.throws(() => validate({ ...input, offers: [{ ...offer, initData: 'injected' }] }), /unexpected offer field/iu);
});

test('reads only anonymous current public-property slices and reports access failure without retrying', async () => {
  const seen = [];
  const result = await collectHotelCollection({ fetchedAt: OBSERVED_AT, fetchImpl: async (url, options) => {
    const headers = new Headers(options.headers);
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'manual');
    assert.equal(headers.has('authorization'), false);
    assert.equal(headers.has('cookie'), false);
    if (url === HOTEL_CATALOG_URL) return new Response(hotelFixtureText);
    assert.equal(url, PUBLIC_OFFERS_URL);
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    assert.deepEqual(body, { scope: 'public-property', id: body.id });
    seen.push(body.id);
    return body.id === ROSEWOOD ? new Response(rosewoodReceiptText) : new Response('private failure details', { status: 403 });
  } });
  assert.deepEqual(seen.sort(), [ROSEWOOD, FOUR_SEASONS].sort());
  assert.deepEqual(result.public_offers, rosewoodReceipt().offers);
  assert.equal(result.coverage.hotel_index.complete, true);
  const coverage = result.coverage.public_offers;
  assert.equal(coverage.complete, false);
  assert.equal(coverage.scope, 'public-property');
  assert.equal(coverage.as_of_date, DAY);
  assert.deepEqual([coverage.planned, coverage.succeeded, coverage.failed, coverage.not_attempted], [2, 1, 1, 0]);
  assert.deepEqual(coverage.succeeded_ids, [ROSEWOOD]);
  assert.deepEqual(coverage.failed_properties, [{ id: FOUR_SEASONS, cause: 'http_403' }]);
  assert.equal(result.coverage.private_content_collected, false);
  assert.equal(result.provenance.catalog_sha256, digest(hotelFixtureText));
  assert.equal(result.provenance.public_offer_receipt_sha256[ROSEWOOD], digest(rosewoodReceiptText));
  assert.equal('offers' in result, false);
});

test('retries transient public failures once and treats invalid receipts as final', async () => {
  const attempts = new Map();
  const result = await collectHotelCollection({ fetchedAt: OBSERVED_AT, fetchImpl: async (url, options) => {
    if (url === HOTEL_CATALOG_URL) return new Response(hotelFixtureText);
    const { id } = JSON.parse(options.body);
    attempts.set(id, (attempts.get(id) ?? 0) + 1);
    if (id === FOUR_SEASONS) return new Response(JSON.stringify({ ...rosewoodReceipt(), edition: 'wrong' }));
    return attempts.get(id) === 1 ? new Response('', { status: 503 }) : new Response(rosewoodReceiptText);
  } });
  assert.deepEqual(Object.fromEntries(attempts), { [FOUR_SEASONS]: 1, [ROSEWOOD]: 2 });
  assert.deepEqual(result.coverage.public_offers.failed_properties, [{ id: FOUR_SEASONS, cause: 'edition_mismatch' }]);
  assert.deepEqual(result.public_offers, rosewoodReceipt().offers);
});

test('bounds streamed offers, rejects an oversized catalogue before querying and separates deadline outcomes', async () => {
  const stream = new ReadableStream({ start(controller) { controller.enqueue(new Uint8Array(1_000_001)); controller.close(); } });
  const large = await collectHotelCollection({ fetchedAt: OBSERVED_AT, fetchImpl: async (url, options) => {
    if (url === HOTEL_CATALOG_URL) return new Response(hotelFixtureText);
    return JSON.parse(options.body).id === ROSEWOOD ? new Response(stream) : new Response(rosewoodReceiptText);
  } });
  assert.deepEqual(large.coverage.public_offers.failed_properties, [
    { id: FOUR_SEASONS, cause: 'hotel_mismatch' }, { id: ROSEWOOD, cause: 'response_too_large' },
  ]);
  await assert.rejects(collectHotelCollection({ fetchedAt: OBSERVED_AT, fetchImpl: async url => {
    assert.equal(url, HOTEL_CATALOG_URL);
    return new Response(hotelFixtureText, { headers: { 'content-length': '15000001' } });
  } }), /response_too_large/u);
  const expired = await collectHotelCollection({ fetchedAt: OBSERVED_AT, offerDeadlineMs: 0, fetchImpl: async url => {
    assert.equal(url, HOTEL_CATALOG_URL);
    return new Response(hotelFixtureText);
  } });
  assert.deepEqual(expired.coverage.public_offers.not_attempted_properties, [
    { id: FOUR_SEASONS, cause: 'deadline' }, { id: ROSEWOOD, cause: 'deadline' },
  ]);
});

test('paces public request starts and reports a deadline before the next request as not attempted', async () => {
  const seen = [];
  const result = await collectHotelCollection({ fetchedAt: OBSERVED_AT, offerDeadlineMs: 180, fetchImpl: async (url, options) => {
    if (url === HOTEL_CATALOG_URL) return new Response(hotelFixtureText);
    seen.push(JSON.parse(options.body).id);
    return new Response(JSON.stringify({ ...rosewoodReceipt(), offers: [] }));
  } });
  assert.deepEqual(seen, [FOUR_SEASONS]);
  assert.deepEqual(result.coverage.public_offers.succeeded_ids, [FOUR_SEASONS]);
  assert.deepEqual(result.coverage.public_offers.not_attempted_properties, [{ id: ROSEWOOD, cause: 'deadline' }]);
  assert.deepEqual(result.public_offers, []);
});

test('rejects a conflicting offer ID in separately valid receipts even when one offer is inactive', async () => {
  const result = await collectHotelCollection({ fetchedAt: OBSERVED_AT, fetchImpl: async (url, options) => {
    if (url === HOTEL_CATALOG_URL) return new Response(hotelFixtureText);
    const { id } = JSON.parse(options.body);
    const receipt = rosewoodReceipt();
    receipt.offers[0].hotel = id;
    if (id === FOUR_SEASONS) receipt.offers[0].book[1] = '2026-11-29';
    return new Response(JSON.stringify(receipt));
  } });
  assert.deepEqual(result.public_offers, []);
  assert.deepEqual(result.coverage.public_offers.failed_properties, [
    { id: FOUR_SEASONS, cause: 'conflicting_offer_id' }, { id: ROSEWOOD, cause: 'conflicting_offer_id' },
  ]);
  assert.deepEqual(result.provenance.public_offer_receipt_sha256, {});
});

test('writes a valid partial snapshot with preserved legacy IDs and leaves both files intact after fatal catalogue validation', async () => {
  const directory = await fs.mkdtemp(join(tmpdir(), 'key-refresh-test-'));
  try {
    const previous = JSON.parse(await fs.readFile(new URL('./catalog.json', import.meta.url), 'utf8'));
    const partners = previous.partners.map(p => ({ contentId: p.id, name: p.name }));
    const partnerIds = partners.map(p => p.contentId);
    const malformed = hotelFixture();
    malformed.hotels[0].city = 'missing';
    const mock = payload => async (url, options) => {
      switch (url) {
        case DATA_URL: return new Response(`const partners = ${JSON.stringify(partners)}; const specialOffers = ${JSON.stringify(previous.special_offers)};`);
        case CONTRACT_URL: return new Response(`const PARTNER_CONTENT_IDS = Object.freeze(${JSON.stringify(partnerIds)});`);
        case SUPABASE_CONFIG_URL: return new Response('const SUPABASE_ANON_KEY = "sb_publishable_public_test";');
        case MINIAPP_CONTENT_URL: return new Response(JSON.stringify({ snapshot: { version: 3, values: {} } }));
        case HOTEL_CATALOG_URL: return new Response(JSON.stringify(payload));
        case PUBLIC_OFFERS_URL: return JSON.parse(options.body).id === ROSEWOOD ? new Response(rosewoodReceiptText) : new Response('', { status: 403 });
        default: throw new Error(`Unexpected URL ${url}`);
      }
    };
    const began = Date.now();
    await refresh(directory, { fetchImpl: mock(hotelFixture()), fetchedAt: OBSERVED_AT });
    const readOutputs = () => Promise.all(['catalog.json', 'status.json'].map(name => fs.readFile(join(directory, name), 'utf8')));
    const outputs = await readOutputs();
    const [catalog, status] = outputs.map(raw => JSON.parse(raw));
    assert.equal(catalog.schema_version, 2);
    assert.equal(status.schema_version, 2);
    assert.equal(status.completed_at, catalog.completed_at);
    assert.equal(catalog.fetched_at, OBSERVED_AT);
    assert.ok(Date.parse(catalog.completed_at) >= began && Date.parse(catalog.completed_at) <= Date.now());
    assert.deepEqual(catalog.partners.map(p => p.id), partnerIds);
    assert.deepEqual(catalog.special_offers, previous.special_offers);
    assert.equal(catalog.source_urls.hotel_detail_prefix, `${APP_BASE}/partners?hotel=`);
    assert.equal(catalog.source_urls.hotel_offer_detail_prefix, `${APP_BASE}/partners?offer=`);
    assert.equal(catalog.hotel_collection.coverage.hotel_index.complete, true);
    assert.equal(status.ok, false);
    assert.equal(status.remote_ok, true);
    assert.equal(status.content_sha256, catalog.content_sha256);
    const { succeeded_ids: succeededIds, ...offerStatus } = catalog.hotel_collection.coverage.public_offers;
    assert.deepEqual(status.hotel_collection_coverage.public_offers, offerStatus);
    assert.equal(status.hotel_collection_provenance.verified_receipt_count, succeededIds.length);
    assert.equal(status.hotel_collection_provenance.catalog_sha256, catalog.hotel_collection.provenance.catalog_sha256);
    await assert.rejects(refresh(directory, { fetchImpl: mock(malformed), fetchedAt: OBSERVED_AT }), /hotel city/u);
    assert.deepEqual(await readOutputs(), outputs);
    assert.deepEqual((await fs.readdir(directory)).sort(), ['catalog.json', 'status.json']);
  } finally {
    await fs.rm(directory, { force: true, recursive: true });
  }
});

test('retains the literal public offer photo label from the Peninsula Paris receipt', async () => {
  const path = new URL('./fixtures/peninsula-paris-public-offers.json', import.meta.url);
  const receipt = JSON.parse(await fs.readFile(path, 'utf8'));
  const offers = validatePublicReceipt(receipt, receipt.edition, '63efafec-0502-4238-a465-92372661bb57');
  assert.deepEqual(offers, receipt.offers);
  assert.equal(offers[0].photo, 'pen-roof');
});

test('enforces the total receipt budget and keeps accepted literal offers and in-flight failure cause', async () => {
  const budgetFixture = await fs.readFile(new URL('./fixtures/hotel-collection-offer-budget-trimmed.json', import.meta.url), 'utf8');
  const peninsulaReceipt = await fs.readFile(new URL('./fixtures/peninsula-paris-public-offers.json', import.meta.url), 'utf8');
  const PENINSULA = '63efafec-0502-4238-a465-92372661bb57';
  const HYATT = 'd79f2eff-1324-4d22-8333-f80a665ea31a';
  const receiptBudgetBytes = Buffer.byteLength(peninsulaReceipt) + 1;
  const seen = [];
  const fourSeasons = Promise.withResolvers();
  const result = await collectHotelCollection({ fetchedAt: OBSERVED_AT, receiptBudgetBytes, fetchImpl: async (url, options) => {
    if (url === HOTEL_CATALOG_URL) return new Response(budgetFixture);
    const { id } = JSON.parse(options.body);
    seen.push(id);
    if (id === FOUR_SEASONS) return fourSeasons.promise;
    if (id === PENINSULA) return new Response(peninsulaReceipt);
    if (id === ROSEWOOD) {
      setTimeout(() => fourSeasons.resolve(new Response('', { status: 403 })), 20);
      return new Response(rosewoodReceiptText);
    }
    return new Response('', { status: 418 });
  } });
  assert.deepEqual(seen, [FOUR_SEASONS, PENINSULA, ROSEWOOD]);
  assert.equal(result.coverage.hotel_index.complete, true);
  assert.deepEqual(result.public_offers, JSON.parse(peninsulaReceipt).offers);
  const coverage = result.coverage.public_offers;
  assert.equal(coverage.complete, false);
  assert.deepEqual([coverage.planned, coverage.succeeded, coverage.failed, coverage.not_attempted], [4, 1, 2, 1]);
  assert.deepEqual(coverage.failed_properties, [{ id: FOUR_SEASONS, cause: 'http_403' }, { id: ROSEWOOD, cause: 'receipt_budget_exhausted' }]);
  assert.deepEqual(coverage.not_attempted_properties, [{ id: HYATT, cause: 'receipt_budget_exhausted' }]);
  assert.equal(coverage.receipt_budget_bytes, receiptBudgetBytes);
  assert.equal(coverage.receipt_bytes_charged, Buffer.byteLength(peninsulaReceipt));
  assert.deepEqual(result.provenance.public_offer_receipt_sha256, { [PENINSULA]: digest(peninsulaReceipt) });
});
