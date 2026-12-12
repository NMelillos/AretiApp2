"""AUTH-01 security and browser-session protocol tests; secrets never printed."""
import base64,contextlib,hashlib,hmac,importlib,io,json,os,secrets,unittest
from unittest.mock import patch
import auth
from _qa_auth01_support import FakeStreamlit,Stop,Rerun,credentials

class PersistentLoginTests(unittest.TestCase):
    def setUp(self):
        self.configuration=credentials();self.env=self.configuration.__enter__()
        self.addCleanup(self.configuration.__exit__,None,None,None)
    def mod(self):return importlib.import_module('persistent_login')
    def gate(self,fake,scope):
        with patch.object(auth,'st',fake):
            (auth.require_login if scope=='main' else auth.require_third_report_login)()
    def allowed(self,scope):
        return auth._username_matches if scope=='main' else lambda u:auth._specific_username_matches(u,os.environ.get('THIRD_REPORT_USERNAME',''))
    def username(self,scope):return self.env['LOGIN_USERNAME' if scope=='main' else 'THIRD_REPORT_USERNAME']
    def token(self,scope='main',now=1700000000):return self.mod().create_token(self.username(scope),scope,auth.DEFAULT_PASSWORD_SALT,now=now)
    def valid(self,token,scope='main',now=1700000000):return self.mod().validate_token(token,scope,auth.DEFAULT_PASSWORD_SALT,self.allowed(scope),now=now)
    def login(self,scope='main',jar=None):
        fake=FakeStreamlit(jar);fake.submitted=True
        prefix='login' if scope=='main' else 'third_report'
        fake.session_state[prefix+'_username']=self.username(scope)
        fake.session_state[prefix+'_password']=self.env['LOGIN_PASSWORD' if scope=='main' else 'THIRD_REPORT_PASSWORD']
        with self.assertRaises(Rerun):self.gate(fake,scope)
        fake.submitted=False
        if fake.session_state.get('_areti_'+scope+'_cookie_action'):
            with self.assertRaises(Stop):self.gate(fake,scope)
        return fake

    def test_successful_main_login_restores_a_fresh_session(self):
        first=self.login('main');fresh=FakeStreamlit(first.jar)
        try:self.gate(fresh,'main')
        except Stop:pass
        self.assertTrue(fresh.session_state.get('authenticated',False),'A successful login did not survive a fresh session')

    def test_successful_third_login_restores_a_fresh_session(self):
        first=self.login('third');fresh=FakeStreamlit(first.jar)
        self.gate(fresh,'third')
        self.assertTrue(fresh.session_state.get('third_report_authenticated',False))

    def test_valid_claims_are_server_verified_and_exactly_twelve_hours(self):
        token=self.token();claims=self.valid(token)
        self.assertTrue(claims is not None,'Valid token rejected')
        self.assertTrue(claims['username']==self.username('main') and claims['scope']=='main')
        self.assertTrue(claims['exp']-claims['iat']==43200)
        self.assertTrue(self.valid(token,now=1700000000+43199) is not None)

    def test_tampered_signature_payload_and_malformed_tokens_fail_closed(self):
        token=self.token();left,right=token.split('.')
        changed=(right[:-1]+('A' if right[-1]!='A' else 'B'))
        bad=[left+'.'+changed,('A' if left[0]!='A' else 'B')+left[1:]+'.'+right,
             '',None,True,{},'x'*4096,token+'.extra',left+'=.'+right]
        for candidate in bad:self.assertTrue(self.valid(candidate) is None,'Invalid token accepted')

    def test_expired_future_and_non_absolute_signed_claims_fail_closed(self):
        token=self.token();self.assertTrue(self.valid(token,now=1700000000+43200) is None)
        self.assertTrue(self.valid(token,now=1699999999) is None)
        claims=self.valid(token)
        for field,value in (('exp',claims['exp']+1),('iat',True),('version',True),('username','Other user')):
            changed=dict(claims);changed[field]=value
            encoded=base64.urlsafe_b64encode(json.dumps(changed,sort_keys=True,separators=(',',':')).encode()).decode().rstrip('=')
            key=self.mod()._derive_key('main',auth.DEFAULT_PASSWORD_SALT)
            signature=base64.urlsafe_b64encode(hmac.new(key,b'areti-session-v1.'+encoded.encode(),hashlib.sha256).digest()).decode().rstrip('=')
            self.assertTrue(self.valid(encoded+'.'+signature) is None,'Invalid signed claim accepted')

    def test_wrong_scope_rejected_even_when_configured_credentials_are_identical(self):
        with patch.dict(os.environ,{'THIRD_REPORT_USERNAME':self.env['LOGIN_USERNAME'],'THIRD_REPORT_PASSWORD':self.env['LOGIN_PASSWORD'],'THIRD_REPORT_PASSWORD_SALT':self.env['LOGIN_PASSWORD_SALT']}):
            main=self.token();third=self.mod().create_token(self.env['LOGIN_USERNAME'],'third',auth.DEFAULT_PASSWORD_SALT,now=1700000000)
            self.assertTrue(self.valid(main,'third') is None)
            self.assertTrue(self.valid(third,'main') is None)

    def test_main_and_third_cookies_and_flags_never_grant_the_other_scope(self):
        for scope,other in (('main','third'),('third','main')):
            first=self.login(scope);fresh=FakeStreamlit(first.jar)
            self.gate(fresh,scope)
            with self.assertRaises(Stop):self.gate(fresh,other)
            spec=self.mod().SCOPES
            self.assertTrue(fresh.session_state.get(spec[scope]['flag'],False))
            self.assertFalse(fresh.session_state.get(spec[other]['flag'],False))
            forged=FakeStreamlit({spec[other]['cookie']:first.jar[spec[scope]['cookie']]})
            with self.assertRaises(Stop):self.gate(forged,other)
            self.assertFalse(forged.session_state.get(spec[other]['flag'],False))

    def test_logout_clears_its_cookie_and_blocks_stale_initial_cookie_restore(self):
        for scope in ('main','third'):
            jar={};self.login('main',jar);self.login('third',jar)
            fake=FakeStreamlit(jar);self.gate(fake,scope)
            spec=self.mod().SCOPES;other='third' if scope=='main' else 'main'
            with patch.object(auth,'st',fake):
                (auth.sign_out if scope=='main' else auth.sign_out_third_report)()
            self.assertFalse(fake.session_state.get(spec[scope]['flag'],False))
            with self.assertRaises(Stop):self.gate(fake,scope)
            self.assertTrue(spec[scope]['cookie'] not in jar,'Signed-out cookie retained')
            self.assertTrue(spec[other]['cookie'] in jar,'Other scope was signed out')
            fresh=FakeStreamlit(jar)
            with self.assertRaises(Stop):self.gate(fresh,scope)
            self.gate(fresh,other)
            self.assertTrue(fresh.session_state.get(spec[other]['flag'],False))

    def test_password_hash_salt_or_username_change_invalidates_existing_tokens(self):
        token=self.token()
        for name,value in [('LOGIN_PASSWORD',secrets.token_urlsafe(24)),('LOGIN_PASSWORD_HASH','1'*64),('LOGIN_PASSWORD_SALT','changed-test-salt'),('LOGIN_USERNAME','Changed test user')]:
            with patch.dict(os.environ,{name:value}):self.assertTrue(self.valid(token) is None,'Rotated configuration accepted old token')

    def test_scope_password_rotation_does_not_invalidate_the_other_scope(self):
        main=self.token();third=self.token('third')
        with patch.dict(os.environ,{'LOGIN_PASSWORD':secrets.token_urlsafe(24)}):
            self.assertTrue(self.valid(main) is None)
            self.assertTrue(self.valid(third,'third') is not None)
        with patch.dict(os.environ,{'THIRD_REPORT_PASSWORD':secrets.token_urlsafe(24)}):
            self.assertTrue(self.valid(third,'third') is None)
            self.assertTrue(self.valid(main) is not None)

    def test_existing_active_session_revalidates_expiry_and_configuration(self):
        fake=self.login();fresh=FakeStreamlit(fake.jar);self.gate(fresh,'main')
        token=fresh.session_state[self.mod().SCOPES['main']['token']]
        claims=self.mod().validate_token(token,'main',auth.DEFAULT_PASSWORD_SALT,self.allowed('main'))
        with patch('persistent_login.time.time',return_value=claims['exp']):
            with self.assertRaises(Stop):self.gate(fresh,'main')
            self.assertFalse(fresh.session_state.get('authenticated',False))
        fresh=FakeStreamlit(fake.jar)
        with patch.dict(os.environ,{'LOGIN_PASSWORD':secrets.token_urlsafe(24)}):
            with self.assertRaises(Stop):self.gate(fresh,'main')
            self.assertFalse(fresh.session_state.get('authenticated',False))

    def test_restore_never_slides_expiry_and_module_restart_uses_the_same_key(self):
        token=self.token();before=self.valid(token)
        importlib.reload(self.mod())
        after=self.valid(token,now=1700000100)
        self.assertTrue(after is not None and before['iat']==after['iat'] and before['exp']==after['exp'])
        first=self.login();fresh=FakeStreamlit(first.jar);self.gate(fresh,'main')
        cookie_headers=len(fresh.cookie_attributes)
        fresh.query_params['page']='Reports';self.gate(fresh,'main')
        self.assertTrue(len(fresh.cookie_attributes)==cookie_headers,'A normal rerun renewed its cookie')

    def test_cookie_flags_and_remaining_max_age_match_absolute_expiry(self):
        with patch('persistent_login.time.time',return_value=1700000000):
            fake=FakeStreamlit();fake.submitted=True
            fake.session_state.update(login_username=self.env['LOGIN_USERNAME'],login_password=self.env['LOGIN_PASSWORD'])
            with self.assertRaises(Rerun):self.gate(fake,'main')
        fake.submitted=False
        with patch('persistent_login.time.time',return_value=1700000017),self.assertRaises(Stop):self.gate(fake,'main')
        attributes=fake.cookie_attributes[-1]
        self.assertTrue(attributes.get('secure') is True and attributes.get('samesite')=='Strict' and attributes.get('path')=='/')
        self.assertTrue(attributes.get('max-age')==str(43200-17) and 'domain' not in attributes)
        self.assertTrue('httponly' not in attributes)

    def test_missing_secret_bare_flags_and_unreadable_cookie_context_fail_closed(self):
        with patch.dict(os.environ,{'LOGIN_PASSWORD':'','LOGIN_PASSWORD_HASH':''}):
            with self.assertRaises(ValueError):self.token()
        for scope in ('main','third'):
            fake=FakeStreamlit();fake.session_state[self.mod().SCOPES[scope]['flag']]=True
            with self.assertRaises(Stop):self.gate(fake,scope)
            self.assertFalse(fake.session_state.get(self.mod().SCOPES[scope]['flag'],False))
        fake=FakeStreamlit();fake.context=None
        with self.assertRaises(Stop):self.gate(fake,'main')

    def test_cookie_operations_and_guard_never_put_sensitive_values_in_urls_visible_text_or_logs(self):
        sink=io.StringIO()
        with contextlib.redirect_stdout(sink),contextlib.redirect_stderr(sink):
            first=self.login();tokens=list(first.jar.values());fresh=FakeStreamlit(first.jar)
            query=dict(fresh.query_params);self.gate(fresh,'main')
            with patch.object(auth,'st',fresh):auth.sign_out()
            with self.assertRaises(Stop):self.gate(fresh,'main')
        sensitive=[self.env['LOGIN_PASSWORD'],self.env['THIRD_REPORT_PASSWORD']]+tokens
        text=sink.getvalue()+' '.join(first.messages+fresh.messages)+json.dumps(fresh.query_params)
        self.assertFalse(any(value and value in text for value in sensitive),'Sensitive value exposed')
        self.assertTrue(query==fresh.query_params,'Authentication changed query parameters')
        self.assertTrue(all('console.' not in script for script in first.scripts+fresh.scripts))
        self.assertTrue(all('location.href' not in script and 'location.search' not in script for script in first.scripts+fresh.scripts))

    def test_mutable_display_identity_cannot_override_signed_authenticated_identity(self):
        first=self.login();fresh=FakeStreamlit(first.jar);self.gate(fresh,'main')
        fresh.session_state['login_user']='Unauthenticated replacement'
        self.gate(fresh,'main')
        self.assertTrue(fresh.session_state.get('login_user')==self.env['LOGIN_USERNAME'],'Mutable state overrode signed identity')

    def test_invalid_credentials_do_not_issue_cookie_or_authenticated_authority(self):
        fake=FakeStreamlit();fake.submitted=True;fake.session_state.update(login_username=self.env['LOGIN_USERNAME'],login_password='not-the-configured-value')
        with self.assertRaises(Stop):self.gate(fake,'main')
        self.assertFalse(fake.jar or fake.session_state.get('authenticated',False))
        self.assertFalse(any('const cookie =' in script for script in fake.scripts))

if __name__=='__main__':unittest.main(verbosity=2)
