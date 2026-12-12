"""Disposable, source-bound B-Projects identity and report status regressions."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
import importlib.util
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

import db
import bprojects_report_context as context
import latest_import_balances as report
from balance_report_sections import totals


class Cells(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.cells = []
        self.current = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag == 'td':
            self.current = [dict(attrs), '']

    def handle_data(self, data):
        if self.current is not None:
            self.current[1] += data

    def handle_endtag(self, tag):
        if tag == 'td' and self.current is not None:
            self.cells.append(self.current)
            self.current = None


class ReportIdentityTests(unittest.TestCase):
    def setUp(self):
        self.original_path, self.original_postgres = db.DB_PATH, db.USING_POSTGRES
        self.addCleanup(self.restore_database)
        fixture_path = Path(os.environ['ARETI_BALANCE_UAT_ROOT']) / 'report_fixture.py'
        spec = importlib.util.spec_from_file_location('stabilisation_private_fixture', fixture_path)
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        fixture.create()

    def restore_database(self):
        db.DB_PATH, db.USING_POSTGRES = self.original_path, self.original_postgres

    def execute(self, sql, args=()):
        with sqlite3.connect(db.DB_PATH) as connection:
            connection.execute(sql, args)

    def links(self):
        with closing(sqlite3.connect(db.DB_PATH)) as connection:
            connection.execute('PRAGMA query_only=ON')
            return context.report_links(connection)

    def frozen(self):
        with closing(sqlite3.connect(db.DB_PATH)) as connection:
            return '\n'.join(connection.iterdump())

    def test_former_and_current_setup_id_preserve_exact_verified_identity(self):
        before = self.frozen()
        self.assertEqual(self.links(), [(968, 'EUR')])
        self.assertEqual(self.frozen(), before)
        self.execute('UPDATE account_list SET id=1185 WHERE id=968')
        before = self.frozen()
        self.assertEqual(self.links(), [(1185, 'EUR')])
        self.assertEqual(self.links(), [(1185, 'EUR')])
        self.assertEqual(self.frozen(), before)

    def test_identity_ambiguity_and_wrong_setup_rejected(self):
        self.execute('INSERT INTO account_list(id,account_name,bank,account_number,currency) '
                     'SELECT 1185,account_name,bank,account_number,currency FROM account_list WHERE id=968')
        self.assertEqual(self.links(), [])
        self.execute('DELETE FROM account_list WHERE id=1185')
        for field, value in (('account_name', 'Other'), ('bank', 'Other'),
                             ('account_number', 'Other'), ('currency', 'USD')):
            with self.subTest(field=field):
                with closing(sqlite3.connect(db.DB_PATH)) as connection:
                    original = connection.execute('SELECT '+field+' FROM account_list WHERE id=968').fetchone()[0]
                self.execute('UPDATE account_list SET '+field+'=? WHERE id=968', (value,))
                self.assertEqual(self.links(), [])
                self.execute('UPDATE account_list SET '+field+'=? WHERE id=968', (original,))
        self.assertEqual(self.links(), [(968, 'EUR')])

    def test_second_currency_outside_original_source_is_rejected(self):
        with sqlite3.connect(db.DB_PATH) as connection:
            connection.execute('INSERT INTO classified_transactions(id,statement_hash,account_name,bank,account_number,'
                               'currency,txn_date,amount,split_parent_id) VALUES(900009,?,?,?,?,?,?,?,NULL)',
                               ('another-source', 'B-Projects Limited', 'Revolut', context.NUMBER,
                                'USD', '2026-11-15', '-1'))
        self.assertEqual(self.links(), [])

    def test_source_summary_movement_split_history_and_mixed_currency_fail_closed(self):
        cases = [
            ('UPDATE statement_balances SET closing_balance=? WHERE statement_hash=?', ('998.23', context.SOURCE_HASH)),
            ('UPDATE classified_transactions SET amount=? WHERE statement_hash=?', ('0', context.SOURCE_HASH)),
            ('UPDATE classified_transactions SET split_parent_id=? WHERE statement_hash=?', (123, context.SOURCE_HASH)),
            ('UPDATE statement_imports SET transaction_count=? WHERE statement_hash=?', (9, context.SOURCE_HASH)),
            ('UPDATE statement_balances SET currency=? WHERE statement_hash=?', ('USD', context.SOURCE_HASH)),
            ('UPDATE classified_transactions SET currency=? WHERE statement_hash=?', ('USD', context.SOURCE_HASH)),
            ('UPDATE statement_balances SET statement_hash=? WHERE statement_hash=?', ('changed-source', context.SOURCE_HASH)),
        ]
        for sql, args in cases:
            with self.subTest(sql=sql), closing(sqlite3.connect(db.DB_PATH)) as connection:
                connection.execute('BEGIN')
                connection.execute(sql, args)
                self.assertEqual(context.report_links(connection), [])
                connection.rollback()
        self.assertEqual(self.links(), [(968, 'EUR')])

    def test_current_identity_latest_november_import_readonly_no_older_substitution(self):
        self.execute('UPDATE account_list SET id=1185 WHERE id=968')
        with sqlite3.connect(db.DB_PATH) as connection:
            number = connection.execute('SELECT account_number FROM account_list WHERE id=1185').fetchone()[0]
            connection.execute('INSERT INTO statement_imports(id,statement_hash,statement_name,imported_at,transaction_count) '
                               'VALUES(900001,?,?,?,?)',
                               ('november-proof-fixture', 'november.pdf', '2026-12-03T15:18:41+00:00', 4))
            connection.execute('INSERT INTO statement_balances(id,statement_hash,account_name,bank,account_number,currency,'
                               'period_start,period_end,opening_balance,money_in,money_out,closing_balance,source,imported_at) '
                               'VALUES(900001,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                               ('november-proof-fixture', 'B-Projects Limited', 'Revolut', number, 'EUR',
                                '2026-11-01', '2026-11-30', '737.14', '0', '68.89', '668.25',
                                'English Revolut Business validated summary', '2026-12-03T15:18:41+00:00'))
            for index, amount in enumerate(('-20', '-20', '-20', '-8.89')):
                connection.execute('INSERT INTO classified_transactions(id,statement_hash,account_name,bank,account_number,'
                                   'currency,txn_date,amount,split_parent_id) VALUES(?,?,?,?,?,?,?,?,NULL)',
                                   (900001+index, 'november-proof-fixture', 'B-Projects Limited', 'Revolut', number,
                                    'EUR', '2026-11-15', amount))
        before = self.frozen()
        original_connection = db.get_connection
        def readonly():
            connection = original_connection()
            connection.execute('PRAGMA query_only=ON')
            return connection
        with patch.object(db, 'get_connection', side_effect=readonly):
            rows, _, _ = report.snapshot(db)
        self.assertEqual(self.frozen(), before)
        row = next(row for row in rows if row['Account number'] == number)
        self.assertEqual((row['Status'], row['Currency'], row['Statement end date']),
                         ('IMPORTED', 'EUR', '2026-11-30'))
        self.assertEqual(row['Closing balance'], Decimal('668.25'))
        self.assertEqual(row['Opening balance'] - row['Debits / money out'], row['Closing balance'])
        self.assertIn('2026-12-03', row['Transaction Import Date'])
        # An actually committed transaction import without its balance is
        # incomplete, never absent and never replaced with September's balance.
        self.execute('DELETE FROM statement_balances WHERE id=900001')
        before = self.frozen()
        with patch.object(db, 'get_connection', side_effect=readonly):
            rows, _, _ = report.snapshot(db)
        row = next(row for row in rows if row['Account number'] == number)
        self.assertEqual(row['Status'], 'INCOMPLETE')
        self.assertIsNone(row['Closing balance'])
        self.assertIn('2026-12-03', row['Transaction Import Date'])
        self.assertEqual(self.frozen(), before)

    def test_characterisation_original_link_and_all_report_rows_read_only(self):
        before=self.frozen()
        self.assertEqual(self.links(),[(968,'EUR')])
        rows,_,_=report.snapshot(db)
        account=next(r for r in rows if ''.join(r['Account number'].split())==context.NUMBER)
        self.assertEqual((account['Status'],account['Currency']),('IMPORTED','EUR'))
        self.assertEqual(account['Closing balance'],Decimal('997.23'))
        self.assertEqual(self.frozen(),before)


    def test_existing_snapshot_all_account_missing_import_audit(self):
        import re,json
        normalize=lambda v:re.sub(r'[^A-Z0-9]','',str(v or '').upper())
        self.execute('UPDATE account_list SET id=1185 WHERE id=968')
        before=self.frozen();rows,_,_=report.snapshot(db)
        findings=[]
        with closing(sqlite3.connect(db.DB_PATH)) as c:
            hashes={r[0] for r in c.execute('SELECT statement_hash FROM statement_imports')}
            identities=[r for table in ('classified_transactions','statement_balances')
                        for r in c.execute('SELECT bank,account_number,statement_hash FROM '+table)]
        for row in rows:
            if row['Status']=='NO IMPORT' and any(normalize(b)==normalize(row['Bank']) and
               normalize(n)==normalize(row['Account number']) and h in hashes for b,n,h in identities):
                findings.append(row['Account number'])
        print('EM03 dated private snapshot other NO IMPORT with history:',json.dumps(findings))
        self.assertEqual(findings,[])
        self.assertEqual(before,self.frozen())


if __name__=='__main__':unittest.main(verbosity=2)
