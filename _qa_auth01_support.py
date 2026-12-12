"""Synthetic, isolated auth QA support. Never emits credential or token values."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
import json,os,re,secrets

class Stop(BaseException): pass
class Rerun(BaseException): pass

@contextmanager
def credentials():
    env={'LOGIN_USERNAME':'SyntheticMain','LOGIN_PASSWORD':secrets.token_urlsafe(24),
         'LOGIN_PASSWORD_HASH':'','LOGIN_PASSWORD_SALT':'synthetic-main-salt',
         'THIRD_REPORT_USERNAME':'SyntheticThird','THIRD_REPORT_PASSWORD':secrets.token_urlsafe(24),
         'THIRD_REPORT_PASSWORD_HASH':'','THIRD_REPORT_PASSWORD_SALT':'synthetic-third-salt'}
    with patch.dict(os.environ,env,clear=False): yield env

class FakeStreamlit:
    def __init__(self,jar=None):
        self.jar=jar if jar is not None else {}
        self.context=SimpleNamespace(cookies=dict(self.jar))
        self.session_state={};self.query_params={'page':'Import'}
        self.submitted=False;self.messages=[];self.scripts=[];self.cookie_attributes=[]
    def text_input(self,label,**kwargs):return self.session_state.get(kwargs['key'],'')
    def button(self,*args,**kwargs):return self.submitted
    def markdown(self,text,**kwargs):self.messages.append(str(text))
    def warning(self,text,**kwargs):self.messages.append(str(text))
    def error(self,text,**kwargs):self.messages.append(str(text))
    def html(self,text,**kwargs):
        self.scripts.append(text)
        match=re.search(r'const cookie = (.+?);\n',text)
        if match:
            header=json.loads(match[1]);parts=header.split(';')
            name,value=parts[0].split('=',1)
            attrs={p.strip().split('=',1)[0].lower():p.strip().split('=',1)[1] if '=' in p else True for p in parts[1:]}
            self.cookie_attributes.append(attrs)
            if attrs.get('max-age')=='0':self.jar.pop(name,None)
            else:self.jar[name]=value
    def stop(self):raise Stop()
    def rerun(self):raise Rerun()

@contextmanager
def authenticated_app(app,scope='main'):
    """Replace only legacy bare-flag fixtures with a password-verified test session."""
    if not os.environ.get('ARETI_ISOLATION_ROOT'):
        raise RuntimeError('Authenticated fixtures require the isolated QA runner')
    import auth,persistent_login
    overrides={} if scope=='main' else {'THIRD_REPORT_USERNAME':'Synthetic report operator',
        'THIRD_REPORT_PASSWORD':secrets.token_urlsafe(24),'THIRD_REPORT_PASSWORD_HASH':'','THIRD_REPORT_PASSWORD_SALT':'synthetic-third-salt'}
    with patch.dict(os.environ,overrides,clear=False):
        if scope=='main':
            username=os.environ['LOGIN_USERNAME']; password=os.environ['LOGIN_PASSWORD']
            valid=auth.credentials_are_valid(username,password)
        else:
            username=os.environ['THIRD_REPORT_USERNAME'];password=os.environ['THIRD_REPORT_PASSWORD']
            valid=auth.credentials_are_valid_for_env(username,password,'THIRD_REPORT_USERNAME','THIRD_REPORT_PASSWORD','THIRD_REPORT_PASSWORD_HASH','THIRD_REPORT_PASSWORD_SALT')
        if not valid:raise RuntimeError('Synthetic QA credential rejected')
        token=persistent_login.create_token(username,scope,auth.DEFAULT_PASSWORD_SALT)
        spec=persistent_login.SCOPES[scope]
        app.session_state[spec['token']]=token
        app.session_state[spec['flag']]=True
        app.session_state[spec['user']]=username
        yield app
