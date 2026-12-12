"""AUTH-01 current login/logout characterisation and immutable password policy."""
import ast,hashlib,os,unittest
from pathlib import Path
from unittest.mock import patch
import auth
from _qa_auth01_support import FakeStreamlit,Stop,Rerun,credentials

POLICY_NAMES=['_candidate_is_retired', '_hash_password', '_password_candidates', '_password_matches', '_specific_username_matches', '_username_matches', 'credentials_are_valid', 'credentials_are_valid_for_env', 'get_login_user', 'get_third_report_user']
POLICY_FINGERPRINT='6b8cd0182d478895f7d3e0436b3425950406a57813d1078cbf47ef52784ead5f'
PROTECTED_FILES={'app.py': '67d9b0bfe9c6c4e1e8c57738252f056788919ba092497b0460094ea6f89a88f7', 'db.py': 'e6e403b90c6317ef2df7ef0d6eb38a082da45e8003a4f86ea695188d809ca626', 'reporting.py': 'a7dbada58b9494d2da417c5b6a00ab0be8a28dab4676016b7851a256ea312f22', 'parsing.py': 'd136820048f92753be8b9fa7bec2e94a114897647d4058b977ef57f2d564daee', 'classification.py': '76d1d6c6e6ebe0354840162bdc4f32253c9ca71e65f4c8e411990f1423111be0', 'financial_conversion.py': '2b5855e034871f68ccd4709257928d22a78e6ce057ed5c81ee9380be9f84b0b6', 'render.yaml': 'ccd961b8f9751964d8c31b4ba1189acdb7aa502d0f5e611b4b0c6c02e2502487', 'requirements.txt': '8e342e161e95cf2ef1cef686b29317c39854c793d32ccbb10e641d20b2d9f557'}

class LoginCharacterisationTests(unittest.TestCase):
    def test_main_success_failure_and_scope_isolation(self):
        with credentials() as env:
            fake=FakeStreamlit();fake.submitted=True
            fake.session_state.update(login_username=env['LOGIN_USERNAME'],login_password=env['LOGIN_PASSWORD'])
            with patch.object(auth,'st',fake),self.assertRaises(Rerun):auth.require_login()
            self.assertTrue(fake.session_state.get('authenticated'))
            self.assertFalse(fake.session_state.get('third_report_authenticated',False))
            bad=FakeStreamlit();bad.submitted=True
            bad.session_state.update(login_username=env['LOGIN_USERNAME'],login_password='not-the-configured-value')
            with patch.object(auth,'st',bad),self.assertRaises(Stop):auth.require_login()
            self.assertFalse(bad.session_state.get('authenticated',False))
            self.assertTrue(any('Invalid username or password' in m for m in bad.messages))

    def test_third_success_failure_and_scope_isolation(self):
        with credentials() as env:
            fake=FakeStreamlit();fake.submitted=True
            fake.session_state.update(third_report_username=env['THIRD_REPORT_USERNAME'],third_report_password=env['THIRD_REPORT_PASSWORD'])
            with patch.object(auth,'st',fake),self.assertRaises(Rerun):auth.require_third_report_login()
            self.assertTrue(fake.session_state.get('third_report_authenticated'))
            self.assertFalse(fake.session_state.get('authenticated',False))
            bad=FakeStreamlit();bad.submitted=True
            bad.session_state.update(third_report_username=env['THIRD_REPORT_USERNAME'],third_report_password='not-the-configured-value')
            with patch.object(auth,'st',bad),self.assertRaises(Stop):auth.require_third_report_login()
            self.assertFalse(bad.session_state.get('third_report_authenticated',False))

    def test_logout_clears_only_its_existing_scope_and_widget_credentials(self):
        for third in (False,True):
            fake=FakeStreamlit();fake.session_state.update(authenticated=True,login_user='main',login_username='main',login_password='synthetic',third_report_authenticated=True,third_report_user='third',third_report_username='third',third_report_password='synthetic')
            with patch.object(auth,'st',fake):
                (auth.sign_out_third_report if third else auth.sign_out)()
            keys=('third_report_authenticated','third_report_user','third_report_username','third_report_password') if third else ('authenticated','login_user','login_username','login_password')
            self.assertTrue(all(k not in fake.session_state for k in keys))
            self.assertTrue(fake.session_state.get('authenticated' if third else 'third_report_authenticated'))

    def test_plain_hash_and_retired_candidate_checks_preserved(self):
        with credentials() as env:
            self.assertTrue(auth.credentials_are_valid(env['LOGIN_USERNAME'],env['LOGIN_PASSWORD']))
            with patch.object(auth,'_candidate_is_retired',return_value=True):
                self.assertFalse(auth.credentials_are_valid(env['LOGIN_USERNAME'],env['LOGIN_PASSWORD']))
            digest=auth._hash_password(env['LOGIN_PASSWORD'],env['LOGIN_PASSWORD_SALT'])
            with patch.dict(os.environ,{'LOGIN_PASSWORD':'','LOGIN_PASSWORD_HASH':digest}):
                self.assertTrue(auth.credentials_are_valid(env['LOGIN_USERNAME'],env['LOGIN_PASSWORD']))
                self.assertFalse(auth.credentials_are_valid(env['LOGIN_USERNAME'],'not-the-configured-value'))

    def test_password_policy_constants_and_all_non_auth_product_files_unchanged(self):
        tree=ast.parse(Path('auth.py').read_text(encoding='utf-8'))
        nodes=[n for n in tree.body if isinstance(n,(ast.Assign,ast.AnnAssign)) or isinstance(n,ast.FunctionDef) and n.name in POLICY_NAMES]
        actual=hashlib.sha256(ast.dump(ast.Module(body=nodes,type_ignores=[])).encode()).hexdigest()
        self.assertTrue(actual==POLICY_FINGERPRINT,'Existing password policy or constants changed')
        for name,digest in PROTECTED_FILES.items():
            self.assertTrue(hashlib.sha256(Path(name).read_bytes().replace(b'\r\n',b'\n')).hexdigest()==digest,'Non-auth product file changed: '+name)

if __name__=='__main__':unittest.main(verbosity=2)
