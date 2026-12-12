"""Read-only retrospective memory measurement; no matching implementation edits."""
from decimal import Decimal
from pathlib import Path
import json,os,unittest
from unittest.mock import patch
import pandas as pd
import classification
from classification_evidence import exact_evidence_index,exact_evidence

class MemoryMeasurementTests(unittest.TestCase):
    def data(self):
        root=Path(os.environ['ARETI_DECEMBER_SOURCE_ROOT'])
        data=json.loads((root/'memory-readonly.json').read_text(encoding='utf-8-sig'))
        memory=pd.DataFrame(data['memory'])
        memory.attrs['approved_contexts']=json.loads((root/'memory-contexts-readonly.json').read_text(encoding='utf-8-sig'))
        frame=pd.DataFrame(data['november']).rename(columns={'txn_date':'Date','amount':'Amount','original_description':'Description'})
        frame['Amount']=frame.Amount.map(lambda v:Decimal(str(v)))
        return frame,memory,pd.DataFrame(data['taxonomy'])

    def test_measure_reviewed_known_fee_and_salary_cohorts(self):
        frame,memory,taxonomy=self.data();original=frame.copy(deep=True);frozen=memory.copy(deep=True)
        indexes=exact_evidence_index(memory,memory.attrs['approved_contexts'])
        fresh=frame.copy(deep=True);fresh['normalized_description']='';fresh['beneficiary']='';fresh['transaction_type']=''
        with patch.object(classification,'get_categories',side_effect=AssertionError('Database read forbidden')):
            predicted=classification.classify_transactions(fresh,memory,taxonomy)
        result={}
        for cohort,mask in [('bank_fee_category_proxy',frame.category.str.startswith('Interest, fees and charges')),
                            ('salary',frame.category.str.contains('salar',case=False,regex=False))]:
            selected=frame[mask & frame.reviewed.eq(1)]
            known=hits=conflicts=0;miss_ids=[]
            for i,row in selected.iterrows():
                expected,ambiguous=exact_evidence(row,indexes)
                if ambiguous:conflicts+=1
                if expected:
                    known+=1;actual=predicted.loc[i]
                    hit=(actual.suggested_category,actual.suggested_subcategory)==(expected['category'],expected['subcategory'] or '')
                    hits+=int(hit)
                    if not hit:miss_ids.append(int(row['id']))
            result[cohort]=dict(reviewed_rows=len(selected),known_unambiguous=known,hits=hits,conflicts=conflicts,
                                rate_percent=100*hits/known if known else None,miss_ids=miss_ids)
        print('EM07 BASELINE REPLAY:',json.dumps(result,sort_keys=True),flush=True)
        target=Path(os.environ['ARETI_ISOLATION_ROOT'])/'memory-cohorts.json';target.write_text(json.dumps(result,indent=2))
        pd.testing.assert_frame_equal(frame,original);pd.testing.assert_frame_equal(memory,frozen)
        for key,metric in result.items():
            self.assertGreater(metric['known_unambiguous'],0,key+' cohort missing')
            self.assertEqual(metric['hits'],metric['known_unambiguous'],key+' known matches missed')

    def test_reviewed_split_and_memory_decisions_remain_unchanged(self):
        frame,memory,taxonomy=self.data();frame=frame.iloc[:3].copy()
        frame['reviewed']=1;frame['status']='SPLIT';frame['split_parent_id']=123
        original=frame.copy(deep=True);frozen=memory.copy(deep=True)
        with patch.object(classification,'get_categories',side_effect=AssertionError('Database read forbidden')):
            result=classification.classify_transactions(frame,memory,taxonomy)
        pd.testing.assert_frame_equal(frame,original)
        pd.testing.assert_frame_equal(result[original.columns],original)
        pd.testing.assert_frame_equal(memory,frozen)

if __name__=='__main__':unittest.main(verbosity=2)
