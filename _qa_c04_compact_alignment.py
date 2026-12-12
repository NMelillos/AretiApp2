"""C-04 compact label and reserved AI track alignment, no report calculations."""
import ast,hashlib,re,subprocess,unittest
from pathlib import Path
import analytical_layout as layout
from _qa_c02_income_label_width import surface,INCOME
from _qa_em09_ai_control import Surface
FULL_STYLE_HASHES={'executive_group': 'd01a4f43bc054e98e7822696b652484513d27d912d39eec31f46a539fea78f05', 'executive_income_charity': '718fa8ee0cb47a0735b3e545e979bffe681ba0e3bdfbe8388a1adb1b14d3eccb', 'third_group': 'b7eebea867a43bfe528b642e9c161b4cd0f8c0be5cac553fe13a218def604cb9', 'third_income_charity': '3694d6407729ccf05c65a321ae0146a273f699e9328e1aa0e916f4d8a4e45270'}
PROTECTED={'app.py': '93f0a96a827df0284ad80fc3060a754a0248db563fba41a9c32e68ad8cb7b119', 'db.py': '78634d30394ed3832f608af72edbee15e1bebe5623cc8f6e85a4d99a20cfea18', 'reporting.py': 'a7dbada58b9494d2da417c5b6a00ab0be8a28dab4676016b7851a256ea312f22', 'auth.py': 'd606ef456dfff0db4f76c52ab71fcbb708c800806b6eafe482fa35873a4f1e84', 'statement_summary.py': 'e460d17939bd621f6d40eb0b4d986e892e767dd72f4101b54766cfe9e246cc32'}
def templates(out):return [re.search(r'grid-template-columns: ([^;]+);',s)[1] for s in out.styles if 'grid-template-columns:' in s]

class Characterisation(unittest.TestCase):
    def test_analytical_on_css_byte_identical_for_both_report_sections(self):
        for key,digest in FULL_STYLE_HASHES.items():
            ai=key.endswith('_group')
            self.assertEqual(hashlib.sha256('\n'.join(surface(key,ai,True).styles).encode()).hexdigest(),digest)

    def test_report_values_labels_callbacks_auth_and_loading_unchanged(self):
        for name,digest in PROTECTED.items():self.assertEqual(hashlib.sha256(Path(name).read_bytes().replace(b'\r\n',b'\n')).hexdigest(),digest,name)

    def test_all_layout_code_except_three_scoped_presentation_assignments_unchanged(self):
        old=ast.parse(subprocess.check_output(['git','show','d8f1661:analytical_layout.py']).decode())
        new=ast.parse(Path('analytical_layout.py').read_text(encoding='utf-8'))
        def masked(tree):
            found=[]
            function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='columns')
            for n in ast.walk(function):
                if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name) and n.targets[0].id in {'original_label','income_label'} and not isinstance(n.value,ast.Subscript):
                    found.append(n.targets[0].id);n.value=ast.Constant('C04-scoped-presentation')
                elif isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Subscript) and isinstance(n.targets[0].slice,ast.Constant) and n.targets[0].slice.value=='ai_track':
                    found.append('ai_track');n.value=ast.Constant('C04-scoped-presentation')
            self.assertEqual(sorted(found),['ai_track','income_label','original_label'])
            return ast.dump(tree)
        self.assertEqual(masked(new),masked(old))

class CompactAlignment(unittest.TestCase):
    def test_compact_group_and_income_have_identical_numeric_tracks_and_ai_reserve(self):
        for prefix in ('executive','third'):
            group=surface(prefix+'_group',True,False);income=surface(prefix+'_income_charity',False,False)
            self.assertEqual(templates(group),templates(income))
            self.assertEqual(group.weights,income.weights)
            self.assertIn('minmax(2.5rem,','\n'.join(income.styles))
            self.assertIn('max(0px, calc(2.5rem','\n'.join(income.styles))
            self.assertFalse(layout.active())

    def test_compact_income_top_level_labels_match_reporting_groups_and_children_stay_scoped(self):
        for key in ('executive_income_charity','third_income_charity'):
            css='\n'.join(surface(key,False,False).styles)
            blocks=re.findall(r'([^{}]+)\{([^{}]*)\}',css)
            selector,body=next((selectors,body) for selectors,body in blocks if '[class*="st-key-executive_group_"]' in selectors and 'width: calc(2 *' in body)
            self.assertIn(INCOME,selector);self.assertIn('.st-key-analytical_report_'+key,selector)
            self.assertIn('width: calc(1.5 *',css);self.assertIn('overflow-x: auto',css)
            self.assertIn('max-width: 1120px',css)
            external=Surface();layout.columns(external,[1,2,3]);self.assertEqual(external.styles,[])

if __name__=='__main__':unittest.main(verbosity=2)
