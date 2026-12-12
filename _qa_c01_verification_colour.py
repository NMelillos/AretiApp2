"""C-01 exact Verification label colour; preserve report values and compact grid."""
from copy import deepcopy
from decimal import Decimal as D
from datetime import datetime
import re, unittest
import _qa_em04_status_colours as fixtures
from latest_import_balances import print_document, screen_document
from latest_balances_compact import compact_html
from balance_report_sections import totals, grand_total

class VerificationColourTests(unittest.TestCase):
    def test_characterisation_values_totals_inputs_and_compact_grid(self):
        rows=fixtures.StatusColourTests().rows(); before=deepcopy(rows)
        document=print_document(rows,D('100'),[])
        compact=compact_html(rows)
        self.assertIn('100.00',document); self.assertIn('100.00',compact)
        self.assertEqual(totals(rows)['Deposits'],D('100'))
        self.assertIsNone(grand_total(rows)); self.assertEqual(rows,before)
        self.assertNotIn('Verification',compact)
        headers=re.findall(r'<thead>(.*?)</thead>',compact,re.S)
        self.assertEqual(len(headers),2)
        self.assertTrue(all(len(re.findall(r'<th\b',header))==9 for header in headers))

    def test_exact_missing_verification_red_in_print_and_screen(self):
        for value in ('NO IMPORT','INCOMPLETE'):
            with self.subTest(value=value):
                row=fixtures.StatusColourTests().rows()[0]
                row['Verification']=value
                document=print_document([row],D('100'),[])
                for html in (document,screen_document(document,[row])):
                    cell=next(c for c in fixtures.Cells(html).cells if c[0]=='td' and c[2]==value)
                    self.assertEqual(cell[1].get('class'),'status-attention')
                    self.assertIn('.status-attention { color: #b42318; }',html)

    def test_other_verification_values_keep_colour_and_compact_output(self):
        when=datetime.fromisoformat('2026-12-12T10:00:00+02:00')
        row=fixtures.StatusColourTests().rows()[0]
        for value in ('SOURCE RECONCILIATION NOT VERIFIED','INCOMPLETE METADATA','UNVERIFIED','SETUP/SOURCE LABEL MISMATCH'):
            row['Verification']=value
            baseline=compact_html([row],when)
            document=print_document([row],D('100'),[],when)
            for html in (document,screen_document(document,[row])):
                cell=next(c for c in fixtures.Cells(html).cells if c[0]=='td' and c[2]==value)
                self.assertNotEqual(cell[1].get('class'),'status-attention')
            self.assertEqual(compact_html([row],when),baseline)

if __name__=='__main__': unittest.main(verbosity=2)
