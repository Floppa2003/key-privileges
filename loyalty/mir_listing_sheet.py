"""Build and publish the supplementary Мир/СБП regional listing."""
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo
import argparse
import json
import re


ROOT = 'https://vamprivet.ru/promo/'
REGIONS = ('Москва и МО', 'Санкт-Петербург и ЛО')
METHODS = ('Мир', 'СБП')
SURFACES = tuple((method, region) for method in METHODS for region in REGIONS)
HEADERS = ['Партнёр', 'Предложение в каталоге', 'Описание и пометки',
           *(f'{method} · {region}' for method, region in SURFACES), 'Карточка акции']
CARD_PATH = re.compile(re.escape(ROOT) + r'[a-z0-9_-]+/[a-z0-9_-]+/')
MAX_REGION_COUNT = 10_000  # same public profile bound as mir_ui.catalog_snapshot
TAB = 'Акции Мир и СБП'
CHECKED_LABEL = 'Карточки проверены, UTC'


def listing_fields(body):
    if not isinstance(body, str) or not body.strip() or len(body) > 45_000:
        raise ValueError('empty or oversized listing text')
    chunks = re.split(r'\n[\t ]*\n', body.strip())
    lines = chunks[0].splitlines()
    if len(lines) not in (2, 3) or len(chunks) < 2 or not all(s.strip() for s in [*lines, chunks[1]]):
        raise ValueError('unrecognised public card layout')
    return lines[0], '\n'.join([lines[-1], chunks[1]]), '\n'.join(lines[1:-1] + chunks[2:])


def labelled_value(observations, field):
    grouped = defaultdict(list)
    for surface in SURFACES:
        if surface in observations:
            grouped[observations[surface][field]].append(' · '.join(surface))
    if len(grouped) == 1:
        return next(iter(grouped))
    return '\n\n'.join(', '.join(labels) + '\n' + (value or 'Без пометки')
                       for value, labels in grouped.items())


