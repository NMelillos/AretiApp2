"""December source contracts. Private originals are supplied outside the repository."""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
import copy, json, os, unittest
import pandas as pd
import pdfplumber
import db, parsing, classification
import sapphire_balance_metadata as sapphire
from cnb_import import parse_cnb, CNBParseError
from import_history import commit_statement
from _qa_post_import_message import CompletionTests

ROOT=Path(os.environ['ARETI_DECEMBER_SOURCE_ROOT'])
SAPPHIRE=ROOT/'2026.12.03 9A800D2B-E91E-4EC1-8C03-9910A03551DA-list.pdf'
CASES={
 '0206104569.pdf':('129036281',4,'3287.17','10612.34','10536.50','3363.01'),
 '0206104622.pdf':('129036486',7,'23154.04','18500','40661.85','992.19'),
 '0206104634.pdf':('129013494',7,'38223.73','117733','19134','136822.73'),
}

def pages(path):
 with pdfplumber.open(path) as p:return [v.extract_text() or '' for v in p.pages],p.metadata

class SourceTests(unittest.TestCase):
 def test_three_originals_eighteen_rows_exact_reconciliation(self):
  total=0
  for name,(number,count,*values) in CASES.items():
   with self.subTest(source=name):
    frame=parsing.parse_pdf(BytesIO((ROOT/name).read_bytes()));b=frame.attrs['statement_balance']
    self.assertEqual(len(frame),count);total+=len(frame)
    self.assertEqual(b['account_number'],number)
    self.assertEqual(tuple(b[k] for k in ('opening_balance','money_in','money_out','closing_balance')),tuple(map(D,values)))
    self.assertEqual(b['opening_balance']+b['money_in']-b['money_out'],b['closing_balance'])
    self.assertEqual((b['period_start'],b['period_end']),('2026-10-31','2026-11-30'))
    if name=='0206104569.pdf':self.assertEqual(sum(abs(D(str(a)))==D('10000') for a in frame.Amount),2)
    if name=='0206104622.pdf':self.assertIn('WOKING WAY LLC',frame.Description.iloc[-1])
  self.assertEqual(total,18)

 def test_cnb_other_debit_validation_and_continuation_account(self):
  original,metadata=pages(ROOT/'0206104622.pdf')
  for old,new in [('Other debits (1)','Other debits (2)'),('WAY LLC 2,000.00','WAY LLC 2,000.01'),('Date Description Reference Debits','Date Description Reference Credits'),('November 30, 2026 Account #: 129036486','November 30, 2026 Account #: 129036487')]:
   with self.subTest(edit=old),self.assertRaises(CNBParseError):
    parse_cnb([p.replace(old,new) for p in original],metadata)

 def test_cnb_cross_year_unique_transaction_dates(self):
  from _qa_cnb_import import TEXT
  text=TEXT.replace('August 31, 2026','January 31, 2027').replace('July 31, 2026','December 19, 2026').replace('7/31/2026','12/19/2026').replace('8/31/2026','1/31/2027')
  text=text.replace('8-20','12-20').replace('8-21','1-21').replace('8-28','1-28')
  f=parse_cnb([text],{})
  self.assertEqual(list(f.Date),['2026-12-20','2027-01-21','2027-01-28'])
  with self.assertRaises(CNBParseError):parse_cnb([text.replace('1-21','2-21')],{})
  with self.assertRaises(CNBParseError):parse_cnb([text.replace('December 19, 2026','December 19, 2025').replace('12/19/2026','12/19/2025')],{})

 def test_sapphire_exact_financials_five_transactions_and_interest_metadata(self):
  raw=SAPPHIRE.read_bytes();f=parsing.parse_pdf(BytesIO(raw));b=f.attrs['statement_balance']
  self.assertEqual(b,parsing.extract_statement_balance(BytesIO(raw),SAPPHIRE.name))
  self.assertEqual(len(f),5)
  self.assertEqual(tuple(b[k] for k in ('opening_balance','source_purchases','source_activity_out','source_interest','money_out','closing_balance')),tuple(map(D,['527.69','339.97','368.97','16.90','385.87','913.56'])))
  self.assertEqual(sum(map(lambda a:D(str(a)),f.Amount)),D('-368.97'))
  self.assertFalse(f.Description.str.contains('INTEREST',case=False).any())
  self.assertEqual(-b['opening_balance']-b['money_out'],-b['closing_balance'])
  self.assertEqual(b['account_number'],'4147203840286146')

 def test_sapphire_invalid_summary_never_generic_fallback(self):
  original,_=pages(SAPPHIRE)
  from types import SimpleNamespace
  for old,new in [('Fees Charged +$29.00','Fees Charged +$28.00'),('B`alance Transfers $0.00','Unproved Transfers $0.00'),('included in your New Balance: $913.56','included in your New Balance: $913.57')]:
   fake=__import__('unittest.mock',fromlist=['MagicMock']).MagicMock()
   fake.__enter__.return_value.pages=[SimpleNamespace(extract_text=lambda t=p.replace(old,new):t) for p in original]
   with self.subTest(edit=old),patch.object(parsing.pdfplumber,'open',return_value=fake),patch.object(parsing,'_parse_generic_pdf_text',side_effect=AssertionError('Generic fallback used')):
    with self.assertRaises(sapphire.SapphireSourceError):parsing.parse_pdf(BytesIO(b'synthetic corrupt source'))

 def test_sapphire_unexpected_reader_error_fails_closed(self):
  with patch.object(parsing,'_parse_credit_card_pdf_text',side_effect=RuntimeError('injected reader error')),patch.object(parsing,'_parse_generic_pdf_text',side_effect=AssertionError('Generic fallback used')):
   with self.assertRaises(sapphire.SapphireSourceError):parsing.parse_pdf(BytesIO(SAPPHIRE.read_bytes()))

