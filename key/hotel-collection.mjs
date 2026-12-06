import { createHash } from 'node:crypto';
import { setTimeout as wait } from 'node:timers/promises';
import { isDeepStrictEqual } from 'node:util';

export const APP_BASE = 'https://traveltg-bot.netlify.app';
export const HOTEL_CATALOG_URL = `${APP_BASE}/assets/collection/catalog.json`;
export const PUBLIC_OFFERS_URL = `${APP_BASE}/.netlify/functions/hotel-collection-offers`;
export const HOTEL_DETAILS_URL = `${APP_BASE}/partners?hotel=`;
export const OFFER_DETAILS_URL = `${APP_BASE}/partners?offer=`;

const OFFER_SCOPE = 'public-property';
const MAX_CATALOG_BYTES = 15_000_000;
const MAX_RECEIPT_BYTES = 1_000_000;
const MAX_TOTAL_RECEIPT_BYTES = 20_000_000;
const OFFER_DEADLINE_MS = 800_000;
const REQUEST_TIMEOUT_MS = 10_000;
const CONCURRENCY = 8;
const REQUEST_START_INTERVAL_MS = 250;
const ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/u;
const BENEFIT_ID = /^(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\/)?[0-9a-f]{16}$/u;
const PLACE_KEY = /^[a-z0-9][a-z0-9-]*$/u;
const EDITION = /^[0-9a-f]{24}$/u;
const OFFER_FIELDS = ['id', 'hotel', 'title', 'terms', 'book', 'stay', 'bookBlackouts', 'stayBlackouts'];
const HOTEL_FIELDS = ['id', 'city', 'name', 'brand', 'group', 'programs', 'foraRank', 'michelinKeys',
  'coordinates', 'website', 'photo', 'descriptionRu', 'mark', 'networkOnly', 'offerOnly'];

const object = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const literal = value => typeof value === 'string' && value.trim().length > 0;
const clauses = value => Array.isArray(value) && value.every(literal);
const matches = (value, pattern) => typeof value === 'string' && pattern.test(value);
const sha256 = value => createHash('sha256').update(value).digest('hex');

function check(condition, message, cause = 'invalid_shape') {
  if (!condition) throw new CollectionError(cause, message);
}

class CollectionError extends Error {
  constructor(cause, message = cause, retryable = false) {
    super(message);
    this.cause = cause;
    this.retryable = retryable;
  }
}

