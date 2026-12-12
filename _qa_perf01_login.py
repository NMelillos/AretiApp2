"""PERF-01 read-loading contract; all data is isolated and synthetic."""
import ast
from contextlib import closing
import os
from pathlib import Path
import re
import secrets
import subprocess
import unittest
from unittest.mock import patch
import db
import streamlit as st
from streamlit.testing.v1 import AppTest
from _qa_post_import_message import CompletionTests

BASE='fa6736a4cb083e498b8116029bab55ce2e027934'
def baseline(name):return subprocess.check_output(['git','show',BASE+':'+name]).decode('utf-8')
def oracle(name):
    tree=ast.parse(baseline('db.py'))
    fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name)
    fn.name='original_'+name
    scope=dict(vars(db));exec(compile(ast.fix_missing_locations(ast.Module(body=[fn],type_ignores=[])),'preserved-perf-baseline','exec'),scope)
    return scope[fn.name]
def header(app):
    html=''.join(item.value for item in app.markdown)
    return {key.lower():int(value) for key,value in re.findall(r'metric-label">([^<]+)</div>.*?metric-value">(\d+)</div>',html)}

class Isolated(unittest.TestCase):
    def setUp(self):
        self.fixture=CompletionTests();self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
    def render(self,app=None):
        app=self.fixture.app() if app is None else app;app.run();self.assertFalse(app.exception);return app

class Characterisation(Isolated):
    def test_existing_counter_predicates_and_hidden_split_states(self):
        with closing(db.get_connection()) as c:
            rows=[('pending',0,None,None),('reviewed',1,None,None),('excluded',1,None,None),('pending',0,'split',None),('reviewed',1,'split',1)]
            c.executemany('INSERT INTO classified_transactions(row_hash,status,reviewed,split_group_id,split_parent_id) VALUES(?,?,?,?,?)',[(str(i),*row) for i,row in enumerate(rows)])
            c.commit()
        before=self.fixture.snapshot()
        for hidden in ('','1','2,5'):
            with patch.dict(os.environ,{'HIDDEN_TRANSACTION_IDS':hidden}):self.assertEqual(db.get_dashboard_counts(),oracle('get_dashboard_counts')())
        self.assertEqual(self.fixture.snapshot(),before)

    def test_real_manual_hash_login_and_summary_without_database_queries(self):
        import auth
        password=secrets.token_urlsafe(24);salt=secrets.token_hex(12)
        env=dict(LOGIN_USERNAME='george_admin',LOGIN_PASSWORD='',LOGIN_PASSWORD_HASH=auth._hash_password(password,salt),LOGIN_PASSWORD_SALT=salt)
        before=self.fixture.snapshot()
        with patch.dict(os.environ,env):
            app=AppTest.from_file('app.py',default_timeout=45);app.query_params['page']='Statement Summary';app.run()
            app.text_input(key='login_username').set_value('george_admin')
            app.text_input(key='login_password').set_value(password)
            with patch.object(db,'get_connection',side_effect=AssertionError('Summary must not query DB')):app.button[0].click().run()
        self.assertFalse(app.exception);self.assertEqual(app.title[0].value,'Statement Summary')
        self.assertEqual(self.fixture.snapshot(),before)

    def test_initialisation_schema_matches_original_on_fresh_existing_and_upgrade(self):
        original=oracle('init_db')
        base=Path(os.environ['TEMP'])
        files=[base/'perf-schema-original.sqlite',base/'perf-schema-current.sqlite']
        def schema(path):
            with closing(db.get_connection()) as c:return c.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
        for action in ('fresh','existing','missing_column'):
            found=[]
            for path,initialise in zip(files,[original,db.init_db]):
                with patch.object(db,'DB_PATH',str(path)):
                    if action=='missing_column':
                        with closing(db.get_connection()) as c:c.execute('ALTER TABLE report_group_settings DROP COLUMN ai_prompt');c.commit()
                    initialise();found.append(schema(path))
            self.assertEqual(found[0],found[1],action)

    def test_protected_source_and_auth_identical_to_baseline(self):
        for name in ('auth.py','parsing.py','classification.py','financial_conversion.py','reporting.py','statement_summary.py','statement_summary_page.py','render.yaml','requirements.txt'):
            expected={'render.yaml': 'ccd961b8f9751964d8c31b4ba1189acdb7aa502d0f5e611b4b0c6c02e2502487', 'requirements.txt': '8e342e161e95cf2ef1cef686b29317c39854c793d32ccbb10e641d20b2d9f557'}
            actual=Path(name).read_bytes().replace(b'\r\n',b'\n')
            if name in expected:
                import hashlib
                self.assertEqual(hashlib.sha256(actual).hexdigest(),expected[name])
            else:
                self.assertTrue(actual.decode('utf-8')==baseline(name).replace('\r\n','\n'),'Protected source changed: '+name)