class MemoryTests(unittest.TestCase):
 def test_approved_private_batch_context_conflicts_and_preservation(self):
  data=json.loads((ROOT/'memory-readonly.json').read_text(encoding='utf-8'))
  memory=pd.DataFrame(data['memory']);taxonomy=pd.DataFrame(data['taxonomy'])
  memory.attrs['approved_contexts']=json.loads((ROOT/'memory-contexts-readonly.json').read_text(encoding='utf-8'))
  frame=pd.DataFrame(data['november']).rename(columns={'txn_date':'Date','amount':'Amount','original_description':'Description'})
  before=frame.copy();frozen=memory.copy()
  from classification_evidence import exact_evidence_index,exact_evidence
  clean=memory.copy();clean.attrs={};index=exact_evidence_index(clean,memory.attrs['approved_contexts'])
  result=classification.classify_transactions(frame,memory,taxonomy)
  eligible=conflicts=0
  for i,row in frame.iterrows():
   expected,ambiguous=exact_evidence(row,index)
   if expected:
    eligible+=1
    self.assertEqual((result.iloc[i].suggested_category,result.iloc[i].suggested_subcategory),(expected['category'],expected['subcategory'] or ''))
   if ambiguous:
    conflicts+=1;self.assertEqual(result.iloc[i].match_type,'new');self.assertEqual(result.iloc[i].confidence,0)
  self.assertGreaterEqual(eligible,217);self.assertGreater(conflicts,0)
  pd.testing.assert_frame_equal(frame,before);pd.testing.assert_frame_equal(memory,frozen)

 def test_exact_case_whitespace_conflict_and_direction(self):
  memory=pd.DataFrame([dict(id=1,normalized_description='KNOWN SERVICE',category='Personal',subcategory='Fee'),dict(id=2,normalized_description='KNOWN SERVICE',category='Business',subcategory='Fee')])
  context=dict(account_name='Company',bank='Example',account_number='123',currency='USD',direction=-1)
  memory.attrs['approved_contexts']=[dict(context,id=2)]
  taxonomy=pd.DataFrame([('Personal','Fee'),('Business','Fee'),('UNIDENTIFIED EXPENSES','')],columns=['category','subcategory'])
  f=pd.DataFrame([dict(context,Description='Known service',normalized_description=' known   service ',Amount=-12),dict(context,Description='Known service',normalized_description='KNOWN SERVICE',Amount=12)])
  f=f.drop(columns='direction')
  result=classification.classify_transactions(f,memory,taxonomy)
  self.assertEqual(result.iloc[0].suggested_category,'Business');self.assertEqual(result.iloc[1].match_type,'new')