function day(value) {
  if (!matches(value, /^(?!0000)\d{4}-\d{2}-\d{2}$/u)) return false;
  const parsed = new Date(`${value}T00:00:00.000Z`);
  return Number.isFinite(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value;
}

function dateRange(value, label, { openStart = false, openEnd = false } = {}) {
  const open = date => date === '' || date === null;
  check(Array.isArray(value) && value.length === 2, `Invalid ${label} range`);
  const [start, end] = value;
  check((day(start) || (openStart && open(start))) && (day(end) || (openEnd && open(end))) &&
    (open(start) || open(end) || start <= end), `Invalid ${label} range`);
}

function onlyFields(value, fields, label) {
  check(Object.keys(value).every(key => fields.includes(key)), `Unexpected ${label} field`);
}

function coordinate(value, limit) {
  return Number.isFinite(value) && Math.abs(value) <= limit;
}

function validatePlaces(records, keys, curated) {
  check(Array.isArray(records), 'Invalid catalogue locations');
  for (const place of records) {
    check(object(place) && matches(place.key, PLACE_KEY) && literal(place.name) && literal(place.en), 'Invalid destination');
    check(!keys.has(place.key), `Duplicate destination key ${place.key}`);
    if (curated) {
      onlyFields(place, ['key', 'name', 'en', 'latitude', 'longitude'], 'city');
      check(coordinate(place.latitude, 90) && coordinate(place.longitude, 180), `Invalid city coordinates ${place.key}`);
    } else {
      onlyFields(place, ['key', 'name', 'en', 'country', 'cover'], 'destination');
      check(literal(place.country) && (!Object.hasOwn(place, 'cover') || literal(place.cover)), `Invalid destination labels ${place.key}`);
    }
    keys.add(place.key);
  }
}

function validateHotel(hotel, placeKeys, hotelIds) {
  check(object(hotel) && matches(hotel.id, ID), 'Invalid hotel ID');
  check(!hotelIds.has(hotel.id), `Duplicate hotel ID ${hotel.id}`);
  check(placeKeys.has(hotel.city), `Invalid hotel city for ${hotel.id}`);
  onlyFields(hotel, HOTEL_FIELDS, 'hotel');
  check(literal(hotel.name) && typeof hotel.brand === 'string' && typeof hotel.group === 'string', `Invalid hotel labels ${hotel.id}`);
  check(Array.isArray(hotel.programs), `Invalid hotel programmes ${hotel.id}`);
  for (const field of ['foraRank', 'michelinKeys']) {
    check(!Object.hasOwn(hotel, field) || (Number.isSafeInteger(hotel[field]) && hotel[field] >= 0), `Invalid hotel ${field} ${hotel.id}`);
  }
  for (const field of ['website', 'photo', 'mark']) {
    check(!Object.hasOwn(hotel, field) || literal(hotel[field]), `Invalid hotel ${field} ${hotel.id}`);
  }
  for (const field of ['networkOnly', 'offerOnly']) {
    check(!Object.hasOwn(hotel, field) || typeof hotel[field] === 'boolean', `Invalid hotel ${field} ${hotel.id}`);
  }
  check(!Object.hasOwn(hotel, 'descriptionRu') || clauses(hotel.descriptionRu), `Invalid hotel description ${hotel.id}`);
  if (Object.hasOwn(hotel, 'coordinates')) {
    const coords = hotel.coordinates;
    check(Array.isArray(coords) && coords.length === 2 && coordinate(coords[0], 180) && coordinate(coords[1], 90), `Invalid hotel coordinates ${hotel.id}`);
  }
  hotelIds.add(hotel.id);
}

export function validateHotelCatalog(input) {
  check(object(input) && input.version === 2 && matches(input.edition, EDITION), 'Invalid catalogue version or edition');
  const { version, asOf, edition, cities, destinations, hotels, benefits, offerWindows } = input;
  check(day(asOf), 'Invalid catalogue asOf date');
  check(Array.isArray(cities) && cities.length > 0 && Array.isArray(hotels) && hotels.length > 0, 'Empty or invalid hotel catalogue');
  check(object(benefits) && object(offerWindows), 'Invalid catalogue benefit or offer window index');

  const placeKeys = new Set();
  validatePlaces(cities, placeKeys, true);
  validatePlaces(destinations, placeKeys, false);
  for (const [id, lines] of Object.entries(benefits)) {
    check(matches(id, BENEFIT_ID) && clauses(lines), 'Invalid benefit index entry');
  }

  const hotelIds = new Set();
  const indexCoverage = {
    complete: true, cities: cities.length, destinations: destinations.length, hotels: hotels.length,
    hotels_without_programmes: 0, programme_links: 0, programme_links_with_terms: 0,
    programme_links_without_terms: 0, unique_hotel_programmes: 0, duplicate_programme_links: 0,
  };
  for (const hotel of hotels) {
    validateHotel(hotel, placeKeys, hotelIds);
    const programmeNames = new Map();
    if (hotel.programs.length === 0) indexCoverage.hotels_without_programmes += 1;
    for (const programme of hotel.programs) {
      check(object(programme) && literal(programme.name), `Invalid programme ${hotel.id}`);
      onlyFields(programme, ['name', 'benefits'], 'programme');
      const ref = programme.benefits;
      if (Object.hasOwn(programme, 'benefits')) {
        check(matches(ref, BENEFIT_ID) && Object.hasOwn(benefits, ref), `Invalid benefit reference ${hotel.id}`);
        check(!ref.includes('/') || ref.startsWith(`${hotel.id}/`), `Wrong hotel in benefit reference ${hotel.id}`);
      }
      if (programmeNames.has(programme.name)) {
        check(programmeNames.get(programme.name) === ref, `Conflicting programme ${hotel.id}`);
        indexCoverage.duplicate_programme_links += 1;
      } else {
        programmeNames.set(programme.name, ref);
        indexCoverage.unique_hotel_programmes += 1;
      }
      indexCoverage.programme_links += 1;
      if (ref && benefits[ref].length > 0) indexCoverage.programme_links_with_terms += 1;
      else indexCoverage.programme_links_without_terms += 1;
    }
  }

  for (const [id, ranges] of Object.entries(offerWindows)) {
    check(hotelIds.has(id), 'Unknown offer window hotel');
    check(Array.isArray(ranges) && ranges.length > 0, `Invalid offer windows ${id}`);
    for (const range of ranges) dateRange(range, 'offer window');
  }

  return { catalog: { version, asOf, edition, cities, destinations, hotels, benefits, offerWindows }, indexCoverage };
}

export function activePropertyIds(catalog, date) {
  return Object.keys(catalog.offerWindows).filter(id =>
    catalog.offerWindows[id].some(([start, end]) => start <= date && date <= end)).sort();
}

export function activePublicOffer(offer, date) {
  // Match the source's UTC-day predicate. Stay start and stay blackouts apply to travel, not booking activity.
  return offer.book[1] >= date &&
    (!offer.book[0] || date >= offer.book[0]) &&
    (!offer.stay[1] || offer.stay[1] >= date) &&
    !offer.bookBlackouts.some(([start, end]) => start <= date && date <= end);
}

export function validatePublicReceipt(receipt, edition, hotelId) {
  check(object(receipt) && Array.isArray(receipt.offers), 'Invalid public receipt');
  check(receipt.edition === edition, 'Public offer edition mismatch', 'edition_mismatch');
  const offers = new Map();
  for (const offer of receipt.offers) {
    check(object(offer), 'Invalid public offer');
    onlyFields(offer, [...OFFER_FIELDS, 'campaign', 'photo'], 'offer');
    check(OFFER_FIELDS.every(field => Object.hasOwn(offer, field)), 'Missing offer field');
    check(matches(offer.id, ID) && literal(offer.title), 'Invalid offer ID or title');
    check(offer.hotel === hotelId, 'Public offer hotel mismatch', 'hotel_mismatch');
    check(clauses(offer.terms), 'Invalid offer terms');
    check(!Object.hasOwn(offer, 'campaign') || literal(offer.campaign), 'Invalid offer campaign');
    check(!Object.hasOwn(offer, 'photo') || literal(offer.photo), 'Invalid offer photo');
    dateRange(offer.book, 'offer book', { openStart: true });
    dateRange(offer.stay, 'offer stay', { openStart: true, openEnd: true });
    for (const field of ['bookBlackouts', 'stayBlackouts']) {
      check(Array.isArray(offer[field]), `Invalid offer ${field}`);
      for (const range of offer[field]) dateRange(range, `offer ${field}`);
    }
    if (offers.has(offer.id)) {
      check(isDeepStrictEqual(offers.get(offer.id), offer), 'Conflicting offer ID', 'conflicting_offer_id');
    } else offers.set(offer.id, offer);
  }
  return [...offers.values()];
}

async function readJson(fetchImpl, url, options, maxBytes, deadlineSignal) {
  const requestSignal = AbortSignal.timeout(REQUEST_TIMEOUT_MS);
  const signal = deadlineSignal ? AbortSignal.any([requestSignal, deadlineSignal]) : requestSignal;
  let body;
  try {
    const response = await fetchImpl(url, {
      ...options, signal, cache: 'no-store', credentials: 'omit', redirect: 'manual',
    });
    if (!response.ok || Number(response.headers.get('content-length')) > maxBytes) {
      void response.body?.cancel().catch(() => {});
      if (!response.ok) {
        const cause = `http_${response.status}`;
        const transient = [408, 425, 429, 500, 502, 503, 504].includes(response.status);
        throw new CollectionError(cause, cause, transient);
      }
      throw new CollectionError('response_too_large');
    }
    const reader = response.body?.getReader();
    const chunks = [];
    let size = 0;
    if (reader) {
      try {
        for (let chunk = await reader.read(); !chunk.done; chunk = await reader.read()) {
          size += chunk.value.byteLength;
          check(size <= maxBytes, 'response_too_large', 'response_too_large');
          chunks.push(chunk.value);
        }
      } catch (error) {
        void reader.cancel().catch(() => {});
        throw error;
      } finally {
        reader.releaseLock();
      }
    }
    body = Buffer.concat(chunks, size);
  } catch (error) {
    if (error instanceof CollectionError) throw error;
    if (deadlineSignal?.aborted) throw new CollectionError('deadline');
    if (requestSignal.aborted) throw new CollectionError('timeout', 'timeout', true);
    throw new CollectionError('network_error', 'network_error', true);
  }
  try {
    return {
      data: JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body)),
      hash: sha256(body),
      byteLength: body.byteLength,
    };
  } catch {
    throw new CollectionError('invalid_json');
  }
}

