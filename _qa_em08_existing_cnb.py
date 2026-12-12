"""EM-08 original three-source CNB regression confirmation only."""
from decimal import Decimal as D
from pathlib import Path
from io import BytesIO
import os,unittest
import parsing

class ExistingCNBTests(unittest.TestCase):
    def test_all_three_originals_preserve_exact_source_contract(self):
        root=Path(os.environ['ARETI_DECEMBER_SOURCE_ROOT'])
        cases={'0206104569.pdf':('129036281',4,'3287.17','10612.34','10536.50','3363.01'),
               '0206104622.pdf':('129036486',7,'23154.04','18500','40661.85','992.19'),
               '0206104634.pdf':('129013494',7,'38223.73','117733','19134','136822.73')}
        count=0
        for name,(number,n,opening,incoming,outgoing,closing) in cases.items():
            with self.subTest(source=name):
                frame=parsing.parse_pdf(BytesIO((root/name).read_bytes()));balance=frame.attrs['statement_balance']
                self.assertEqual((balance['bank'],balance['account_number'],balance['currency']),('CNB',number,'USD'))
                self.assertEqual((balance['period_start'],balance['period_end']),('2026-10-31','2026-11-30'))
                self.assertEqual(tuple(balance[k] for k in ('opening_balance','money_in','money_out','closing_balance')),
                                 tuple(map(D,(opening,incoming,outgoing,closing))))
                self.assertEqual(len(frame),n);count+=n
                amounts=[D(str(a)) for a in frame.Amount]
                self.assertEqual(sum((a for a in amounts if a>0),D(0)),D(incoming))
                self.assertEqual(-sum((a for a in amounts if a<0),D(0)),D(outgoing))
                self.assertEqual(D(opening)+sum(amounts,D(0)),D(closing))
                self.assertTrue(all('2026-10-31'<=str(d)<='2026-11-30' for d in frame.Date))
        self.assertEqual(count,18)

if __name__=='__main__':unittest.main(verbosity=2)
