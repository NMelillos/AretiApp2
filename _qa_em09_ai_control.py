"""EM-09 scoped AI control sizing; no reporting values or callbacks."""
from contextlib import nullcontext
import re,unittest
import analytical_layout as layout

class Surface:
    def __init__(self):self.styles=[];self.weights=[]
    def container(self,**kwargs):return nullcontext()
    def markdown(self,text,**kwargs):self.styles.append(text)
    def columns(self,widths):self.weights.append(tuple(widths));return widths

class AIControlTests(unittest.TestCase):
    widths=[1.95,1,.85,1]+[1]*12+[1.25,.95,1.25,1.25,.95,1.15]
    modes=[(True,[1.95,1,.85,1]+[1]*12+[1.25,.95,1.25,1.25,.95,1.15]),
           (False,[1.55,1,.95,1.25,.95,1.15])]
    def render(self,ai=False,full=True,widths=None):
        surface=Surface();widths=widths or self.widths
        def draw(**kwargs):
            layout.columns(surface,widths,ai=ai,full=full)
            layout.columns(surface,[1.5]+widths[1:],ai=False,full=full)
        layout.render(surface,draw,{'level':'group','selection_key':'em09'})
        return surface

    def test_characterisation_weights_monetary_tracks_scope_and_cleanup(self):
        for full,widths in self.modes:
            with self.subTest(full=full):
                surface=self.render(False,full,widths)
                self.assertEqual(surface.weights,[tuple(widths),tuple([1.5]+widths[1:])])
                tracks=' '.join(layout.column_expressions(widths)[1:])
                self.assertTrue(all(tracks in css for css in surface.styles if 'grid-template-columns:' in css))
                self.assertFalse(layout.active())
                surface=Surface();layout.columns(surface,widths)
                self.assertEqual(surface.weights,[tuple(widths)]);self.assertEqual(surface.styles,[])

    def test_ai_minimum_and_nowrap_are_scoped_with_matching_parent_clearance(self):
        for full,widths in self.modes:
            with self.subTest(full=full):
                surface=self.render(True,full,widths);css='\n'.join(surface.styles)
                self.assertIn('[class*="st-key-executive_ai_"] button',css)
                self.assertIn('white-space: nowrap',css)
                self.assertIn('min-width: 2.5rem',css)
                self.assertIn('minmax(2.5rem,',css)
                self.assertIn('max(0px, calc(2.5rem',css)
                templates=[re.search(r'grid-template-columns: ([^;]+);',s)[1] for s in surface.styles if 'grid-template-columns:' in s]
                self.assertEqual(templates[0],templates[1])
                self.assertNotIn('font-size',css);self.assertNotIn('line-height',css)

if __name__=='__main__':unittest.main(verbosity=2)
