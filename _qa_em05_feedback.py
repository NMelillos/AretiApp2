from contextlib import closing
"""EM-05 display-only receipt/history consistency, isolated database."""
import ast
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import pandas as pd
import db
from _qa_post_import_message import CompletionTests

class FeedbackTests(unittest.TestCase):
    setUp=CompletionTests.setUp
    tearDown=CompletionTests.tearDown
    csv=CompletionTests.csv
    app=CompletionTests.app
    run_app=CompletionTests.run_app
    import_file=CompletionTests.import_file
    counts=CompletionTests.counts
    snapshot=CompletionTests.snapshot
    complete=CompletionTests.complete

    def test_characterisation_csv_success_duplicate_and_readonly_history(self):
        app=self.run_app(self.app());self.import_file(app);self.complete(app,2)
        self.assertEqual(self.counts(),(2,1,1))
        before=self.snapshot();history=db.get_import_history()
        self.assertEqual(history.iloc[0]['duplicate_status'],'Imported')
        self.assertEqual(self.snapshot(),before)
        app=self.run_app(self.app())
        self.assertTrue(any('already exists' in e.value for e in app.warning))
        self.assertEqual(self.snapshot(),before)

    def test_return_count_without_committed_history_never_green(self):
        app=self.run_app(self.app());before=self.snapshot()
        with patch('import_history.commit_statement',return_value=(2,False,0)):
            self.import_file(app)
        self.assertFalse(any('have been imported into the database' in e.value for e in app.success))
        self.assertTrue(any('verified' in e.value.lower() for e in app.warning))
        self.assertEqual(self.snapshot(),before)

    def test_classifier_missing_pdf_warning_zero_csv_and_balance_only(self):
        from import_feedback import display_status
        row=dict(statement_name='statement.pdf',transaction_count=2,period_start='2026-11-01',
                 period_end='2026-11-30',account_number='synthetic',currency='USD',opening_balance=10,
                 closing_balance=8,money_in=0,money_out=2,reconciliation_status='OK')
        self.assertEqual(display_status(row),('Imported','success'))
        self.assertEqual(display_status(dict(row,reconciliation_status='Needs review')),('Imported with balance warning','warning'))
        self.assertEqual(display_status(dict(row,closing_balance=None)),('Incomplete / missing balances','warning'))
        self.assertEqual(display_status(dict(row,statement_name='transactions.csv',closing_balance=None)),('Imported','success'))
        self.assertEqual(display_status(dict(row,transaction_count=0,opening_balance=8,money_in=0,money_out=0)),('Imported','success'))
        self.assertEqual(display_status(row,balance_only=True),('Balance-only','success'))

    def test_ui_receipt_and_history_use_same_incomplete_status_without_writes(self):
        from import_feedback import committed_receipt
        from import_history import commit_statement
        app=self.run_app(self.app());self.import_file(app)
        with closing(db.get_connection()) as c:
            fingerprint=c.execute('SELECT statement_hash FROM statement_imports').fetchone()[0]
            c.execute("UPDATE statement_imports SET statement_name='missing.pdf'")
            c.commit()
        before=self.snapshot();history=db.get_import_history();row=history.iloc[0]
        receipt=committed_receipt(db,fingerprint,'Original completion')
        self.assertEqual(receipt['status'],row['duplicate_status'])
        self.assertEqual(receipt['status'],'Incomplete / missing balances')
        self.assertEqual(receipt['level'],'warning')
        self.assertEqual(self.snapshot(),before)

    def test_section_parent_requires_every_expected_history_and_balance(self):
        from import_feedback import committed_receipt
        from types import SimpleNamespace
        for prefix in ('Safra document ','Greek Revolut document '):
            history=pd.DataFrame([dict(statement_hash=k,duplicate_status='Imported') for k in ('a','b')])
            balances=pd.DataFrame([dict(statement_hash=k,source=prefix+'parent') for k in ('a','b')])
            fake=SimpleNamespace(get_import_history=lambda:history,get_statement_balances=lambda:balances)
            self.assertEqual(committed_receipt(fake,'parent','Complete',expected_sections=2)['level'],'success')
            with patch.object(fake,'get_import_history',return_value=history.iloc[:1]):
                self.assertEqual(committed_receipt(fake,'parent','Complete',expected_sections=2)['level'],'warning')
            with patch.object(fake,'get_statement_balances',return_value=balances.iloc[:1]):
                self.assertEqual(committed_receipt(fake,'parent','Complete',expected_sections=2)['level'],'warning')
            history.loc[1,'duplicate_status']='Imported with balance warning'
            receipt=committed_receipt(fake,'parent','Complete',expected_sections=2)
            self.assertEqual((receipt['status'],receipt['level']),('Imported with balance warning','warning'))

    def test_financial_commit_and_persistence_unchanged(self):
        baseline=subprocess.check_output(['git','show','HEAD:import_history.py'],text=True)
        get=lambda text:ast.dump(next(n for n in ast.parse(text).body if isinstance(n,ast.FunctionDef) and n.name=='commit_statement'))
        self.assertEqual(get(baseline),get(Path('import_history.py').read_text()))
        baseline=subprocess.check_output(['git','show','fa6736a4cb083e498b8116029bab55ce2e027934:db.py'])
        from _qa_perf01_source_contract import db_without_perf_reads
        self.assertEqual(baseline.replace(b'\r\n',b'\n'),db_without_perf_reads().encode('utf-8'))

if __name__=='__main__':unittest.main(verbosity=2)
