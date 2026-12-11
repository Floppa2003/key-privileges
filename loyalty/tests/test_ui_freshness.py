"""Native freshness filtering is scoped, idempotent, and cannot stomp a user edit."""
import sys, unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parents[1]))
import ui_freshness as u
from test_document_ui_migration import LIVE, NativeUI
F='=ARRAYFORMULA(LET(d;FILTER(\'_ui_catalog\'!A2:Q;1);keep;hits*IF($B$4="";1;1);FILTER(d;keep)))'
class NativeFreshnessTests(unittest.TestCase):
    # Formula verified in Google Sheets on Dec 1, when 33 KEY booking windows had closed.
    live_key_formula = (Path(__file__).parent / 'fixtures_live' /
                        'catalogue-native-formula-2026-12-01.txt').read_text().strip()
    current_key_formula = live_key_formula.replace(
        '"FlyStation — публичные акции"}',
        '"FlyStation — публичные акции";"SOLO Club — Bank of Georgia"}')

    def test_restored_and_current_workbooks_converge_on_verified_key_date_guard(self):
        for formula in (LIVE['formula'], u.upgrade_document_formula(LIVE['formula']), self.live_key_formula):
            with self.subTest(columns='A2:R' if 'A2:R' in formula else 'A2:Q'):
                self.assertEqual(u.upgrade_document_formula(u.upgrade_formula(formula)), self.current_key_formula)

    def test_partial_or_altered_key_date_guard_is_rejected(self):
        for original, replacement in (
            ('*keyOpen*', '*'),
            ('bookStartOK*bookEndOK*stayEndOK*bookable', 'bookStartOK*bookEndOK'),
            ('keyOpen*IF($B$4', 'keyOpen*keyOpen*IF($B$4'),
        ):
            with self.subTest(original=original):
                edited = self.live_key_formula.replace(original, replacement)
                self.assertNotEqual(edited, self.live_key_formula)
                with self.assertRaises(ValueError):
                    u.upgrade_formula(edited)

    def test_only_keep_predicate_is_extended_and_existing_search_preserved(self):
        new=u.upgrade_formula(F)
        self.assertIn('TODAY()-7',new)
        self.assertTrue(new.endswith('IF($B$4="";1;1);FILTER(d;keep)))'))
        self.assertIn('IFERROR(',new)
        for name in u.PROGRAMMES:self.assertIn(name,new)
        self.assertEqual(u.upgrade_formula(new),new)
    def test_unreviewed_or_modified_formula_rejected(self):
        for f in ('hello','=A1',F.replace('keep;hits*','other;hits*'),u.upgrade_formula(F).replace('TODAY()-7','TODAY()-70')):
            with self.assertRaises(ValueError):u.upgrade_formula(f)
    def test_no_new_ui_is_created(self):
        self.assertIsNone(u.prepare_ui(None,{},None))
    def test_concurrent_edit_rejected_before_write(self):
        client=NativeUI();plan=u.prepare_ui(client,client.metadata(),client.read)
        client.values[u.NOTE_RANGE]=[['edited']]
        with self.assertRaises(ValueError):u.apply_ui(client,plan,client.read)
        self.assertEqual(client.requests,[])
    def test_only_catalogue_ui_cells_are_written_and_readback_required(self):
        client=NativeUI();plan=u.prepare_ui(client,client.metadata(),client.read)
        with self.assertRaises(ValueError):u.verify_ui(client,plan,client.read)
        u.apply_ui(client,plan,client.read)
        cells=[r['updateCells']['start'] for r in client.requests if 'updateCells' in r]
        self.assertEqual([(r['rowIndex'],r['columnIndex']) for r in cells],[(8,0),(9,0),(5,2)])
        self.assertTrue(all(r['sheetId']==u.UI_ID for r in cells))
        u.verify_ui(client,plan,client.read)
