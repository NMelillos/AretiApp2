"""Incident A: source-backed closing proof survives unique Setup replacement."""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import db
import flexline_balance_metadata as loan
import latest_import_balances as report
from balance_report_sections import grand_total, totals


class LoanContinuityTests(unittest.TestCase):
    def setUp(self):
        self.assertFalse(db.USING_POSTGRES)
        self.temp = tempfile.TemporaryDirectory(dir=os.environ['TEMP'])
        self.db_patch = patch.object(db, 'DB_PATH', str(Path(self.temp.name)/'loan.sqlite'))
        self.db_patch.start()
        db.init_db()
        self.account = dict(id=1172, account_name='Woking Way LLC',
                            bank='Fifth Third (ex-Comerica)',
                            account_number='055-9000-0991 Credit line 00548546519',
                            currency='USD', rate_type='USD/USD')
        self.digest = '57d051ca658cb91f9823c6e6347da74be7f5c1cadc04182097eddb84653353e1'
        self.note = dict(action=loan.ACTION, actor='Areti', source_hash=self.digest,
                         setup_id=1041, confirmed_at='2026-12-08T06:51:14+00:00',
                         transaction_changes=0, statement_date='2026-12-05', new_balance='-770929.03')
        self.row = dict(source=loan.SOURCE, **{k:self.account[k] for k in
                        ('bank','account_name','account_number','currency')},
                        statement_bank=self.account['bank'], statement_account_name=self.account['account_name'],
                        statement_account_number=self.account['account_number'], statement_currency='USD',
                        closing_balance='-770929.03', period_end='2026-12-05',
                        balance_statement_hash=self.digest, transaction_count=0, source_rows=0,
                        account_id=1172, notes=json.dumps(self.note))
        with closing(db.get_connection()) as c:
            c.execute('INSERT INTO account_list(id,account_name,bank,account_number,currency,rate_type) VALUES(?,?,?,?,?,?)',
                      tuple(self.account.values()))
            c.commit()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    def valid(self, row=None):
        with closing(db.get_connection()) as c:
            before='\n'.join(c.iterdump())
            result=loan.verified_closing_record(c,self.row if row is None else row)
            self.assertEqual(before,'\n'.join(c.iterdump()))
            return result

    def test_characterisation_original_source_and_invalid_proofs(self):
        with closing(db.get_connection()) as c:
            c.execute('UPDATE account_list SET id=1041 WHERE id=1172');c.commit()
        original=dict(self.row,account_id=1041)
        self.assertTrue(self.valid(original))
        self.assertFalse(self.valid(dict(original,statement_currency='EUR')))
        self.assertFalse(self.valid(dict(original,closing_balance='770929.03')))

    def test_original_and_replaced_setup_ids_keep_historical_audit(self):
        original=json.dumps(self.note)
        self.assertTrue(self.valid())
        with closing(db.get_connection()) as c:
            c.execute('UPDATE account_list SET id=1041 WHERE id=1172');c.commit()
        row=dict(self.row,account_id=1041)
        self.assertTrue(self.valid(row))
        self.assertEqual(original,self.row['notes'])

    def test_duplicate_identity_and_changed_current_identity_rejected(self):
        with closing(db.get_connection()) as c:
            c.execute('INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES(?,?,?,?,?)',
                      (self.account['account_name'],self.account['bank'],loan.SETUP_ACCOUNT,'USD','USD/USD'))
            c.commit()
        self.assertFalse(self.valid())
        with closing(db.get_connection()) as c:
            c.execute('DELETE FROM account_list WHERE id<>1172');c.commit()
        for field,value in [('account_name','Other owner'),('bank','Other bank'),
                            ('account_number','00548546519'),('currency','EUR')]:
            with self.subTest(field=field), closing(db.get_connection()) as c:
                c.execute('UPDATE account_list SET '+field+'=? WHERE id=1172',(value,));c.commit()
                self.assertFalse(self.valid())
                c.execute('UPDATE account_list SET '+field+'=? WHERE id=1172',(self.account[field],));c.commit()

    def test_source_audit_and_account_tampering_still_rejected(self):
        for field,value in [('action','other'),('actor',''),('source_hash','a'*64),
                            ('setup_id',0),('setup_id',True),('setup_id','1041'),
                            ('confirmed_at','2026-12-08T06:51:14'),('transaction_changes',1),
                            ('statement_date','2026-12-06'),('new_balance','-770929.04')]:
            with self.subTest(field=field,value=value):
                note=dict(self.note);note[field]=value
                self.assertFalse(self.valid(dict(self.row,notes=json.dumps(note))))
        for field,value in [('account_name','Other owner'),('bank','Other bank'),
                            ('account_number','00548546519'),('statement_currency','EUR'),
                            ('account_id',999),('transaction_count',1),('source_rows',1),
                            ('closing_balance','770929.03'),('source','parsed')]:
            with self.subTest(field=field):self.assertFalse(self.valid(dict(self.row,**{field:value})))
        with closing(db.get_connection()) as c:
            c.execute('INSERT INTO classified_transactions(statement_hash,row_hash) VALUES(?,?)',(self.digest,'unexpected'))
            c.commit()
        self.assertFalse(self.valid())

    def test_both_original_pdfs_and_independent_source_arithmetic(self):
        root=Path(os.environ.get('ARETI_STABILISATION_EVIDENCE_ROOT',
             r'C:/Users/Student/OneDrive - Cyprus University of Technology/Documents/ChatGPT/AI Family Coach Cyprus/areti-stabilisation-20261208/evidence/Areti_2026-12-08'))
        files=[root/'01_Loan'/'Woking Way 01.01.27 loan stmt.pdf',
               Path(os.environ.get('ARETI_LOAN_STANDALONE_SOURCE',r'C:/Users/Student/Downloads/Woking Way 01.01.27 loan stmt.pdf'))]
        hashes=[]
        for f in files:
            content=f.read_bytes();hashes.append(sha256(content).hexdigest())
            self.assertTrue(loan.recognized(content))
            result=loan.parse(content)
            self.assertEqual((result['account_number'],result['period_end'],result['closing_balance']),
                             ('00548546519','2026-12-05',D('-770929.03')))
            self.assertNotIn('period_start',result)
        self.assertNotEqual(*hashes)
        self.assertEqual(D('770939.53')+D('0.00')+D('4869.20')-D('4879.70'),D('770929.03'))

    def test_actual_report_usd_identity_debt_and_grand_total_contribution(self):
        # Disposable TEXT storage models the production exact-decimal contract;
        # SQLite REAL storage deliberately remains unverified by the report.
        with closing(db.get_connection()) as c:
            schema=c.execute("SELECT sql FROM sqlite_master WHERE name='statement_balances'").fetchone()[0]
            c.execute('DROP TABLE statement_balances');c.execute(schema.replace('REAL','TEXT'))
            c.execute('INSERT INTO statement_imports(statement_hash,statement_name,imported_at,transaction_count) VALUES(?,?,?,0)',
                      (self.digest,'loan.pdf','2026-12-08T06:51:14+00:00'))
            c.commit()
        self.assertTrue(db.save_statement_balance(self.digest,'loan.pdf',
            dict(source=loan.SOURCE,currency='USD',period_end='2026-12-05',closing_balance=D('-770929.03'),notes=json.dumps(self.note)),self.account))
        with closing(db.get_connection()) as c:before='\n'.join(c.iterdump())
        with patch.object(db,'_resolve_rate_for_values',side_effect=AssertionError('USD FX forbidden')):
            rows,_,_=report.snapshot(db)
        self.assertEqual(len(rows),1);row=rows[0]
        self.assertEqual(row['Status'],'CLOSING ONLY')
        self.assertEqual(row['Verification'],'VERIFIED CLOSING METADATA ONLY')
        self.assertEqual(row['Closing balance converted to USD'],D('-770929.03'))
        self.assertIn('1 (USD identity)',row.values())
        self.assertEqual(totals(rows)['Debts'],D('-770929.03'))
        self.assertEqual(grand_total(rows),D('-770929.03'))
        deposit={'Bank':'Synthetic deposit','Account number':'test','Status':'IMPORTED',
                 'Verification':'SOURCE RECONCILIATION NOT VERIFIED','Closing balance converted to USD':D('1000000.00')}
        self.assertEqual(grand_total([deposit]+rows)-grand_total([deposit]),D('-770929.03'))
        with closing(db.get_connection()) as c:self.assertEqual(before,'\n'.join(c.iterdump()))


if __name__=='__main__':unittest.main(verbosity=2)
