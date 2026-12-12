"""EM-04 HTML styling only; retain data, layout, totals and other status colours."""
from copy import deepcopy
from decimal import Decimal as D
from datetime import datetime
from html.parser import HTMLParser
import unittest
from latest_import_balances import COLUMNS,print_document,screen_document
from latest_balances_compact import compact_html
from balance_report_sections import totals,grand_total

class Cells(HTMLParser):
    def __init__(self,html):
        super().__init__();self.cells=[];self.current=None;self.feed(html)
    def handle_starttag(self,tag,attrs):
        if tag in ('td','th'):self.current=[tag,dict(attrs),'']
    def handle_data(self,data):
        if self.current is not None:self.current[2]+=data
    def handle_endtag(self,tag):
        if tag in ('td','th') and self.current is not None:
            self.cells.append(self.current);self.current=None

class StatusColourTests(unittest.TestCase):
    def rows(self):
        template=dict.fromkeys(COLUMNS,'')
        template.update({'Bank':'Synthetic','Account name':'Existing correct','Account number':'A',
            'Currency':'USD','Opening balance':D('100'),'Closing balance':D('100'),
            'Closing balance converted to USD':D('100'),'Status':'IMPORTED',
            'Verification':'SOURCE RECONCILIATION NOT VERIFIED','Statement end date':'2026-12-01'})
        return [template,dict(template,**{'Account number':'B','Account name':'Missing','Status':'NO IMPORT',
            'Closing balance':None,'Closing balance converted to USD':'NOT AVAILABLE'}),
            dict(template,**{'Account number':'C','Account name':'Incomplete','Status':'INCOMPLETE',
            'Closing balance converted to USD':'NOT AVAILABLE'})]

    def test_characterisation_values_totals_layout_and_inputs_unchanged(self):
        rows=self.rows();before=deepcopy(rows)
        document=print_document(rows,D('100'),[])
        compact=compact_html(rows)
        self.assertEqual(document.count('<tbody>'),2)
        self.assertEqual(compact.count('<tbody>'),2)
        self.assertIn('100.00',document);self.assertIn('100.00',compact)
        self.assertEqual(totals(rows)['Deposits'],D('100'))
        self.assertIsNone(grand_total(rows));self.assertEqual(rows,before)

    def test_attention_status_and_not_available_red_in_print_and_screen(self):
        rows=self.rows();document=print_document(rows,D('100'),[])
        for html in (document,screen_document(document,rows)):
            cells=Cells(html).cells
            for label in ('NO IMPORT','INCOMPLETE'):
                self.assertEqual(next(c for c in cells if c[2]==label)[1].get('class'),'status-attention')
            missing=[c for c in cells if c[0]=='td' and c[2]=='NOT AVAILABLE']
            self.assertTrue(missing)
            self.assertTrue(all(c[1].get('class')=='status-attention' for c in missing))
            self.assertNotEqual(next(c for c in cells if c[2]=='IMPORTED')[1].get('class'),'status-attention')
            self.assertIn('.status-attention { color: #b42318; }',html)

    def test_compact_missing_values_and_footer_red_without_new_columns(self):
        rows=self.rows();html=compact_html(rows);cells=Cells(html).cells
        self.assertNotIn('>NO IMPORT<',html);self.assertNotIn('>INCOMPLETE<',html)
        missing=[c for c in cells if c[2]=='NOT AVAILABLE']
        self.assertTrue(missing);self.assertTrue(all('color:#b42318' in c[1].get('style','') for c in missing))
        dash=[c for c in cells if c[0]=='td' and c[2]=='—' and 'text-align:right' in c[1].get('style','')]
        self.assertTrue(dash);self.assertTrue(all('color:#b42318' in c[1].get('style','') for c in dash))
        self.assertEqual(len([c for c in cells if c[0]=='td']),28)  # 27 body cells plus existing explanatory footer

    def test_other_missing_rate_status_keeps_existing_colour(self):
        row=self.rows()[0];row.update({'Closing balance converted to USD':'NOT AVAILABLE','Verification':'UNVERIFIED'})
        html=print_document([row],D('0'),[])
        value=next(c for c in Cells(html).cells if c[0]=='td' and c[2]=='NOT AVAILABLE')
        self.assertNotEqual(value[1].get('class'),'status-attention')
        html=compact_html([row]);missing=[c for c in Cells(html).cells if c[2]=='NOT AVAILABLE']
        self.assertTrue(all('color:#b42318' not in c[1].get('style','') for c in missing))

if __name__=='__main__':unittest.main(verbosity=2)
