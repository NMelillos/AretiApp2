"""Scope-isolated, absolute-expiry browser sign-in. No password checks or storage writes."""
import base64
from email.utils import formatdate
import hashlib
import hmac
import json
import os
import re
import time

LIFETIME=12*60*60
SCOPES={
    'main':dict(prefix='LOGIN',cookie='__Host-areti_main_login',flag='authenticated',user='login_user',token='_areti_main_token',pending='_areti_main_cookie_action'),
    'third':dict(prefix='THIRD_REPORT',cookie='__Host-areti_third_login',flag='third_report_authenticated',user='third_report_user',token='_areti_third_token',pending='_areti_third_cookie_action'),
}

def _derive_key(scope,default_salt):
    if scope not in SCOPES:raise ValueError('Unknown authentication scope')
    prefix=SCOPES[scope]['prefix']
    password=os.getenv(prefix+'_PASSWORD','')
    password_hash=os.getenv(prefix+'_PASSWORD_HASH','')
    salt=os.getenv(prefix+'_PASSWORD_SALT',default_salt)
    if not password and not re.fullmatch(r'[0-9a-fA-F]{64}',password_hash):return None
    # Public source-code fallback constants never become signing keys. Every
    # configured credential input participates, so rotation invalidates old MACs.
    material=json.dumps([os.getenv(prefix+'_USERNAME',''),password,password_hash,salt],ensure_ascii=True,separators=(',',':')).encode()
    return hashlib.pbkdf2_hmac('sha256',material,('Areti browser sign-in v1|'+scope+'|'+salt).encode('utf-8'),120000)

def _encode(data):return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')