async function collectProperty(fetchImpl, { id, edition, date, signal, scheduleStart, admitReceipt }) {
  const options = {
    method: 'POST', headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: JSON.stringify({ scope: OFFER_SCOPE, id }),
  };
  let firstFailure;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    const stop = await scheduleStart();
    if (stop) return firstFailure ?? { cause: stop, notAttempted: true };
    try {
      const { data, hash, byteLength } = await readJson(fetchImpl, PUBLIC_OFFERS_URL, options, MAX_RECEIPT_BYTES, signal);
      const offers = validatePublicReceipt(data, edition, id);
      if (!admitReceipt(id, offers, byteLength)) return { cause: 'receipt_budget_exhausted' };
      return { offers: offers.filter(offer => activePublicOffer(offer, date)), hash };
    } catch (error) {
      if (!(error instanceof CollectionError)) throw error;
      if (attempt === 1 || !error.retryable) return { cause: error.cause };
      firstFailure = { cause: error.cause };
    }
  }
}

async function collectPublicOffers(catalog, date, fetchImpl, { deadlineMs, receiptBudgetBytes }) {
  const planned = activePropertyIds(catalog, date);
  const results = new Map();
  const owners = new Map();
  const conflicts = new Set();
  let chargedBytes = 0;
  let budgetExhausted = receiptBudgetBytes === 0;
  function admitReceipt(id, offers, byteLength) {
    const admitted = !budgetExhausted && chargedBytes + byteLength <= receiptBudgetBytes;
    if (admitted) chargedBytes += byteLength;
    budgetExhausted ||= !admitted || chargedBytes === receiptBudgetBytes;
    // Check inactive offers and already downloaded over-budget receipts for conflicting IDs.
    for (const offer of offers) {
      const owner = owners.get(offer.id);
      if (owner) {
        conflicts.add(owner);
        if (admitted) conflicts.add(id);
      } else if (admitted) owners.set(offer.id, id);
    }
    return admitted;
  }

  const signal = AbortSignal.timeout(deadlineMs);
  const deadline = performance.now() + deadlineMs;
  function stopCause() {
    if (budgetExhausted) return 'receipt_budget_exhausted';
    if (signal.aborted || performance.now() >= deadline) return 'deadline';
    return null;
  }

  let nextStartAt = 0;
  let queuedStart = Promise.resolve();
  function scheduleStart() {
    queuedStart = queuedStart.then(async () => {
      const stopBeforeWait = stopCause();
      if (stopBeforeWait) return stopBeforeWait;
      const delay = Math.ceil(nextStartAt - performance.now());
      if (delay > 0) {
        try {
          await wait(delay, undefined, { signal });
        } catch (error) {
          if (signal.aborted) return stopCause();
          throw error;
        }
      }
      const stopAfterWait = stopCause();
      if (stopAfterWait) return stopAfterWait;
      nextStartAt = performance.now() + REQUEST_START_INTERVAL_MS;
      return null;
    });
    return queuedStart;
  }
  let next = 0;
  async function runWorker() {
    while (next < planned.length && !stopCause()) {
      const id = planned[next++];
      results.set(id, await collectProperty(fetchImpl, {
        id, edition: catalog.edition, date, signal, scheduleStart, admitReceipt,
      }));
    }
  }
  await Promise.all(Array.from({ length: Math.min(CONCURRENCY, planned.length) }, runWorker));

  const succeeded = [];
  const failed = [];
  const notAttempted = [];
  const receipts = {};
  const offers = [];
  for (const id of planned) {
    const result = results.get(id);
    if (!result || result.notAttempted) notAttempted.push({ id, cause: result?.cause ?? stopCause() });
    else if (conflicts.has(id)) failed.push({ id, cause: 'conflicting_offer_id' });
    else if (result.cause) failed.push({ id, cause: result.cause });
    else {
      succeeded.push(id);
      receipts[id] = result.hash;
      offers.push(...result.offers);
    }
  }
  return {
    offers, receipts,
    coverage: {
      scope: OFFER_SCOPE, as_of_date: date, complete: succeeded.length === planned.length,
      planned: planned.length, succeeded: succeeded.length, failed: failed.length, not_attempted: notAttempted.length,
      succeeded_ids: succeeded, failed_properties: failed, not_attempted_properties: notAttempted,
      active_offer_count: offers.length, receipt_budget_bytes: receiptBudgetBytes, receipt_bytes_charged: chargedBytes,
    },
  };
}

