"""Disposable-database acceptance for explicit statement-scoped consent."""
from contextlib import closing
from copy import deepcopy
from decimal import Decimal as D
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import pandas as pd
import db
import parsing
import sapphire_association as association
import sapphire_balance_metadata as sapphire
from import_history import commit_statement
from _qa_post_import_message import CompletionTests

SOURCE = Path(os.environ['ARETI_DECEMBER_SOURCE_ROOT'])/'2026.12.03 9A800D2B-E91E-4EC1-8C03-9910A03551DA-list.pdf'


class AssociationTests(CompletionTests):
    def seed(self):
        self.raw = SOURCE.read_bytes()
        self.frame = parsing.parse_pdf(BytesIO(self.raw))
        self.balance = self.frame.attrs['statement_balance']
        self.digest = sha256(self.raw).hexdigest()
        with closing(db.get_connection()) as c:
            c.execute("INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES('Timur Bekmambetov','Sapphire Chase','4147202716389513','USD','USD/USD')")
            c.commit()
        self.account = next(a for a in db.get_accounts().to_dict('records') if a['bank']=='Sapphire Chase')

    def consent(self):
        self.frame.attrs['sapphire_association'] = association.confirm(self.frame, self.account,
            db.get_accounts(), 'Synthetic reviewer', self.digest, self.balance['account_number'], True)

    def test_explicit_consent_continuity_audit_reconciliation_duplicates(self):
        self.seed()
        # Seed historical activity under the canonical account before the new statement.
        old=parsing.prepare_dataframe_from_tabular(pd.DataFrame([dict(Date='2026-09-10',Description='Historical purchase',Amount='-2.00')]))
        db.save_pending_transactions(db.apply_account_and_rates(old,self.account),'history.csv',sha256(b'history').hexdigest())
        before=self.snapshot()
        self.consent()
        mapped=db.apply_account_and_rates(self.frame,self.account)
        self.assertEqual(self.snapshot(),before)
        self.assertTrue(mapped.account_number.eq(self.account['account_number']).all())
        self.assertEqual(len(mapped),5)
        frozen=self.snapshot()
        with patch.object(db,'save_statement_balance',side_effect=RuntimeError('injected failure')):
            with self.assertRaises(RuntimeError):commit_statement(db,mapped,SOURCE.name,self.digest,self.balance,self.account)
        self.assertEqual(self.snapshot(),frozen)
        self.assertEqual(commit_statement(db,mapped,SOURCE.name,self.digest,self.balance,self.account)[0],5)
        saved=self.snapshot()
        self.assertTrue(commit_statement(db,mapped,SOURCE.name,self.digest,self.balance,self.account)[1])
        self.assertEqual(saved,self.snapshot())
        with closing(db.get_connection()) as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM classified_transactions WHERE account_number=?',(self.account['account_number'],)).fetchone()[0],6)
            self.assertEqual(c.execute('SELECT account_number FROM account_list WHERE id=?',(self.account['id'],)).fetchone()[0],self.account['account_number'])
            row=c.execute('SELECT notes FROM statement_balances WHERE statement_hash=?',(self.digest,)).fetchone()[0]
            event=json.loads(row.splitlines()[1])
            self.assertEqual(event['source_number'],self.balance['account_number'])
            self.assertEqual(event['account']['account_number'],self.account['account_number'])
            self.assertEqual(event['actor'],'Synthetic reviewer')
            self.assertEqual(event['source_hash'],self.digest)
        import latest_import_balances as report
        row=next(r for r in report.snapshot(db)[0] if r['Account number']==self.account['account_number'])
        self.assertEqual(tuple(row[k] for k in ('Opening balance','Credits / money in','Debits / money out','Closing balance')),tuple(map(D,['-527.69','0','-385.87','-913.56'])))

    def test_unknown_unconfirmed_and_forged_association_blocked(self):
        self.seed();frozen=self.snapshot()
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(self.frame,self.account)
        for checked,actor,number in [(False,'Reviewer',self.balance['account_number']),(True,'',self.balance['account_number']),(True,'Reviewer','0000000000000000')]:
            with self.assertRaises(sapphire.SapphireSourceError):association.confirm(self.frame,self.account,db.get_accounts(),actor,self.digest,number,checked)
        self.consent()
        self.frame.attrs['sapphire_association']['consent']['source_number']='0000000000000000'
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(self.frame,self.account)
        self.assertEqual(frozen,self.snapshot())

    def test_other_account_ambiguity_existing_owner_and_setup_race_blocked(self):
        self.seed();self.consent()
        unrelated=next(a for a in db.get_accounts().to_dict('records') if a['bank']=='Test')
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(self.frame,unrelated)
        with closing(db.get_connection()) as c:
            c.execute("INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES('Timur Bekmambetov','Sapphire Chase','1234567890123456','USD','USD/USD')");c.commit()
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(self.frame,self.account)
        with closing(db.get_connection()) as c:
            c.execute("DELETE FROM account_list WHERE account_number='1234567890123456'")
            c.execute("INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES('Different Owner','Sapphire Chase',?,'USD','USD/USD')",(self.balance['account_number'],));c.commit()
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(self.frame,self.account)
        with closing(db.get_connection()) as c:
            c.execute("DELETE FROM account_list WHERE account_name='Different Owner'");c.commit()
        mapped=db.apply_account_and_rates(self.frame,self.account)
        with closing(db.get_connection()) as c:
            c.execute("UPDATE account_list SET account_number='changed' WHERE id=?",(self.account['id'],));c.commit()
        frozen=self.snapshot()
        with self.assertRaises(sapphire.SapphireSourceError):commit_statement(db,mapped,SOURCE.name,self.digest,self.balance,self.account)
        self.assertEqual(frozen,self.snapshot())

    def test_token_cannot_cross_documents_accounts_or_changed_movements(self):
        self.seed();self.consent()
        for field in ('sapphire_document_hash','sapphire_association'):
            frame=self.frame.copy();frame.attrs=deepcopy(self.frame.attrs)
            frame.attrs[field]='different' if field.endswith('hash') else {}
            with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(frame,self.account)
        frame=self.frame.copy();frame.loc[0,'Amount']=D('-999')
        with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(frame,self.account)
        mapped=db.apply_account_and_rates(self.frame,self.account)
        with self.assertRaisesRegex(ValueError,'document identity'):commit_statement(db,mapped,SOURCE.name,'different',self.balance,self.account)

    def test_real_ui_confirmation_preview_readonly_and_user_scope(self):
        self.seed();self.file=BytesIO(self.raw);self.file.name=SOURCE.name
        frozen=self.snapshot();app=self.run_app(self.app())
        self.assertFalse(app.error,[e.value for e in app.error])
        self.assertFalse(any(b.label=='Import statement' for b in app.button))
        next(x for x in app.text_input if x.label.startswith('Enter the complete')).set_value(self.balance['account_number'])
        next(x for x in app.checkbox if x.label.startswith('I verified')).check()
        self.run_app(app)
        next(x for x in app.button if x.label=='Confirm Sapphire statement association').click()
        self.run_app(app)
        self.assertFalse(app.error,[e.value for e in app.error])
        self.assertTrue(any('Prepared 5 transactions' in e.value for e in app.success))
        self.assertTrue(any(b.label=='Import statement' for b in app.button))
        self.assertEqual(frozen,self.snapshot())
        from _qa_auth01_support import authenticated_app
        with patch.dict(os.environ, {'LOGIN_USERNAME':'Another reviewer'}), authenticated_app(app):
            self.run_app(app)
        self.assertFalse(any(b.label=='Import statement' for b in app.button))
        self.assertEqual(frozen,self.snapshot())

    def test_credit_balance_sign_independent_of_identifier_confirmation(self):
        self.seed()
        # Source-reader fixture for an actual credit: prior credit 500 exceeds current charges.
        import pdfplumber
        from types import SimpleNamespace
        with pdfplumber.open(BytesIO(self.raw)) as doc:pages=[p.extract_text() or '' for p in doc.pages]
        pages=[p.replace('Previous Balance $527.69','Previous Balance -$500.00').replace('$913.56','-$114.13') for p in pages]
        frame=sapphire.parse_pages(pages);b=frame.attrs['statement_balance']
        self.assertEqual(b['opening_balance'],D('-500'));self.assertEqual(b['closing_balance'],D('-114.13'))
        self.assertEqual(-b['closing_balance'],D('114.13'))
        frame.attrs['sapphire_document_hash']=self.digest
        frame.attrs['sapphire_association']=association.confirm(frame,self.account,db.get_accounts(),'Synthetic reviewer',self.digest,b['account_number'],True)
        mapped=db.apply_account_and_rates(frame,self.account)
        commit_statement(db,mapped,'synthetic-credit.pdf',self.digest,b,self.account)
        import latest_import_balances as report
        row=next(r for r in report.snapshot(db)[0] if r['Account number']==self.account['account_number'])
        self.assertEqual(row['Closing balance'],D('114.13'))


if __name__=='__main__':
    suite=unittest.TestSuite(AssociationTests(n) for n in AssociationTests.__dict__ if n.startswith('test_'))
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
