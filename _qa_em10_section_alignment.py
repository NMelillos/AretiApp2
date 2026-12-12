"""EM-10 common Analytical grid; exact nonlayout app AST remains protected."""
import ast,re,subprocess,unittest
from pathlib import Path
import analytical_layout as layout
from _qa_em09_ai_control import Surface

class SectionAlignmentTests(unittest.TestCase):
    def width(self,full,ai):
        tree=ast.parse(Path('app.py').read_text(encoding='utf-8'))
        function=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_render_executive_click_rows')
        assignment=next(n for n in ast.walk(function) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='first_col_width' for t in n.targets))
        return eval(compile(ast.Expression(assignment.value),'first-column-layout','eval'),{'show_all_months':full,'ai_prompts':{} if ai else None})

    def surface(self,full,ai,level,months):
        first=self.width(full,ai)
        widths=([first,1,.85,1]+[1]*months+[1.25,.95,1.25,1.25,.95,1.15]) if full else [first,1,.95,1.25,.95,1.15]
        surface=Surface()
        def draw(**kwargs):
            layout.columns(surface,widths,ai=ai,full=full)
            layout.columns(surface,[1.5]+widths[1:],ai=False,full=full)
        layout.render(surface,draw,{'level':level})
        templates=[re.search(r'grid-template-columns: ([^;]+);',s)[1] for s in surface.styles if 'grid-template-columns:' in s]
        return surface,templates

    def test_characterisation_reduced_modes_and_outside_scope_unchanged(self):
        for ai in (False,True):
            self.assertEqual(self.width(False,ai),1.55)
            surface,templates=self.surface(False,ai,'group',1)
            self.assertEqual(templates[0],templates[1])
            self.assertEqual(surface.weights[0][0],1.55)
            self.assertFalse(layout.active())
        surface=Surface();layout.columns(surface,[1,2,3])
        self.assertEqual(surface.weights,[(1,2,3)]);self.assertEqual(surface.styles,[])

    def test_common_all_month_grid_reserves_empty_ai_space_in_every_section(self):
        self.assertEqual(self.width(True,True),self.width(True,False))
        for months in (1,12):
            templates=[]
            for ai,level in ((True,'group'),(False,'income_charity_category'),(False,'category')):
                surface,current=self.surface(True,ai,level,months)
                self.assertEqual(current[0],current[1]);templates.append(current[0])
                self.assertIn('minmax(2.5rem,','\n'.join(surface.styles))
            self.assertEqual(len(set(templates)),1)

    def test_every_app_number_label_callback_and_signature_outside_width_is_unchanged(self):
        from hashlib import sha256
        from _qa_perf01_source_contract import app_without_perf_header
        after=ast.parse(app_without_perf_header())
        function=next(n for n in after.body if isinstance(n,ast.FunctionDef) and n.name=='_render_executive_click_rows')
        assignments=[n for n in ast.walk(function) if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='first_col_width' for t in n.targets)]
        self.assertEqual(len(assignments),1);assignments[0].value=ast.Constant('authorised-layout-width')
        # Independently measured against parent823127b BEFORE this defect's code
        # change, with Git/working AST equality confirmed outside the child.
        self.assertEqual(sha256(ast.dump(after).encode()).hexdigest(),
                         '31364c8d0350ecb46981d0b8afac6500bec1fc60399a9bf9a3a15f292fcccf4f')
        self.assertEqual(sha256(Path('reporting.py').read_bytes().replace(b'\r\n',b'\n')).hexdigest(),
                         'a7dbada58b9494d2da417c5b6a00ab0be8a28dab4676016b7851a256ea312f22')

if __name__=='__main__':unittest.main(verbosity=2)
