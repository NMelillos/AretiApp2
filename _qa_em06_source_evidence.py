"""EM-06 bounded evidence: zero/new-account support and corrupt-source rejection."""
from decimal import Decimal as D
from pathlib import Path
import unittest
import pandas as pd
import pdfplumber
from cnb_import import parse_cnb,cnb_account,CNBParseError,is_cnb
from _qa_cnb_import import TEXT

class SourceEvidenceTests(unittest.TestCase):
    def test_characterisation_zero_opening_and_new_setup_driven_accounts(self):
        for number in ('129048050','823456789'):
            with self.subTest(number=number):
                frame=parse_cnb([TEXT.replace('987654321',number)],{'Keywords':'0'+number})
                balance=frame.attrs['statement_balance']
                self.assertEqual((balance['account_number'],balance['currency'],balance['opening_balance']),
                                 (number,'USD',D('0.00')))
                self.assertEqual((len(frame),balance['closing_balance']),(3,D('250.00')))
                accounts=pd.DataFrame([dict(id=1,account_name='Synthetic',bank='CNB',account_number=number,currency='USD')])
                self.assertEqual(cnb_account(frame,accounts)['id'],1)
                with self.assertRaises(CNBParseError):cnb_account(frame,accounts.assign(account_number='wrong'))
                with self.assertRaises(CNBParseError):cnb_account(frame,pd.concat([accounts,accounts.assign(id=2)]))

    def test_original_8050_is_recognised_but_corrupt_text_fails_closed(self):
        root=Path(r'C:/Users/Student/OneDrive - Cyprus University of Technology/Documents/ChatGPT/AI Family Coach Cyprus/areti-stabilisation-20261208/evidence/Areti_2026-12-08')
        source=root/'05_CNB'/'CNB Debit Card #8050.pdf'
        with pdfplumber.open(source) as doc:
            pages=[p.extract_text() or '' for p in doc.pages]
            self.assertTrue(is_cnb('\n'.join(pages)))
            with self.assertRaisesRegex(CNBParseError,'validation failed; no rows imported'):
                parse_cnb(pages,doc.metadata)
        self.assertIn('j Account number 129048050',pages[0])
        self.assertEqual(D('0.00')+D('2000.00')-sum(map(D,['47.45','115.74','59.29'])),D('1777.52'))

if __name__=='__main__':unittest.main(verbosity=2)
