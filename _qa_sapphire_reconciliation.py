"""Source-backed preview arithmetic; private PDFs stay outside the repository."""
from copy import deepcopy
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
import os, unittest
import pandas as pd
import pdfplumber
import parsing
import sapphire_balance_metadata as sapphire
from _qa_sapphire_association import AssociationTests, SOURCE


def pages():
    with pdfplumber.open(SOURCE) as doc:
        return [p.extract_text() or '' for p in doc.pages]


class ReconciliationTests(AssociationTests):
    def test_original_source_exact_components_and_dated_interest(self):
        frame=parsing.parse_pdf(BytesIO(SOURCE.read_bytes()))
        b=frame.attrs['statement_balance'];r=sapphire.reconciliation(frame,b)
        self.assertEqual(len(frame),5)
        self.assertEqual(list(map(lambda a:D(str(a)),frame.Amount)),list(map(D,['-290','-14.99','-19.99','-14.99','-29'])))
        self.assertEqual(tuple(r[k] for k in ('opening','money_in','money_out','adjustment','total_out','calculated_closing','statement_closing','difference')),
                         tuple(map(D,['-527.69','0','-368.97','-16.90','-385.87','-913.56','-913.56','0'])))
        self.assertEqual(r['interest_details'],(('2026-11-27','PURCHASE INTEREST CHARGE',D('16.90')),))

    def test_older_original_payment_and_continuity(self):
        path=Path(os.environ['ARETI_BALANCE_UAT_ROOT']).parent/'qa-uat004-general-20261111/20261027-statements-9513-.pdf'
        frame=parsing.parse_pdf(BytesIO(path.read_bytes()))
        r=sapphire.reconciliation(frame,frame.attrs['statement_balance'])
        self.assertEqual(tuple(r[k] for k in ('opening','money_in','money_out','adjustment','statement_closing','difference')),
                         tuple(map(D,['-387.55','375','-507.96','-7.18','-527.69','0'])))

    def test_credit_overpayment_and_zero_interest_no_double_negation(self):
        original=pages()
        credit=[p.replace('Previous Balance $527.69','Previous Balance -$500.00').replace('$913.56','-$114.13') for p in original]
        f=sapphire.parse_pages(credit);r=sapphire.reconciliation(f,f.attrs['statement_balance'])
        self.assertEqual(r['opening'],D('500'));self.assertEqual(r['calculated_closing'],D('114.13'))
        # A synthetic source payment exceeding the remaining liability is a credit.
        paid=[p.replace('Payment, Credits $0.00','Payment, Credits -$1,000.00').replace('$913.56','-$86.44') for p in original]
        f=parsing.parse_pdf(BytesIO(SOURCE.read_bytes()))
        f=pd.concat([f,pd.DataFrame([dict(Date='2026-11-26',Description='Synthetic payment',Amount=D('1000'))])],ignore_index=True)
        f=sapphire.bind_summary(f,paid);r=sapphire.reconciliation(f,f.attrs['statement_balance'])
        self.assertEqual(r['money_in'],D('1000'));self.assertEqual(r['calculated_closing'],D('86.44'))
        zero=[p.replace('16.90','0.00').replace('$913.56','$896.66') for p in original]
        f=sapphire.parse_pages(zero);r=sapphire.reconciliation(f,f.attrs['statement_balance'])
        self.assertEqual(r['adjustment'],0);self.assertEqual(r['calculated_closing'],D('-896.66'))

    def test_missing_conflicting_duplicated_or_out_of_period_interest_fails(self):
        original=pages()
        for replacement in ('','11/27 PURCHASE INTEREST CHARGE 16.91','11/28 PURCHASE INTEREST CHARGE 16.90',
                            '11/27 UNKNOWN CHARGE 16.90','11/27 PURCHASE INTEREST CHARGE 16.90\n11/27 PURCHASE INTEREST CHARGE 16.90'):
            with self.subTest(replacement=replacement),self.assertRaises(sapphire.SapphireSourceError):
                sapphire.parse_pages([p.replace('11/27 PURCHASE INTEREST CHARGE 16.90',replacement) for p in original])

    def test_changed_rows_balances_interest_and_nonfinite_values_fail(self):
        self.seed();self.consent()
        for value in (D('NaN'),D('Infinity'),D('-290.001'),D('-290.01')):
            f=self.frame.copy();f.attrs=deepcopy(self.frame.attrs);f.loc[0,'Amount']=value
            with self.subTest(amount=value),self.assertRaises((sapphire.SapphireSourceError,ArithmeticError)):
                sapphire.validate_preview(f,self.balance,self.account,__import__('db').get_accounts())
        variants=[self.frame.iloc[:-1].copy(),pd.concat([self.frame,self.frame.iloc[-1:]],ignore_index=True)]
        f=self.frame.copy();f.loc[0,'Date']='2026-12-01';variants.append(f)
        f=self.frame.copy();f.loc[0,'Description']='Edited description';variants.append(f)
        for f in variants:
            f.attrs=deepcopy(self.frame.attrs)
            with self.assertRaises(sapphire.SapphireSourceError):
                sapphire.validate_preview(f,self.balance,self.account,__import__('db').get_accounts())
        for field,value in [('closing_balance',D('913.57')),('source_interest',D('16.91')),('source_interest_details',())]:
            b=deepcopy(self.balance);b[field]=value
            with self.subTest(field=field),self.assertRaises(sapphire.SapphireSourceError):sapphire.reconciliation(self.frame,b)

    def test_actual_preview_visible_equation_status_five_rows_readonly(self):
        self.seed();self.file=BytesIO(self.raw);self.file.name=SOURCE.name
        frozen=self.snapshot();app=self.run_app(self.app())
        next(x for x in app.text_input if x.label.startswith('Enter the complete')).set_value(self.balance['account_number'])
        next(x for x in app.checkbox if x.label.startswith('I verified')).check();self.run_app(app)
        next(x for x in app.button if x.label=='Confirm Sapphire statement association').click();self.run_app(app)
        self.assertFalse(app.error,[e.value for e in app.error])
        visible=' '.join(e.value for e in app.markdown)+' '+' '.join(e.value for e in app.caption)
        for text in ('Money out (transactions)','Interest adjustment','Calculated closing','Statement closing','Reconciliation difference',
                     '-368.97','-16.90','-913.56','2026-11-27','PURCHASE INTEREST CHARGE',
                     '-527.69 + (0.00) + (-368.97) + (-16.90) = -913.56'):
            self.assertIn(text,visible)
        self.assertTrue(any('Reconciliation verified' in e.value for e in app.success))
        self.assertTrue(any(len(e.value)==5 and 'Description' in e.value for e in app.dataframe))
        self.assertEqual(self.snapshot(),frozen)


if __name__=='__main__':
    suite=unittest.TestSuite(ReconciliationTests(n) for n in ReconciliationTests.__dict__ if n.startswith('test_'))
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