class LoadingTargets(Isolated):
    def test_only_the_three_pinned_loading_functions_changed(self):
        from _qa_perf01_source_contract import app_without_perf_header,db_without_perf_reads
        self.assertEqual(app_without_perf_header(),baseline('app.py').replace('\r\n','\n'))
        self.assertEqual(db_without_perf_reads(),baseline('db.py').replace('\r\n','\n'))

    def test_existing_schema_reads_each_table_once_and_preserves_every_ddl(self):
        with patch.object(db,'_table_columns',wraps=db._table_columns) as columns:
            db.init_db()
        names=[call.args[1] for call in columns.call_args_list]
        self.assertEqual(len(names),len(set(names)))
        self.assertEqual(set(names),{'statement_imports','classified_transactions','transaction_memory','category_list','report_group_settings'})

    def test_seven_counts_one_read_statement_and_no_dataframe_on_import(self):
        real=db.get_connection;statements=[]
        class Cursor:
            def __init__(self,c):self.c=c
            def __getattr__(self,n):return getattr(self.c,n)
            def execute(self,q,*args):statements.append(q);return self.c.execute(q,*args)
        class Connection:
            def __init__(self,c):self.c=c
            def __getattr__(self,n):return getattr(self.c,n)
            def cursor(self):return Cursor(self.c.cursor())
        with patch.object(db,'get_connection',side_effect=lambda:Connection(real())):actual=db.get_dashboard_counts()
        self.assertEqual(actual,oracle('get_dashboard_counts')())
        self.assertEqual(len(statements),1);self.assertTrue(statements[0].lstrip().upper().startswith('SELECT'))
        with patch.object(db,'get_pending_transactions',side_effect=AssertionError('Import must not load pending rows')):app=self.render()
        self.assertEqual(header(app),actual)

    def test_pending_header_and_page_share_one_fresh_population(self):
        app=self.fixture.app();app.query_params['page']='Pending Review'
        with patch.object(db,'get_pending_transactions',wraps=db.get_pending_transactions) as reader:self.render(app)
        self.assertEqual(reader.call_count,1)
        self.assertEqual(header(app)['pending'],len(db.get_pending_transactions()))

    def test_header_fresh_after_actual_import_then_review_without_waiting_ttl(self):
        app=self.fixture.app();self.fixture.run_app(app)
        self.fixture.import_file(app)
        app.run();self.assertFalse(app.exception)
        self.assertEqual(header(app),db.get_dashboard_counts())
        pending=db.get_pending_transactions();self.assertEqual(len(pending),2)
        pending['category']='Synthetic';pending['subcategory']='General';pending['reviewed']=True
        db.save_reviewed_rows(pending)
        app.run();self.assertFalse(app.exception)
        self.assertEqual(header(app),db.get_dashboard_counts())
        self.assertEqual(header(app)['pending'],0);self.assertEqual(header(app)['reviewed'],2)

    def test_header_fresh_after_setup_edit_even_without_any_cache_invalidation(self):
        app=self.render();before=header(app)
        db.add_category('Second synthetic','General','Synthetic')
        app.run();self.assertFalse(app.exception)
        self.assertEqual(header(app)['categories'],before['categories']+1)
        self.assertEqual(header(app),db.get_dashboard_counts())

    def test_summary_still_does_not_import_pdf_or_ocr_on_empty_first_page(self):
        tree=ast.parse(Path('statement_summary.py').read_text())
        top=[n for n in tree.body if isinstance(n,(ast.Import,ast.ImportFrom))]
        self.assertFalse(any('pdf' in ast.dump(n).lower() or 'ocr' in ast.dump(n).lower() for n in top))

if __name__=='__main__':unittest.main(verbosity=2)