def create_token(username,scope,default_salt,now=None):
    key=_derive_key(scope,default_salt)
    username=str(username).strip()
    if key is None or not username or len(username)>256:raise ValueError('Persistent sign-in is unavailable')
    issued=int(time.time() if now is None else now)
    if issued<0:raise ValueError('Invalid authentication time')
    claims=dict(version=1,username=username,scope=scope,iat=issued,exp=issued+LIFETIME)
    payload=_encode(json.dumps(claims,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode())
    signature=_encode(hmac.new(key,b'areti-session-v1.'+payload.encode('ascii'),hashlib.sha256).digest())
    return payload+'.'+signature

def validate_token(token,scope,default_salt,username_allowed,now=None):
    try:
        if not isinstance(token,str) or len(token)>2048 or not re.fullmatch(r'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}',token):return None
        key=_derive_key(scope,default_salt)
        if key is None:return None
        payload,signature=token.split('.')
        expected=_encode(hmac.new(key,b'areti-session-v1.'+payload.encode('ascii'),hashlib.sha256).digest())
        if not hmac.compare_digest(signature,expected):return None
        decoded=base64.b64decode(payload+'='*(-len(payload)%4),altchars=b'-_',validate=True)
        claims=json.loads(decoded)
        if not isinstance(claims,dict) or set(claims)!={'version','username','scope','iat','exp'}:return None
        if _encode(json.dumps(claims,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode())!=payload:return None
        if type(claims['version']) is not int or claims['version']!=1 or claims['scope']!=scope:return None
        if type(claims['iat']) is not int or type(claims['exp']) is not int:return None
        current=int(time.time() if now is None else now)
        if claims['iat']<0 or claims['iat']>current or claims['exp']-claims['iat']!=LIFETIME or current>=claims['exp']:return None
        user=claims['username']
        if not isinstance(user,str) or not user or len(user)>256 or user!=user.strip() or not username_allowed(user):return None
        return claims
    except (ValueError,TypeError,KeyError,UnicodeError,OverflowError,AttributeError):
        return None

def _clear_authority(st,scope):
    spec=SCOPES[scope]
    for key in ('flag','user','token'):st.session_state.pop(spec[key],None)

def _html(st,body):
    try:st.html(body,unsafe_allow_javascript=True)
    except Exception:
        st.error('Browser sign-in is unavailable. Reload and try again.')
        st.stop()

def _cookie_operation(st,scope,token=None,expires=0):
    spec=SCOPES[scope];name=spec['cookie'];deleting=token is None
    remaining=0 if deleting else max(0,expires-int(time.time()))
    header=name+'='+('' if deleting else token)+'; Secure; SameSite=Strict; Path=/; Max-Age='+str(remaining)+'; Expires='+formatdate(0 if deleting else expires,usegmt=True)
    # Only an issued/verified URL-safe token reaches this non-rendered script.
    # No credential material is sent to JavaScript. JS cannot set HttpOnly.
    body='<span id="areti-cookie-status">Completing secure sign-in or sign-out...</span><script>\n(()=>{\nconst cookie = '+json.dumps(header)+';\nconst name = '+json.dumps(name)+';\nconst deleting = '+str(deleting).lower()+';\ntry {\n document.cookie=cookie;\n const parts=document.cookie.split(";").map(p=>p.trim());\n const done=deleting ? !parts.some(p=>p.startsWith(name+"=")) : parts.includes(cookie.split(";")[0]);\n if(done){\n  if(deleting && window.BroadcastChannel){const c=new BroadcastChannel('+json.dumps('areti-auth-'+scope)+');c.postMessage("logout");c.close();}\n  window.location.reload();\n } else {document.getElementById("areti-cookie-status").textContent="Your browser could not store the sign-in cookie. Enable first-party cookies and reload.";}\n} catch (_) {document.getElementById("areti-cookie-status").textContent="Browser sign-in is unavailable. Reload and try again.";}\n})();\n</script>'
    _html(st,body)
    st.stop()  # Never trust a stale initial cookie while its write/delete is pending.

def _browser_guard(st,scope,expires):
    remaining=max(0,expires-int(time.time()))
    spec=SCOPES[scope]
    body='<script>\n(()=>{\nconst name='+json.dumps(spec['cookie'])+';\nconst slot='+json.dumps('__aretiAuthGuard_'+scope)+';\nconst old=window[slot];\nif(old){clearTimeout(old.timer);clearInterval(old.poll);if(old.channel)old.channel.close();window.removeEventListener("focus",old.check);window.removeEventListener("pageshow",old.check);}\nconst check=()=>{if(!document.cookie.split(";").some(p=>p.trim().startsWith(name+"=")))window.location.reload();};\nconst channel=window.BroadcastChannel ? new BroadcastChannel('+json.dumps('areti-auth-'+scope)+') : null;\nif(channel)channel.onmessage=e=>{if(e.data==="logout")window.location.reload();};\nwindow[slot]={check,channel,timer:setTimeout(()=>window.location.reload(),'+str(remaining*1000)+'),poll:setInterval(check,1000)};\nwindow.addEventListener("focus",check);window.addEventListener("pageshow",check);check();\n})();\n</script>'
    _html(st,body)

def begin_sign_in(st,scope,username,default_salt):
    try:token=create_token(username,scope,default_salt)
    except (ValueError,TypeError,UnicodeError):
        _clear_authority(st,scope)
        st.error('Persistent sign-in is unavailable. Contact the administrator.')
        st.stop()
        return
    st.session_state[SCOPES[scope]['pending']]=dict(action='set',token=token)

def forget_session(st,scope):
    _clear_authority(st,scope)
    st.session_state[SCOPES[scope]['pending']]=dict(action='clear')

def restore_session(st,scope,default_salt,username_allowed):
    spec=SCOPES[scope]
    pending=st.session_state.get(spec['pending'])
    if pending:
        if isinstance(pending,dict) and pending.get('action')=='clear':
            _clear_authority(st,scope)
            _cookie_operation(st,scope)
            return False
        claims=validate_token(pending.get('token') if isinstance(pending,dict) else None,scope,default_salt,username_allowed)
        if isinstance(pending,dict) and pending.get('action')=='set' and claims:
            prefix='login' if scope=='main' else 'third_report'
            st.session_state.pop(prefix+'_password',None)
            _cookie_operation(st,scope,pending['token'],claims['exp'])
            return False
        st.session_state.pop(spec['pending'],None)
        _clear_authority(st,scope)
        return False
    token=st.session_state.get(spec['token'])
    if not token:
        try:token=st.context.cookies.get(spec['cookie'],'')
        except Exception:token=''
    claims=validate_token(token,scope,default_salt,username_allowed)
    if not claims:
        _clear_authority(st,scope)
        return False
    st.session_state[spec['token']]=token
    st.session_state[spec['flag']]=True
    st.session_state[spec['user']]=claims['username']
    _browser_guard(st,scope,claims['exp'])
    return True
