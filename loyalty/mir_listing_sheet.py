"""Build the supplementary Мир/СБП listing tab from two public UI captures."""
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