def build_sheet(mir, sbp, mir_totals, sbp_totals):
    cards = defaultdict(dict)
    times = {}
    for method, snapshot, totals in zip(METHODS, (mir, sbp), (mir_totals, sbp_totals)):
        if (snapshot['source_url'] != ROOT or snapshot['selected_payment'] != method
                or set(snapshot['regions']) != set(REGIONS)):
            raise ValueError('wrong catalogue, selected payment or regions')
        if len(totals) != 2 or any(type(n) is not int or not 0 <= n <= MAX_REGION_COUNT for n in totals):
            raise ValueError('expected two bounded regional UI totals per method')
        stamp = datetime.fromisoformat(snapshot['observed_at'].replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('capture must include a timezone')
        times[method] = stamp.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M:%S')
        for region, expected in zip(REGIONS, totals):
            rows = snapshot['regions'][region]
            if not isinstance(rows, list) or len(rows) != expected:
                raise ValueError(f'count mismatch for {method} / {region}, expected {expected}')
            surface = method, region
            for record in rows:
                url = record['url']
                if not isinstance(url, str) or not CARD_PATH.fullmatch(url):
                    raise ValueError('unexpected public card URL')
                if surface in cards[url]:
                    raise ValueError(f'duplicate card in {method} / {region}')
                cards[url][surface] = listing_fields(record['text'])

    entries = []
    for url, views in cards.items():
        fields = [labelled_value(views, field) for field in range(3)]
        if any(len(value) > 45_000 for value in fields):
            raise ValueError('listing variants exceed the sheet cell limit')
        entries.append(fields + ['✓' if surface in views else '' for surface in SURFACES] + [url])
    entries.sort(key=lambda r: (r[0].casefold(), r[1].casefold(), r[-1]))
    return [
        ['Акции «Мир» и СБП'],
        [f'{len(entries)} карточек программы «Привет!». Источник — {ROOT}'],
        ['Отметка показывает раздел, в котором была видна карточка. Подробные условия и право на участие отдельно не проверялись.'],
        [f'По Москве и МО / Санкт-Петербургу и ЛО. «Мир» — {mir_totals[0]} / {mir_totals[1]}, {times["Мир"]} МСК. '
         f'СБП — {sbp_totals[0]} / {sbp_totals[1]}, {times["СБП"]} МСК.'],
        [], HEADERS, *entries,
    ]


def snapshot_sheet(bundle):
    """Use only a complete, bound Mac capture; partial runs retain the last list."""
    from mac_mir_snapshot import validate_report, stamp, observed_time, MOSCOW, REGION_KEYS

    report = next((r for r in bundle['sources'] if r['source_id'] == 'mir'), None)
    if report is None or 'mac_mir_snapshot' not in report:
        return None
    records = [r for r in bundle['records'] if r['source_id'] == 'mir']
    inventory = validate_report(report, records)
    snapshot = report['mac_mir_snapshot']
    if not snapshot['complete']:
        return None
    coverage = json.loads(report['coverage'])
    profiles = {(p['payment_type'], p['region']): p for p in coverage['catalogs']}
    expected_profiles = {(payment, region) for payment in ('mir', 'sbp') for region in REGIONS}
    receipts = [receipt for binding in snapshot['records'].values() for receipt in binding['receipts']]
    if (report['status'] not in ('ok', 'no_normalized_records')
            or len(coverage['catalogs']) != 4 or set(profiles) != expected_profiles
            or coverage['blob'] != snapshot['blob']
            or coverage['started_at'] != snapshot['started_at']
            or coverage['completed_at'] != snapshot['completed_at']
            or coverage['record_count'] != len(records)
            or coverage['unique_discovered'] != len({r['source_url'] for r in receipts})
            or coverage['unique_discovered'] != report['discovered']
            or coverage['regional_details_expected'] != coverage['regional_details_validated']
            or coverage['regional_details_validated'] != len(receipts)):
        raise ValueError('Incomplete Mir listing snapshot')
    summaries = []
    for label, region in SURFACES:
        payment = 'mir' if label == 'Мир' else 'sbp'
        profile = profiles[payment, region]
        if (profile['complete'] is not True or type(profile['expected']) is not int
                or not 0 <= profile['expected'] <= MAX_REGION_COUNT
                or profile['region_key'] != REGION_KEYS[region]
                or profile['observed'] != profile['expected']
                or len(inventory[REGION_KEYS[region], payment]) != profile['expected']):
            raise ValueError('Unreconciled Mir listing profile')
        timestamp = observed_time(profile['observed_at'], stamp(snapshot['started_at']),
                                  stamp(snapshot['completed_at']), stamp(report['observed_at']))
        display = '«Мир»' if payment == 'mir' else label
        summaries.append(f'{display} · {region} — {profile["expected"]}, '
                         f'{timestamp.astimezone(MOSCOW):%d.%m.%Y %H:%M:%S} МСК')
    entries = []
    for record in records:
        memberships = set()
        for member in record['details']['catalog_listings']:
            if (member['detail_checked'] is not True or member['region'] not in REGION_KEYS
                    or member['region_key'] != REGION_KEYS[member['region']]):
                raise ValueError('Unchecked Mir regional detail')
            memberships.update((payment, member['region']) for payment in member['payment_types'])
        if not memberships or not memberships <= expected_profiles:
            raise ValueError('Unexpected Mir regional membership')
        flags = ['✓' if (payment, region) in memberships else ''
                 for payment in ('mir', 'sbp') for region in REGIONS]
        notes = '\n'.join(dict.fromkeys(filter(None, [record['category'],
                         *record['details'].get('payment_badges', [])])))
        entries.append([record['partner_name'] or record['title'], record['benefit_text'],
                        notes, *flags, record['source_url']])
    entries.sort(key=lambda row: (row[0].casefold(), row[1].casefold(), row[-1]))
    return [
        ['Акции «Мир» и СБП'],
        [f'{len(entries)} карточек программы «Привет!». Источник — {ROOT}'],
        ['Отметки показывают разделы каталога. Условия карточек проверены; '
         'подробности предложений доступны на листе «Скидки» и по ссылкам.'],
        ['\n'.join(summaries)], [CHECKED_LABEL, snapshot['completed_at']], HEADERS, *entries,
    ]


def published_time(rows):
    from mac_mir_snapshot import stamp, MOSCOW

    if len(rows) > 4 and rows[4]:
        if rows[4][0] != CHECKED_LABEL or len(rows[4]) != 2:
            raise ValueError('Unexpected Mir listing timestamp row')
        return stamp(rows[4][1])
    # The original owner-created list stored its source times in the caption.
    times = re.findall(r'\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2} МСК', rows[3][0])
    if not times:
        raise ValueError('Missing Mir listing observation time')
    return max(datetime.strptime(value, '%d.%m.%Y %H:%M:%S МСК').replace(tzinfo=MOSCOW)
               for value in times)


def publish_snapshot_sheet(client, rows):
    """Replace this generated rectangle atomically, then verify every cell."""
    from model import cell
    from sheets_sync import MAX_BATCH_BYTES, verify_workbook_capacity

    if rows is None:
        return {'status': 'preserved_no_complete_snapshot'}
    metadata = client.metadata()
    props = metadata.get(TAB)
    before = []
    operations = []
    if props is None:
        used_ids = {p['sheetId'] for p in metadata.values()}
        sheet_id = next(i for i in range(len(used_ids) + 1) if i not in used_ids)
        props = {'title': TAB, 'sheetId': sheet_id, 'gridProperties': {
            'rowCount': len(rows), 'columnCount': len(HEADERS), 'frozenRowCount': 6}}
        operations.append({'addSheet': {'properties': props}})
        added_cells = len(rows) * len(HEADERS)
    else:
        grid = props['gridProperties']
        if grid['columnCount'] != len(HEADERS) or not 6 <= grid['rowCount'] <= 10006:
            raise ValueError('Unexpected Mir listing dimensions')
        before = client.read_columns(TAB, grid['rowCount'], len(HEADERS))
        if before and (len(before) < 6 or before[0] != rows[0] or before[5] != HEADERS):
            raise ValueError('Unexpected Mir listing header')
        if before and published_time(before) > published_time(rows):
            return {'status': 'preserved_newer_snapshot'}
        growth = max(0, len(rows) - grid['rowCount'])
        added_cells = growth * len(HEADERS)
        if growth:
            operations.append({'appendDimension': {'sheetId': props['sheetId'],
                               'dimension': 'ROWS', 'length': growth}})
    verify_workbook_capacity(metadata, added_cells)
    expected = [row + [''] * (len(HEADERS) - len(row)) for row in rows]
    padded_before = [row + [''] * (len(HEADERS) - len(row)) for row in before]
    if padded_before == expected:
        return {'status': 'verified_unchanged', 'cards': len(rows) - 6}
    end = max(props['gridProperties']['rowCount'], len(rows))
    operations.append({'updateCells': {'range': {'sheetId': props['sheetId'],
        'startRowIndex': 0, 'endRowIndex': end, 'startColumnIndex': 0,
        'endColumnIndex': len(HEADERS)},
        'rows': [{'values': [cell(value) for value in row]} for row in expected],
        'fields': 'userEnteredValue'}})
    payload = {'requests': operations}
    if len(json.dumps(payload)) > MAX_BATCH_BYTES:
        raise ValueError('Atomic Mir listing replacement exceeds the request byte bound')
    if client.metadata().get(TAB) != metadata.get(TAB) or (TAB in metadata and
            client.read_columns(TAB, props['gridProperties']['rowCount'], len(HEADERS)) != before):
        raise ValueError('Concurrent Mir listing edit')
    client.request('POST', ':batchUpdate', json=payload)
    actual_props = client.metadata().get(TAB)
    if (actual_props is None or actual_props['sheetId'] != props['sheetId']
            or actual_props['gridProperties']['columnCount'] != len(HEADERS)
            or actual_props['gridProperties']['rowCount'] != end):
        raise ValueError('Mir listing dimensions readback mismatch')
    actual = client.read_columns(TAB, end, len(HEADERS))
    if [row + [''] * (len(HEADERS) - len(row)) for row in actual] != expected:
        raise ValueError('Mir listing full readback mismatch')
    return {'status': 'verified', 'cards': len(rows) - 6}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mir', type=Path, required=True)
    parser.add_argument('--sbp', type=Path, required=True)
    for method in ('mir', 'sbp'):
        parser.add_argument(f'--{method}-totals', type=int, nargs=2, required=True, metavar=('MSK', 'SPB'),
                            help='counts shown by the regional UI before collecting the cards')
    parser.add_argument('--output', type=Path, required=True, help='output JSON array of literal cell values')
    args = parser.parse_args()
    if args.output.resolve() in (args.mir.resolve(), args.sbp.resolve()):
        parser.error('output must differ from either input')
    try:
        captures = [json.loads(path.read_text(encoding='utf-8')) for path in (args.mir, args.sbp)]
        rows = build_sheet(*captures, args.mir_totals, args.sbp_totals)
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        parser.error(str(exc))
    temp_path = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=args.output.parent, delete=False) as out:
            temp_path = Path(out.name)
            json.dump(rows, out, ensure_ascii=False)
        temp_path.replace(args.output)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