class LifecycleTests(CompletionTests):
 def test_memory_learning_context_refresh_pending_and_manual_preservation(self):
  with closing(db.get_connection()) as c:
   c.cursor().execute("INSERT INTO category_list(category,subcategory) VALUES('Personal','Fee')")
   c.cursor().execute("INSERT INTO category_list(category,subcategory) VALUES('Business','Business fee')")
   c.cursor().execute("INSERT INTO category_list(category,subcategory) VALUES('UNIDENTIFIED EXPENSES','')")
   c.cursor().execute("INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES('Business owner','Test','0002','USD','USD/USD')");c.commit()
  for number,category,sub in [('0001','Personal','Fee'),('0002','Business','Business fee')]:
   account=next(a for a in db.get_accounts().to_dict('records') if a['account_number']==number)
   f=parsing.prepare_dataframe_from_tabular(pd.DataFrame([dict(Date='2026-11-01',Description='Known processing charge',Amount='-12')]))
   f=db.apply_account_and_rates(f,account)
   db.save_pending_transactions(f,'disposable.csv',sha256(number.encode()).hexdigest())
   pending=db.get_pending_transactions();pending=pending[pending.account_number.eq(number)].copy()
   pending['category']=category;pending['subcategory']=sub;pending['reviewed']=True
   db.save_reviewed_rows(pending[['id','category','subcategory','reviewed']])
  frozen=self.snapshot();memory=db.get_memory()
  self.assertEqual(len(memory.attrs['approved_contexts']),2)
  taxonomy=db.get_categories(include_subcategories=True)
  classified=classification.classify_transactions(f,memory,taxonomy)
  self.assertEqual(classified.iloc[0].suggested_category,'Business')
  self.assertEqual(self.snapshot(),frozen)
  classified['Date']='2026-11-02'
  db.save_pending_transactions(classified,'new.csv',sha256(b'new').hexdigest())
  pending=db.get_pending_transactions()
  self.assertEqual(len(pending),1);self.assertEqual(pending.iloc[0]['category'],'Business')
  self.assertFalse(bool(pending.iloc[0].reviewed))
  fresh=classification.classify_transactions(f,db.get_memory(),taxonomy)
  self.assertEqual(fresh.iloc[0].suggested_category,'Business')
  self.assertEqual(len(db.get_saved_transactions()),2)

 def seed_source(self,name):
  path=SAPPHIRE if name=='sapphire' else ROOT/name
  raw=path.read_bytes();frame=parsing.parse_pdf(BytesIO(raw));b=frame.attrs['statement_balance']
  a=dict(account_name='TIMUR BEKMAMBETOV' if name=='sapphire' else 'Synthetic CNB owner',bank=b['bank'],account_number=b['account_number'],currency='USD',rate_type='USD/USD')
  with closing(db.get_connection()) as c:
   c.cursor().execute('INSERT INTO account_list(account_name,bank,account_number,currency,rate_type) VALUES(?,?,?,?,?)',tuple(a.values()));c.commit()
  return frame,b,a,sha256(raw).hexdigest(),path

 def test_exact_cnb_and_sapphire_atomic_duplicate_and_report(self):
  import latest_import_balances as report
  for name in (*CASES,'sapphire'):
   frame,b,a,digest,path=self.seed_source(name)
   mapped=db.apply_account_and_rates(frame,a);before=self.snapshot()
   with patch.object(db,'save_statement_balance',side_effect=RuntimeError('injected balance failure')):
    with self.assertRaises(RuntimeError):commit_statement(db,mapped,path.name,digest,b,a)
   self.assertEqual(self.snapshot(),before)
   result=commit_statement(db,mapped,path.name,digest,b,a);self.assertEqual(result[0],len(frame))
   saved=self.snapshot();self.assertTrue(commit_statement(db,mapped,path.name,digest,b,a)[1]);self.assertEqual(self.snapshot(),saved)
   if name=='sapphire':
    row=next(r for r in report.snapshot(db)[0] if r['Account number']==a['account_number'])
    self.assertEqual(tuple(row[k] for k in ('Opening balance','Credits / money in','Debits / money out','Closing balance')),tuple(map(D,['-527.69','0','-385.87','-913.56'])))

 def test_sapphire_unresolved_mapping_and_setup_race_blocked(self):
  frame,b,a,digest,path=self.seed_source('sapphire')
  before=self.snapshot()
  with self.assertRaises(sapphire.SapphireSourceError):db.apply_account_and_rates(frame,dict(a,account_number='4147202716389513'))
  self.assertEqual(self.snapshot(),before)
  mapped=db.apply_account_and_rates(frame,a)
  with closing(db.get_connection()) as c:
   c.cursor().execute('UPDATE account_list SET account_number=? WHERE account_number=?',('different',a['account_number']));c.commit()
  frozen=self.snapshot()
  with self.assertRaises(sapphire.SapphireSourceError):commit_statement(db,mapped,path.name,digest,b,a)
  self.assertEqual(self.snapshot(),frozen)

 def test_real_import_page_sapphire_source_preview_readonly(self):
  frame,b,a,digest,path=self.seed_source('sapphire');self.file=BytesIO(path.read_bytes());self.file.name=path.name
  before=self.snapshot();app=self.run_app(self.app())
  self.assertFalse(app.error,[e.value for e in app.error])
  visible=' '.join(e.value for e in app.markdown)
  self.assertIn('913.56',visible);self.assertIn('385.87',visible);self.assertIn('-527.69',visible)
  self.assertEqual(self.snapshot(),before)

 def test_three_cnb_actual_import_previews_readonly(self):
  for name in CASES:
   with self.subTest(source=name):
    frame,b,a,digest,path=self.seed_source(name);self.file=BytesIO(path.read_bytes());self.file.name=name
    before=self.snapshot();app=self.run_app(self.app())
    self.assertFalse(app.error,[e.value for e in app.error])
    self.assertTrue(any(f'Prepared {len(frame)} transactions' in e.value for e in app.success))
    self.assertEqual(self.snapshot(),before)

if __name__=='__main__':
 suite=unittest.TestSuite()
 for cls in (SourceTests,MemoryTests,LifecycleTests):
  suite.addTests(cls(n) for n in cls.__dict__ if n.startswith('test_'))
 result=unittest.TextTestRunner(verbosity=2).run(suite)
 raise SystemExit(not result.wasSuccessful())
