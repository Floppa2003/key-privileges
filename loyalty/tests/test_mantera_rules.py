"""Portable synthetic rules clauses; no network or private/scratch PDF fixtures.

The PDF reader boundary is mocked for clause tests. Genuine saved nine-page
documents are replayed separately, preserving their actual hashes and dates.
"""
import copy
import hashlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter

sys.path.insert(0, str(Path(__file__).parents[1]))
import mantera_rules as rules
import mantera_source as mantera
from normalized import validate_offer
from public_reward_projection import validate_record
from sheets_normalized import SCHEMAS, prepare
from source_lifecycle import health_summary, validate_inventories
from unified_normalization import make_input, normalize_record
from catalogue_view import record_row
from test_mantera_lifecycle import OLD, apply, bundle, memory_and_client

NOW = '2026-12-14T20:30:00+00:00'
TIERS = ('Гость', 'Ценитель', 'Знаток', 'Эксперт', 'Легенда')
EARN = ('3', '5', '7', '10', '15')
SPEND = ('20', '20', '30', '40', '50')
RANGES = ('до 59 999,99', 'от 60 000 до 119 999,99', 'от 120 000 до 199 999,99',
          'от 200 000 до 699 999,99', 'от 700 000')
PARENT = 'https://krasnayapolyanaresort.ru/loyalty'
PDF = 'https://directus.krasnayapolyanaresort.ru/assets/d9c13b93-6c44-443e-8ae0-0f20f5511417'


def fixture():
    # Short synthetic restrictions, with the reviewed ownership and clause shape.
    clauses = {
        '1.5': 'Преимущества программы запрещено использовать в предпринимательской деятельности.',
        '2.1': 'Бонусная система. Бонусы не являются денежными средствами и не подлежат обмену на наличные деньги.',
        '2.5': 'Организатор – Общество с ограниченной ответственностью «Мантера Трэвел».',
        '3.2': 'Участники должны достигнуть возраста 18 лет.',
        '3.3': 'Только зарегистрированные и авторизованные Участники, принявшие оферту.',
    }
    for i, name in enumerate(TIERS):
        qualification = RANGES[i] + ' рублей за 365 дней (12 месяцев)'
        if i == 0:
            clause = (name + ' – стартовый Статус, присваиваемый Участнику Программы после регистрации и принятия оферты. '
                      'Размер бонусного вознаграждения — ' + EARN[i] + '%. '
                      'Максимальная доля оплаты Бонусами — ' + SPEND[i] + '%. '
                      'Порог для Статуса «' + name + '» — сумма покупок ' + qualification + '.')
        else:
            clause = (name + ' – Статус с размером бонусного вознаграждения ' + EARN[i]
                      + '%, автоматически присваиваемый при общей сумме покупок у Партнёров и Организатора Программы '
                      + qualification + '. Статус сохраняется на следующие 365 дней (12 месяцев). '
                      'Максимальная доля оплаты Бонусами — ' + SPEND[i] + '%.')
        clauses['4.' + str(i + 1)] = clause
    clauses.update({
        '4.6': 'Ограничение на оплату бонусами действует при каждой покупке. Но внутри транзакции могут быть товары и услуги, на которые расчеты бонусами не распространяются.',
        '4.7': 'Организатор может повысить уровень на период маркетингового мероприятия. Такое повышение является временным и действует только в течение этого мероприятия.',
        '5.4': 'Новый статус действует 365 дней с момента повышения.',
        '5.5': 'Уровень после периода зависит от оборота; Гость является базовым.',
        '6.1': 'Достигнутый Статус Участника действует в текущем периоде и сохраняется на следующие 365 дней (12 месяцев).',
        '6.2': 'Статус необходимо подтвердить покупками за следующий период.',
        '6.3': 'При отсутствии активности 24 месяца бонусы обнуляются.',
        '7.1': 'Предъявите Бонусную карту или QR-код; покупка должна соответствовать условиям Программы.',
        '7.2': 'Зачисление через 3 календарных дня; отменённые покупки не учитываются.',
        '7.3': 'Начисление после оказания услуги и фискального чека.',
        '7.4': 'На часть, оплаченную Бонусами, и акционные товары бонусы не начисляются.',
        '7.5': 'Бонусы нельзя получить наличными.',
        '7.6': 'Списание бонусами и скидки по акциям не суммируются.',
        '7.7': 'Каждый Партнёр может через Организатора устанавливать собственные правила начисления Бонусов. Правила начисления Бонусов у каждого Партнера могут отличаться и публикуются отдельно.',
        '7.8': '1 бонус = 1 рублю РФ.',
        '7.9': 'Перечень исключений публикуется отдельно.',
        '7.11': 'Начисление зависит от правил Партнёров и ограничений.',
        '8.2': 'Настоящая редакция Положения применяется с 1 декабря 2026 года.',
        '8.3': 'Изменение порогов не изменяет установленного срока действия ранее присвоенного Статуса. Подтверждение, повышение и понижение Статуса с 1 декабря 2026 года используют новые пороги и порядок разделов 5 и 6.',
    })
    return 'Положение о Единой программе лояльности «Мантера Моменты»\n' + '\n'.join(
        key + '. ' + value for key, value in clauses.items())


