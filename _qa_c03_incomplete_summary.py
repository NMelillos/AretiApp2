"""C-03 unavailable sticky totals follow both missing statuses, without changing totals."""
from copy import deepcopy
from decimal import Decimal as D
import re,unittest
import _qa_em04_status_colours as fixtures
from latest_import_balances import print_document,screen_document
from latest_balances_compact import compact_html
from balance_report_sections import totals,grand_total

RED='<span class="status-attention">NOT AVAILABLE</span>'
def summary(html):
    return re.search(r'<div class="grand-summary">(.*?)</div>',html,re.S)[1]

class IncompleteSummaryTests(unittest.TestCase):
    def test_characterisation_no_import_and_available_summary_values_unchanged(self):
        rows=fixtures.StatusColourTests().rows()
        for row,expected in ((rows[1],RED),(rows[0],'$100.00')):
            before=deepcopy(row)
            document=print_document([row],D('100'),[])
            html=screen_document(document,[row])
            self.assertIn(expected,summary(html)); self.assertEqual(row,before)
        self.assertEqual(totals([rows[0]])['Deposits'],D('100'))
        self.assertEqual(grand_total([rows[0]]),D('100'))

    def test_incomplete_only_sticky_summary_red_for_one_or_multiple_accounts(self):
        for count in (1,2):
            rows=[dict(fixtures.StatusColourTests().rows()[0],**{
                'Account number':str(i),'Status':'INCOMPLETE','Verification':'INCOMPLETE METADATA',
                'Closing balance converted to USD':'NOT AVAILABLE'}) for i in range(count)]
            before=deepcopy(rows); document=print_document(rows,D('0'),[])
            for supplied in (rows,None):
                with self.subTest(count=count,rows_supplied=supplied is not None):
                    self.assertIn(RED,summary(screen_document(document,supplied)))
            self.assertIsNone(grand_total(rows)); self.assertEqual(totals(rows)['Deposits'],D('0'))
            self.assertEqual(rows,before)
            self.assertTrue(any(c[2]=='NOT AVAILABLE' and 'color:#b42318' in c[1].get('style','') for c in fixtures.Cells(compact_html(rows)).cells))

    def test_unrelated_unavailable_cause_keeps_existing_summary_colour(self):
        row=fixtures.StatusColourTests().rows()[0]
        row.update({'Verification':'UNVERIFIED','Closing balance converted to USD':'NOT AVAILABLE'})
        before=deepcopy(row)
        html=screen_document(print_document([row],D('0'),[]),[row])
        self.assertIn('NOT AVAILABLE',summary(html)); self.assertNotIn('status-attention',summary(html))
        self.assertEqual(row,before); self.assertIsNone(grand_total([row]))

if __name__=='__main__': unittest.main(verbosity=2)