export async function collectHotelCollection({ fetchedAt = new Date().toISOString(), fetchImpl = fetch,
  offerDeadlineMs = OFFER_DEADLINE_MS, receiptBudgetBytes = MAX_TOTAL_RECEIPT_BYTES } = {}) {
  const date = new Date(fetchedAt).toISOString().slice(0, 10);
  check(Number.isSafeInteger(offerDeadlineMs) && offerDeadlineMs >= 0 && offerDeadlineMs <= OFFER_DEADLINE_MS,
    'Invalid public offer deadline');
  check(Number.isSafeInteger(receiptBudgetBytes) && receiptBudgetBytes >= 0 && receiptBudgetBytes <= MAX_TOTAL_RECEIPT_BYTES,
    'Invalid public offer receipt budget');
  const { data, hash } = await readJson(fetchImpl, HOTEL_CATALOG_URL, {
    headers: { Accept: 'application/json' },
  }, MAX_CATALOG_BYTES);
  const { catalog, indexCoverage } = validateHotelCatalog(data);
  const publicOffers = await collectPublicOffers(catalog, date, fetchImpl, { deadlineMs: offerDeadlineMs, receiptBudgetBytes });
  return {
    ...catalog,
    public_offers: publicOffers.offers,
    coverage: { hotel_index: indexCoverage, public_offers: publicOffers.coverage, private_content_collected: false },
    provenance: { fetched_at: fetchedAt, catalog_sha256: hash, public_offer_receipt_sha256: publicOffers.receipts },
  };
}
