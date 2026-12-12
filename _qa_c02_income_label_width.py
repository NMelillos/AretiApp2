"""C-02 top-level Income/Charity label width; no report values/callback edits."""
from hashlib import sha256
from pathlib import Path
import re,unittest
import analytical_layout as layout
from _qa_em09_ai_control import Surface

INCOME='[class*="st-key-executive_income_charity_"]:not([class*="st-key-executive_income_charity_category_"]):not([class*="st-key-executive_income_charity_subcategory_"])'
PROTECTED={'app.py': '67d9b0bfe9c6c4e1e8c57738252f056788919ba092497b0460094ea6f89a88f7', 'reporting.py': 'a7dbada58b9494d2da417c5b6a00ab0be8a28dab4676016b7851a256ea312f22', 'balance_report_sections.py': '4cf831ad502e5510bfd0e5d069ead3da97fbf49f8062f37fc56e377517109a70'}

def surface(key,ai,full=True):
    out=Surface()
    widths=([1.95,1,.85,1]+[1]*12+[1.25,.95,1.25,1.25,.95,1.15]) if full else [1.55,1,.95,1.25,.95,1.15]
    def draw(**kwargs):
        layout.columns(out,widths,ai=ai,full=full)
        layout.columns(out,[1.5]+widths[1:],ai=False,full=full)
    layout.render(out,draw,{'level':'group' if ai else 'income_charity','selection_key':key})
    return out

class IncomeLabelTests(unittest.TestCase):
    def test_characterisation_monetary_tracks_ai_reserve_and_reduced_scope(self):
        group=surface('executive_group',True)
        income=surface('executive_income_charity',False)
        templates=lambda out:[re.search(r'grid-template-columns: ([^;]+);',s)[1] for s in out.styles if 'grid-template-columns:' in s]
        self.assertEqual(templates(group),templates(income))
        self.assertEqual(group.weights,income.weights)
        self.assertIn('minmax(2.5rem,','\n'.join(group.styles))
        self.assertIn('minmax(2.5rem,','\n'.join(income.styles))
        self.assertNotIn(INCOME,'\n'.join(surface('executive_income_charity',False,False).styles))
        self.assertFalse(layout.active())

    def test_characterisation_app_calculations_labels_and_both_report_routes_unchanged(self):
        for name,digest in PROTECTED.items():
            self.assertEqual(sha256((__import__('_qa_perf01_source_contract').app_without_perf_header().encode('utf-8') if name=='app.py' else Path(name).read_bytes().replace(b'\r\n',b'\n'))).hexdigest(),digest)
        app=Path('app.py').read_text(encoding='utf-8')
        import ast
        tree=ast.parse(app)
        for function_name in ('render_executive_report','render_third_link_report'):
            function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==function_name)
            self.assertTrue(any(isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='_render_income_charity_section' for n in ast.walk(function)))

    def test_top_level_income_labels_share_reporting_group_width_without_widening_children(self):
        for key in ('executive_income_charity','third_income_charity'):
            css='\n'.join(surface(key,False).styles)
            blocks=re.findall(r'([^{}]+)\{([^{}]*)\}',css)
            group_block=next((selectors,body) for selectors,body in blocks if '[class*="st-key-executive_group_"]' in selectors and 'width: calc(2 *' in body)
            self.assertIn(INCOME,group_block[0])
            self.assertIn('.st-key-analytical_report_'+key,group_block[0])
            self.assertIn('width: calc(1.5 *',css)
            self.assertIn('[class*="st-key-executive_income_charity_subcategory_"]',css)
            self.assertIn('min-width: 2.5rem',css)

if __name__=='__main__': unittest.main(verbosity=2)
