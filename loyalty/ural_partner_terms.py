"""Read the airline's explicit coupon list and its locally published expiry."""
from datetime import date
import re

from html_text import html_text


def only_dated_offer(section, title):
    """Do not expire a whole partner if a second concrete offer is present."""
    owner = title.parent
    if owner.name != 'section' or [t.name for t in owner.find_all(recursive=False)] != ['h2', 'ul', 'p']:
        return False
    for item in section.find_all(['p', 'li', 'td', 'th', 'h2', 'h3', 'h4']):
        if owner in item.parents:
            continue
        text = html_text(item)
        if re.fullmatch(r'предоплата только \d+\s*%;?', text, re.I):
            continue
        if (item.find('a') and text == 'Горящие туры всегда со скидками, лучшие предложения'
                and item.find_parent('section') and html_text(item.find_parent('section').find('h2')) == 'Подборки туров:'):
            continue
        if re.search(r'%|скидк|бонус|мил[ьи]|промокод|бесплат|подар|к[еэ]шб[еэ]к|комплимент', text, re.I):
            return False
    return True


def coupon_list_terms(section, native_id):
    steps = []
    end = None
    for title in section.find_all(['p', 'h2', 'h3', 'h4']):
        heading = html_text(title).strip()
        if not re.search(r'(?:\bс промокодом|^Промокоды:)\s*$', heading, re.I):
            continue
        items = title.find_next_sibling()
        if items is None or items.name not in ('ul', 'ol'):
            continue
        entries = []
        for item in items.find_all('li', recursive=False):
            token = item.find(['b', 'strong'], recursive=False)
            line = html_text(item)
            if token is None or not line.startswith(html_text(token)):
                break
            code = html_text(token)
            if not re.fullmatch(r'[A-Za-zА-Яа-яЁё0-9_-]{2,60}', code) or not (
                re.match(r'\s+для (?:синей|серебряной|золотой) карты\b', line[len(code):], re.I)
                or re.match(r'\s+[-–—]\s+(?:до\s+)?\d+(?:[.,]\d+)?\s*%', line[len(code):])
            ):
                break
            entries.append(heading + ' ' + line)
        else:
            if not entries:
                continue
            steps.extend(entries)
            # This partner's two concrete discounts are the coupon list.
            # An expiry belonging to a subset must not close unrelated offers.
            tail = items.find_next_sibling()
            if (native_id == 'partner_616166' and tail is not None and tail.name == 'p'
                    and heading.casefold() == 'промокоды:'):
                match = re.fullmatch(r'Промокоды действуют до\s+(\d\d)\.(\d\d)\.(\d{4})\s*г\.?', html_text(tail), re.I)
                if match and only_dated_offer(section, title):
                    day, month, year = map(int, match.groups())
                    end = date(year, month, day).isoformat()
    return steps, end