def page(text, number=1):
    return {'number': number, 'text': text, 'sha256': hashlib.sha256(text.encode()).hexdigest()}


def binary():
    target = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(target)
    return target.getvalue()


def payload(rows):
    report = dict(source_id=mantera.SOURCE, name=mantera.PROGRAM, root=mantera.URL,
                  status='partial', normalized=len(rows), discovered=len(rows) + 1,
                  failed=1, coverage='independent_rules_pdf;FAQ_unavailable', region=None,
                  errors=[{'phase': 'faq', 'reason': 'access_challenge'}], observed_at=NOW)
    return dict(schema_version=2, run_id='test-only:rules', observed_at=NOW,
                sources=[report], records=rows)


def common(row):
    values = prepare(payload([row]))['parser_offers'][0]
    raw = make_input(dict(id=row['id'], origin='parser_offers', row=2,
                         fields={h: {'value': v} for h, v in zip(SCHEMAS['parser_offers'], values)}))
    return normalize_record(raw, as_of=NOW[:10])


class ManteraRulesTests(unittest.TestCase):
    def rows(self, text=None, *, parent=PARENT, url=PDF, now=NOW, pages=None):
        with patch.object(rules, 'pdf_pages', return_value=pages or [page(text or fixture())]):
            return rules.parse(binary(), now, url=url, parent_url=parent, parent_sha256='a' * 64)

    def test_five_independent_tiers_preserve_rates_provenance_and_reader_scope(self):
        rows = self.rows()
        self.assertEqual([row['native_id'] for row in rows], ['rules-tier:' + tier for tier in TIERS])
        self.assertEqual(len({row['id'] for row in rows}), 5)
        for i, row in enumerate(rows):
            validate_offer(json.loads(json.dumps(row)))
            self.assertEqual(row['observed_at'], NOW)
            self.assertEqual(row['valid_from'], '2026-12-01')
            self.assertIsNone(row['valid_until'])
            evidence = row['details']['public_reward_evidence']
            self.assertEqual(evidence['parent_url'], PARENT)
            self.assertEqual(evidence['parent_sha256'], 'a' * 64)
            self.assertEqual(row['source_url'], PDF)
            self.assertEqual(row['details']['document_sha256'], hashlib.sha256(binary()).hexdigest())
            self.assertEqual(row['details']['public_aliases'], [PDF])
            self.assertIn('не подтверждаются', row['conditions_text'])
            self.assertIn('Пункт 4.6.', row['conditions_text'])
            self.assertIn('Каждый Партнёр может', row['conditions_text'])
            projected = common(row)
            self.assertEqual([(b['kind'], b.get('value'), b.get('qualifier')) for b in projected['benefits']],
                             [('earn_points', EARN[i], 'exact'), ('redeem_points', SPEND[i], 'up_to')])
            for term in projected['benefits']:
                self.assertEqual(term['reward_unit'], 'Mantera_bonus_not_cash')
                self.assertTrue(term['scope']['programme_default_rates'])
                self.assertFalse(term['scope']['partner_specific_terms_verified'])
                self.assertTrue(term['scope']['partner_membership_not_established'])
            reader, reason = record_row(projected, NOW[:10])
            self.assertIsNone(reason)
            self.assertIn('Каждый Партнёр может', reader[5])
            self.assertFalse(row['native_id'].startswith('tier:'))

    def test_transition_qualifiers_reach_reader_without_changing_tier_identity_rates_or_dates(self):
        rows = self.rows()
        qualifiers = ('предпринимательской деятельности',
                      'Такое повышение является временным',
                      'действует в текущем периоде',
                      'не изменяет установленного срока действия ранее присвоенного Статуса')
        for row in rows:
            conditions = row['conditions_text']
            self.assertEqual(conditions.count('Пункт 8.2.'), 1)
            self.assertIn('Пункт 8.3.', conditions)
            self.assertLess(conditions.index('Пункт 8.2.'), conditions.index('Пункт 8.3.'))
            view, reason = record_row(common(row), NOW[:10])
            self.assertIsNone(reason)
            for qualifier in qualifiers:
                self.assertIn(qualifier, conditions)
                self.assertIn(qualifier, view[5])
        changed = self.rows(fixture().replace(
            'в течение этого мероприятия', 'в течение отдельно указанного периода этого мероприятия'))
        stable = ('id', 'native_id', 'benefit_text', 'observed_at', 'valid_from', 'valid_until')
        for before, after in zip(rows, changed):
            self.assertEqual({key: before[key] for key in stable}, {key: after[key] for key in stable})
            self.assertNotEqual(before['conditions_text'], after['conditions_text'])
            self.assertIn('отдельно указанного периода', after['conditions_text'])

    def test_reviewed_pdf_mirrors_keep_tier_ids_and_separate_document_origin(self):
        first = self.rows()
        parent = 'https://manteracongress.ru/loyalty-program'
        second = self.rows(parent=parent, url=rules.PDF_LINKS[parent])
        self.assertEqual([row['id'] for row in first], [row['id'] for row in second])
        self.assertEqual(second[0]['source_url'], rules.PDF_LINKS[parent])
        self.assertNotEqual(first[0]['content_sha256'], second[0]['content_sha256'])

    def test_rates_and_thresholds_come_from_the_owned_clause(self):
        text = fixture().replace('вознаграждения — 3%', 'вознаграждения — 4,25%', 1)
        text = text.replace('до 59 999,99 рублей', 'до 69 999,99 рублей', 1)
        text += '\n7.12. Другой пример: 99% и 1 000 бонусов, не принадлежащий уровню.'
        rows = self.rows(text)
        fields = rules.source_fields(rows[0]['details']['public_reward_evidence'])
        self.assertEqual(fields['terms'][0]['value'], '4.25')
        self.assertIn('69 999,99', fields['scope']['qualifying_spend_clause'])
        self.assertEqual(fields['terms'][1]['value'], '20')
        self.assertEqual(len(common(rows[0])['benefits']), 2)

    def test_missing_or_negated_material_restrictions_fail_closed(self):
        for clause in ('1.5', '4.6', '4.7', '6.1', '7.7', '8.3'):
            with self.subTest(clause=clause):
                text = '\n'.join(line for line in fixture().splitlines() if not line.startswith(clause + '. '))
                with self.assertRaisesRegex(ValueError, 'required_clauses'):
                    self.rows(text)
        text = fixture().replace('Каждый Партнёр может', 'Каждый Партнёр не может')
        with self.assertRaisesRegex(ValueError, 'partner_exceptions'):
            self.rows(text)

    def test_duplicate_missing_or_misowned_tiers_are_rejected(self):
        text = fixture()
        cases = [
            text + '\n' + next(line for line in text.splitlines() if line.startswith('4.1.')),
            '\n'.join(line for line in text.splitlines() if not line.startswith('4.3.')),
            text.replace('4.2. Ценитель', '4.2. Гость'),
            text.replace('для Статуса «Гость»', 'для Статуса «Знаток»'),
            text.replace('вознаграждения — 3%', 'вознаграждения — -3%'),
            text.replace('вознаграждения — 3%', 'вознаграждения — 103%'),
        ]
        for malformed in cases:
            with self.subTest(case=cases.index(malformed)), self.assertRaises(ValueError):
                self.rows(malformed)

    def test_source_link_and_document_binding_cannot_be_substituted(self):
        with self.assertRaisesRegex(ValueError, 'source_link'):
            self.rows(url=rules.PDF_LINKS['https://manteracongress.ru/loyalty-program'])
        row = self.rows()[0]
        for field, value in (('document_sha256', 'f' * 64), ('parent_sha256', 'f' * 64),
                             ('tier', 'Легенда'), ('projection_version', True)):
            evidence = copy.deepcopy(row['details']['public_reward_evidence'])
            evidence[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'document_binding'):
                rules.source_fields(evidence)
        altered = copy.deepcopy(row)
        altered['details']['document_sha256'] = 'f' * 64
        with self.assertRaisesRegex(ValueError, 'document_evidence_mismatch'):
            validate_record(altered)

    def test_page_hash_and_clause_identity_survive_serialization(self):
        evidence = copy.deepcopy(self.rows()[0]['details']['public_reward_evidence'])
        evidence['pages'][0]['text'] += '\nInjected 100% cash claim'
        evidence['binding_sha256'] = rules.digest({k: v for k, v in evidence.items() if k != 'binding_sha256'})
        with self.assertRaisesRegex(ValueError, 'page_evidence'):
            rules.source_fields(evidence)
        with self.assertRaisesRegex(ValueError, 'document_identity'):
            self.rows(fixture().replace('Мантера Моменты', 'Другая программа', 1))

    def test_page_number_and_line_wrap_do_not_become_clause_content(self):
        text = fixture()
        boundary = text.index('Бонусную карту')
        pages = [page(text[:boundary]), page('2\n' + text[boundary:], 2)]
        rows = self.rows(pages=pages)
        self.assertIn('Предъявите Бонусную карту', rows[0]['redemption_text'])
        self.assertNotIn('Предъявите 2', rows[0]['redemption_text'])

    def test_invalid_or_empty_pdf_cannot_supply_fresh_rules(self):
        with self.assertRaises(ValueError):
            rules.parse(b'%PDF-not-a-complete-file', NOW, url=PDF, parent_url=PARENT, parent_sha256='a' * 64)
        with self.assertRaisesRegex(ValueError, 'pdf_text_bound'):
            rules.parse(binary(), NOW, url=PDF, parent_url=PARENT, parent_sha256='a' * 64)

    def test_future_revision_is_not_relabelled_current(self):
        with self.assertRaisesRegex(ValueError, 'revision_not_effective'):
            self.rows(now='2026-11-30T23:59:59+00:00')
        rows = self.rows(fixture().replace('с 1 декабря 2026 года', 'с 3 декабря 2026 года'))
        self.assertEqual(rows[0]['valid_from'], '2026-12-03')
        self.assertEqual(rows[0]['observed_at'], NOW)

    def test_partial_rules_append_without_refreshing_faq_or_retiring_partners(self):
        rows = self.rows()
        memory, client = memory_and_client(bundle(OLD))
        before = copy.deepcopy(memory.tabs['parser_offers']['values'])
        current = payload(rows)
        self.assertNotIn(mantera.SOURCE, validate_inventories(current))
        changed = apply(memory, client, current)
        self.assertEqual(len(changed), 5)
        after = memory.tabs['parser_offers']['values']
        self.assertEqual(after[:len(before)], before)
        self.assertEqual(len(after), len(before) + 5)
        self.assertEqual({row[22] for row in after[len(before):]}, {NOW})
        health = health_summary(current)[0]
        self.assertFalse(health['healthy'])
        self.assertFalse(health['inventory_complete'])
        self.assertFalse(health['blocking'])


if __name__ == '__main__':
    unittest.main()
