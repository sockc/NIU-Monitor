"""NIU Monitor 0.3.0-rc11c: owner-only, read-only cloud client and Telegram bot."""
import argparse
import contextlib
from collections import Counter, deque
import datetime as dt
import fcntl
import getpass
import hmac
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import logging
import math
import os
import re
import signal
import secrets
import socket
import ssl
import stat
from http.client import HTTPException
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

VERSION = '0.3.0-rc15.5-motodash-rc7.5.1'
ROOT = Path(os.environ.get('NIU_ROOT', Path(__file__).resolve().parent))
CFG = ROOT / 'config' / 'config.json'
DATA = ROOT / 'data'
DB = DATA / 'niu.db'
LOG = logging.getLogger('niu')
UA = 'manager/4.10.4 (android; IN2020 11);lang=zh-CN;clientIdentifier=Domestic;timezone=Asia/Shanghai;ostype=android'

class APIError(Exception):
    def __init__(self, kind, status=None):
        super().__init__(kind)
        self.kind, self.status = kind, status
        self.endpoint=None

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

OPENER = urllib.request.build_opener(NoRedirect())

TRANSPORT_ERRORS={'network_timeout','network_dns_error','network_connection_error','network_tls_error','response_json_error','network_or_json_error'}
TRANSIENT_READ_ERRORS={'network_timeout','network_dns_error','network_connection_error','response_json_error','network_or_json_error'}
def transport_error(ex):
    reason=ex.reason if isinstance(ex,urllib.error.URLError) else ex
    if isinstance(reason,(TimeoutError,socket.timeout)):return 'network_timeout'
    if isinstance(reason,socket.gaierror):return 'network_dns_error'
    if isinstance(reason,ssl.SSLError):return 'network_tls_error'
    return 'network_connection_error'

def http(url, method='GET', payload=None, headers=None, form=False, timeout=25):
    headers = dict(headers or {})
    body = None
    if payload is not None:
        body = (urllib.parse.urlencode(payload) if form else json.dumps(payload)).encode()
        headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as res:
            raw = res.read(2_000_001)
            if len(raw) > 2_000_000:
                raise APIError('response_too_large')
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise APIError('invalid_response')
            return value
    except urllib.error.HTTPError as ex:
        raise APIError('http_error', ex.code) from None
    except (json.JSONDecodeError,UnicodeError):
        raise APIError('response_json_error') from None
    except (OSError,HTTPException) as ex:
        raise APIError(transport_error(ex)) from None
    except ValueError:
        raise APIError('invalid_response') from None

def secure_dir(p):
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    if p.is_symlink() or p.stat().st_mode & 0o077:
        raise ValueError(f'目录权限不安全：{p.name}，请设置 chmod 700')

def validate_config(c):
    if not isinstance(c, dict) or set(c) != {'account','password','telegram_token','owner_ids','vehicle_index'}:
        raise ValueError('配置字段不正确')
    if not isinstance(c['account'], str) or not c['account'].strip() or not isinstance(c['password'], str) or not c['password']:
        raise ValueError('小牛账号或密码为空')
    if not isinstance(c['telegram_token'], str) or not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', c['telegram_token']):
        raise ValueError('Bot Token 格式不正确')
    if not isinstance(c['owner_ids'], list) or not c['owner_ids'] or any(type(x) is not int or x <= 0 for x in c['owner_ids']):
        raise ValueError('必须配置正整数 Telegram User ID 白名单')
    if type(c['vehicle_index']) is not int or c['vehicle_index'] < 0:
        raise ValueError('车辆序号无效')
    return c

def read_config():
    if CFG.is_symlink() or CFG.stat().st_mode & 0o077:
        raise ValueError('config.json 必须为普通私有文件（0600）')
    return validate_config(json.loads(CFG.read_text()))

def atomic_write(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data); out.flush(); os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

@contextlib.contextmanager
def exclusive():
    secure_dir(DATA)
    fd = os.open(DATA / 'instance.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: raise ValueError('服务正在运行，请先停止当前实例') from None
        yield
    finally: os.close(fd)

class Store:
    def __init__(self, path=None):
        self.conn = sqlite3.connect(path if path is not None else DB)
        self.after_commit=None
        self.conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.conn.commit()
    def get(self, key):
        row = self.conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else None
    def _committed(self,keys):
        if self.after_commit:
            try:self.after_commit(keys)
            except Exception:LOG.warning('Local display view update failed')
    def set(self, key, value):
        with self.conn:
            self.conn.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(value,ensure_ascii=False)))
        self._committed((key,))
    def set_many(self, pairs):
        pairs=list(pairs)
        with self.conn:
            self.conn.executemany('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',[(k,json.dumps(v,ensure_ascii=False)) for k,v in pairs])
        self._committed(tuple(k for k,_ in pairs))
    def close(self): self.conn.close()

class AuthCache:
    """Private same-server token cache. Deliberately excluded from migration backup."""
    def __init__(self,path,binding):self.path=Path(path);self.binding=binding
    def load(self):
        if not self.path.exists():return {}
        if self.path.is_symlink() or self.path.stat().st_mode & 0o077:raise APIError('unsafe_auth_cache_permissions')
        try:
            r=json.loads(self.path.read_text())
            return r if isinstance(r,dict) and r.get('binding')==self.binding else {}
        except (ValueError,OSError):return {}
    def save(self,token,expires_at,not_before,read_after=0,refresh_token=None,refresh_expires_at=None,expiry_source='legacy',refresh_result='unknown',last_refresh_at=None):
        atomic_write(self.path,json.dumps({'binding':self.binding,'token':token,'expires_at':expires_at,'not_before':not_before,'read_after':read_after,'refresh_token':refresh_token,'refresh_expires_at':refresh_expires_at,'expiry_source':expiry_source,'refresh_result':refresh_result,'last_refresh_at':last_refresh_at}).encode())

def local_auth_cache():
    # Bind token to the exact configuration revision; host and container see the same mounted file.
    st=CFG.stat()
    return AuthCache(DATA/'auth-cache.json',f'{st.st_mtime_ns}:{st.st_size}')

def login_error(r):
    msg=' '.join(str(r.get(k,'')) for k in ('message','desc','error','error_description')).lower()
    if any(r.get(k) in (20021,'20021') for k in ('status','code','errorCode')) or any(x in msg for x in ('频繁','稍后','次数','限流','too many','rate limit','frequent','try later')): kind='login_rate_limited'
    elif any(x in msg for x in ('验证码','captcha','verification code','图形验证','短信验证')):kind='login_verification_required'
    elif any(x in msg for x in ('密码错误','账号错误','账号不存在','incorrect password','invalid credentials','invalid_grant')):kind='login_credentials_rejected'
    elif any(x in msg for x in ('风险','风控','risk','blocked','forbidden')):kind='login_risk_restricted'
    else:kind='login_response_unrecognized'
    codes=[r.get(k) for k in ('status','code','errorCode')]
    return APIError(kind,next((x for x in codes if type(x) is int),None))

# The community NIU adapter uses expires_in (seconds). EVCC documents
# token_expires_in as Unix seconds. Never treat an unknown field as proof of validity.
MAX_ACCESS_SECONDS=30*86400
AUTO_REFRESH_MARGIN=86400
AUTO_REFRESH_MIN_INTERVAL=86400
EXPIRY_SOURCES={'legacy','expires_in','token_expires_in','both','fallback'}
REFRESH_RESULTS={'unknown','issued','missing','rotated','retained','failed_or_interrupted','review_required'}

def positive_int(v):
    if type(v) is int:return v if v>0 else None
    if isinstance(v,str) and re.fullmatch(r'[0-9]{1,14}',v):
        n=int(v);return n if n>0 else None
    return None

def absolute_expiry(v,wall):
    n=positive_int(v)
    # Accept only recognizable epoch seconds, not guessed units or relative durations.
    if n is not None and 946684800<=n<=wall+3660*86400:return n
    return None

def access_ttl(data,wall):
    raw_relative=data.get('expires_in')
    relative=0 if (type(raw_relative) is int and raw_relative==0 or raw_relative=='0') else positive_int(raw_relative)
    absolute=absolute_expiry(data.get('token_expires_in'),wall)
    vals=[]
    if relative is not None:vals.append(relative)
    if absolute is not None:vals.append(absolute-wall)
    if not vals:return 3540,'fallback'
    source='both' if len(vals)==2 else 'expires_in' if relative is not None else 'token_expires_in'
    return max(0,min(min(vals)-60,MAX_ACCESS_SECONDS)),source

def token_response(r):
    try:
        # A nonzero business status must never be treated as authorization success.
        if r.get('status') not in (None,0,'0'):raise ValueError()
        t=r['data']['token']
        if not isinstance(t,dict) or not isinstance(t.get('access_token'),str) or not t['access_token']:raise ValueError()
        return t
    except (KeyError,TypeError,ValueError):raise login_error(r) from None

class Niu:
    def __init__(self,c,auth_cache=None,allow_login=False,allow_refresh=False):
        self.observer=None
        self.read_source='other';self.read_attempts=deque(maxlen=4096)
        self.allow_login=allow_login; self.allow_refresh=allow_refresh; self.c=c; self.token=None; self.expires=0; self.next_login=0; self.read_after=0; self.auth_cache=auth_cache
        self.refresh_token=None;self.refresh_expires_at=None;self.expiry_source='legacy';self.refresh_result='unknown';self.last_refresh_at=None
        if auth_cache:
            saved=auth_cache.load(); wall=time.time(); now=time.monotonic()
            t=saved.get('token'); end=saved.get('expires_at'); cooldown=saved.get('not_before')
            if isinstance(t,str) and t and type(end) in (int,float) and 0<end-wall<=MAX_ACCESS_SECONDS+1:
                self.token=t;self.expires=now+end-wall
            if type(cooldown) in (int,float) and 0<cooldown-wall<=301:self.next_login=now+cooldown-wall
            rt=saved.get('refresh_token');rexp=saved.get('refresh_expires_at')
            if isinstance(rt,str) and rt:
                self.refresh_token=rt
                self.refresh_expires_at=rexp if type(rexp) in (int,float) and math.isfinite(rexp) else None
            source=saved.get('expiry_source');result=saved.get('refresh_result')
            if isinstance(source,str) and source in EXPIRY_SOURCES:self.expiry_source=source
            if isinstance(result,str) and result in REFRESH_RESULTS:self.refresh_result=result
            last=saved.get('last_refresh_at')
            if type(last) in (int,float) and 0<last<=wall+60:self.last_refresh_at=last
            read_after=saved.get('read_after')
            if type(read_after) in (int,float) and 0<read_after-wall<=1801:self.read_after=now+read_after-wall
    def _observe(self,kind,value=None):
        if self.observer:
            try:self.observer(kind,value)
            except Exception:LOG.warning('Local display cache observation failed')
    def persist_auth(self):
        self._observe('auth')
        if self.auth_cache:
            now=time.monotonic();wall=time.time()
            self.auth_cache.save(self.token,wall+max(0,self.expires-now),wall+max(0,self.next_login-now),wall+max(0,self.read_after-now),self.refresh_token,self.refresh_expires_at,self.expiry_source,self.refresh_result,self.last_refresh_at)
    def invalidate(self):
        self.token=None;self.expires=0;self.refresh_token=None;self.refresh_expires_at=None;self.refresh_result='missing';self.persist_auth()
    def refresh_available(self):
        return bool(self.refresh_token and (self.refresh_expires_at is None or self.refresh_expires_at>time.time()))
    def store_token(self,t,previous=None,previous_expiry=None):
        wall=time.time();ttl,self.expiry_source=access_ttl(t,wall)
        self.token=t['access_token'] if ttl>0 else None;self.expires=time.monotonic()+ttl
        fresh=t.get('refresh_token');fresh=fresh if isinstance(fresh,str) and fresh else None
        self.refresh_token=fresh or (previous if 'refresh_token' not in t else None)
        self.refresh_expires_at=absolute_expiry(t.get('refresh_token_expires_in'),wall)
        if self.refresh_expires_at is None and self.refresh_token and self.refresh_token==previous:self.refresh_expires_at=previous_expiry
        self.refresh_result=('rotated' if fresh and fresh!=previous else 'retained' if self.refresh_token else 'missing') if previous else ('issued' if fresh else 'missing')
        self.persist_auth()
    def login(self):
        if not self.allow_login:raise APIError('manual_authorization_required')
        now=time.monotonic()
        if now < self.next_login or now < self.read_after: raise APIError('login_cooldown')
        self.token=None;self.expires=0;self.refresh_token=None;self.refresh_expires_at=None;self.refresh_result='unknown';self.last_refresh_at=None;self.next_login=now+60;self.persist_auth()
        try:
            r=http('https://account.niu.com/v3/api/oauth2/token','POST',{'account':self.c['account'],'password':hashlib.md5(self.c['password'].encode()).hexdigest(),'grant_type':'password','scope':'base','app_id':'niu_ktdrr960'},form=True)
            t=token_response(r)
        except APIError as ex:
            self.next_login=time.monotonic()+(60 if ex.kind in TRANSPORT_ERRORS else 300)
            if ex.status in (429,20021) or ex.kind=='login_rate_limited':self.read_after=time.monotonic()+1800
            self.persist_auth();raise
        self.store_token(t)
        if not self.token:raise APIError('access_lifetime_unusable')
    def refresh_once(self):
        self._observe('auth_transition',True)
        try:return self._refresh_once()
        finally:self._observe('auth_transition',False)
    def _refresh_once(self):
        # Only the interactive CLI or the explicitly enabled scheduled Bot may arm this.
        if not self.allow_refresh:raise APIError('manual_refresh_required')
        self.allow_refresh=False
        now=time.monotonic()
        if now<self.next_login or now<self.read_after:raise APIError('login_cooldown')
        if not self.refresh_available():raise APIError('refresh_token_unavailable')
        old=self.refresh_token;old_expiry=self.refresh_expires_at
        # A timeout/crash may have rotated the credential. Consume local copy before sending.
        # Fail closed without automatically reusing the refresh token or password.
        self.token=None;self.expires=0;self.refresh_token=None;self.refresh_expires_at=None
        self.refresh_result='failed_or_interrupted';self.last_refresh_at=time.time();self.next_login=now+300;self.persist_auth()
        try:
            r=http('https://account.niu.com/v3/api/oauth2/token','POST',{'app_id':'niu_ktdrr960','grant_type':'refresh_token','refresh_token':old},form=True)
            t=token_response(r)
            if access_ttl(t,time.time())[0]<=0:raise APIError('access_lifetime_unusable')
        except APIError as ex:
            if ex.status in (429,20021) or ex.kind=='login_rate_limited':self.read_after=time.monotonic()+1800
            self.persist_auth();raise
        self.store_token(t,old,old_expiry)
        if not self.token:
            self.refresh_token=None;self.refresh_expires_at=None;self.refresh_result='failed_or_interrupted';self.persist_auth();raise APIError('access_lifetime_unusable')
    def auto_refresh_at(self):
        # Only auto-renew a previously successful refresh session with known, valid deadlines.
        if not self.auth_cache or self.refresh_result not in ('retained','rotated') or self.expiry_source not in ('expires_in','token_expires_in','both') or not self.refresh_available() or self.refresh_expires_at is None:return None
        now=time.monotonic();wall=time.time()
        if not self.token or self.expires<=now:return None
        deadline=min(wall+self.expires-now,self.refresh_expires_at)
        due=max(deadline-AUTO_REFRESH_MARGIN,(self.last_refresh_at or 0)+AUTO_REFRESH_MIN_INTERVAL)
        return due if due<deadline else None
    @contextlib.contextmanager
    def read_scope(self,source):
        old=self.read_source;self.read_source=source
        try:yield
        finally:self.read_source=old
    def read_counts(self):
        now=time.monotonic()
        return Counter((source,path) for stamp,source,path in self.read_attempts if 0<=now-stamp<3600)
    def query(self,path,params=None,*,timeout=None):
        if path not in READ_ENDPOINTS:
            raise APIError('endpoint_not_allowed')
        if time.monotonic()<self.read_after:raise APIError('cloud_read_paused')
        if not self.token or time.monotonic()>=self.expires: self.login()
        for attempt in range(2):
            try:
                url='https://app-api.niu.com'+path
                if params: url+='?'+urllib.parse.urlencode(params)
                headers={'token':self.token,'User-Agent':UA,'Accept-Language':'zh-CN'}
                self.read_attempts.append((time.monotonic(),self.read_source,path))
                r=http(url,headers=headers) if timeout is None else http(url,headers=headers,timeout=timeout)
                status=r.get('status')
                if status != 0:
                    msg=' '.join(str(r.get(k,'')) for k in ('message','desc','error','error_description')).lower()
                    if status in (20021,'20021') or any(x in msg for x in ('频繁','限流','too many','rate limit')):raise APIError('cloud_rate_limited')
                    if any(x in msg for x in ('风控','风险','验证码','captcha','risk restricted')):raise APIError('cloud_access_restricted')
                    if any(x in msg for x in ('未登录','登录失效','登录过期','请重新登录')):raise APIError('auth_expired')
                    if 'token' in msg and any(s in msg for s in ('invalid','expir','无效','过期','失效')): raise APIError('auth_expired')
                    raise APIError('business_error')
                if not isinstance(r.get('data'),dict): raise APIError('invalid_data')
                if path=='/v5/scooter/list':self._observe('owners',r['data'].get('items'))
                return r['data']
            except APIError as ex:
                ex.endpoint=path
                if ex.status==429 or ex.kind=='cloud_rate_limited':
                    self.read_after=time.monotonic()+1800;self.persist_auth();raise APIError('cloud_read_paused') from None
                if ex.status==403 or ex.kind=='cloud_access_restricted':
                    self.next_login=time.monotonic()+300;self.invalidate();raise APIError('cloud_access_restricted') from None
                if ex.status==401 or ex.kind=='auth_expired':
                    self.invalidate()
                    if not attempt and self.allow_login:self.login();continue
                    if not self.allow_login:raise APIError('manual_authorization_required') from None
                raise
    def owner_vehicle(self,*,timeout=None):
        try:items=(self.query('/v5/scooter/list') if timeout is None else self.query('/v5/scooter/list',timeout=timeout)).get('items')
        except APIError as ex:
            ex.endpoint='/v5/scooter/list';raise
        if not isinstance(items,list) or self.c['vehicle_index']>=len(items): raise APIError('vehicle_missing')
        v=items[self.c['vehicle_index']]
        if not isinstance(v,dict) or v.get('isMaster') is not True: raise APIError('owner_required')
        sn=v.get('sn_id') or v.get('sn')
        if not isinstance(sn,str) or not sn: raise APIError('vehicle_missing')
        return sn,v
    def snapshot_for(self,sn,v,*,timeout=None):
        try:m=self.query('/v5/scooter/motor_data/index_info',{'sn':sn}) if timeout is None else self.query('/v5/scooter/motor_data/index_info',{'sn':sn},timeout=timeout)
        except APIError as ex:
            ex.endpoint='/v5/scooter/motor_data/index_info';raise
        result={'model':v.get('sku_name'), 'name':v.get('scooter_name'),'expire_time':v.get('expire_time'),'data':m,'queried_at':dt.datetime.now(dt.timezone.utc).isoformat(),'vehicle_key':vehicle_digest(sn)}
        self._observe('status',result)
        return result
    def snapshot(self):
        sn,v=self.owner_vehicle()
        return self.snapshot_for(sn,v)

    def read_report(self,action):
        path=REPORT_ENDPOINTS.get(action)
        if path is None:raise APIError('endpoint_not_allowed')
        sn,v=self.owner_vehicle()
        try:data=self.query(path,{'sn':sn})
        except APIError as ex:
            ex.endpoint=path;raise
        result={'model':v.get('sku_name'),'data':data,'queried_at':utc_now(),'vehicle_key':vehicle_digest(sn)}
        if action=='ride_stats':self._observe('ride_stats',result)
        return result

def numeric(v):
    if type(v) in (int,float) and math.isfinite(v): return v
    if isinstance(v,str) and re.fullmatch(r'-?\d+(?:\.\d+)?',v):
        try:
            x=float(v)
            if math.isfinite(x):return int(x) if x.is_integer() else x
        except (ValueError,OverflowError):pass
    return None

def number(v):
    n=numeric(v)
    return str(n) if n is not None else '未知'

def boolean(v,yes,no):
    if v is True or type(v) is int and v==1 or v=='1':return yes
    if v is False or type(v) is int and v==0 or v=='0':return no
    return '未知'

def text_value(v): return str(v)[:120] if type(v) in (str,int,float) else '未知'

CST=dt.timezone(dt.timedelta(hours=8))

def parse_time(v):
    try:
        n=numeric(v)
        if n is not None:
            if n<=0:return None
            return dt.datetime.fromtimestamp(n/1000 if n>=10**12 else n,dt.timezone.utc)
        if isinstance(v,str):
            value=dt.datetime.fromisoformat(v.replace('Z','+00:00'))
            return value if value.tzinfo else None
    except (ValueError,OverflowError,OSError):pass
    return None

def local_time(v):
    t=parse_time(v)
    return t.astimezone(CST).strftime('%Y-%m-%d %H:%M:%S') if t else '未知'

def battery_soc(m):
    # The NIU community adapter uses batteryCharging as percentage, not charge state.
    # Reject disconnected/missing compartments and values outside the SOC range.
    b=m.get('batteries'); charges=[]
    if isinstance(b,dict):
        for key in ('compartmentA','compartmentB'):
            value=b.get(key)
            if not isinstance(value,dict) or boolean(value.get('isConnected'),'yes','no')!='yes':continue
            charge=numeric(value.get('batteryCharging',value.get('batteryCharge')))
            if charge is not None and 0<=charge<=100:charges.append(f'{key[-1]}仓 {charge}%')
    return ' / '.join(charges) or '未获得有效联网电池电量'

def pressure_raw(v):
    n=numeric(v)
    return str(n)+'（云端原始值，单位待核实）' if n is not None and n>0 else '暂无有效数据'

def format_status(s):
    m=s['data']; queried=parse_time(s.get('queried_at')); uploaded=parse_time(m.get('infoTimestamp'))
    age='未知'
    if queried and uploaded and queried>=uploaded:
        delta=int((queried-uploaded).total_seconds());age=f'{delta} 秒前' if delta<60 else f'{delta//60} 分 {delta%60} 秒前'
    ctrl=numeric(m.get('centreCtrlBattery'))
    ctrl_text=f'{ctrl}%' if ctrl is not None and 0<=ctrl<=100 else '未知'
    return '\n'.join(['小牛车况（只读）',text_value(s.get('model')),'车辆状态：'+boolean(m.get('isConnected'),'在线','离线'),'通电：'+boolean(m.get('isAccOn'),'是','否'),'车锁：'+boolean(m.get('lockStatus'),'已锁定','未锁定'),'设防字段：'+boolean(m.get('isFortificationOn'),'1（待实车核对）','0（待实车核对）'),'充电：'+boolean(m.get('isCharging'),'是','否'),'动力电池：'+battery_soc(m),'中控电池：'+ctrl_text,'预计续航：'+number(m.get('estimatedMileage'))+' km（云端值）','车速：'+number(m.get('nowSpeed'))+' km/h（云端值）','前轮胎压：'+pressure_raw(m.get('front_wheel_pressure')),'后轮胎压：'+pressure_raw(m.get('back_wheel_pressure')),'车辆上报（北京时间）：'+local_time(m.get('infoTimestamp')),'上报距查询：'+age,'查询时间（北京时间）：'+local_time(s.get('queried_at')),'注意：查询成功不代表车况实时更新。'])

def age_text(queried_at,uploaded_at):
    q,u=parse_time(queried_at),parse_time(uploaded_at)
    if not q or not u or u>q:return '上报时间不明'
    age=int((q-u).total_seconds())
    result=f'{age} 秒前' if age<60 else f'{age//60} 分 {age%60} 秒前'
    return result+(' · 数据较旧' if age>=300 else '')

MENU={'inline_keyboard':[
    [{'text':'🔄 车况刷新','callback_data':'status'},{'text':'📍 车辆定位','callback_data':'location'}],
    [{'text':'🔋 电池详情','callback_data':'battery'},{'text':'💚 电池健康','callback_data':'battery_health'}],
    [{'text':'📊 骑行统计','callback_data':'ride_stats'},{'text':'📅 智能服务','callback_data':'service'}],
    [{'text':'📋 完整车况','callback_data':'details'},{'text':'🏠 返回主页','callback_data':'home'}],
    [{'text':'⚙️ 服务状态','callback_data':'health'},{'text':'🔑 控车试验','callback_data':'control'}],
]}
COMMANDS={'/start':'home','/status':'status','/location':'location','/battery':'battery','/battery_health':'battery_health','/ride_stats':'ride_stats','/service':'service','/details':'details','/health':'health','/control':'control','/trial':'trial'}
ACTIONS=frozenset(COMMANDS.values())

def format_panel(s):
    m=s['data']; state=boolean(m.get('isConnected'),'在线','离线'); lock=boolean(m.get('lockStatus'),'已锁定','未锁定'); power=boolean(m.get('isAccOn'),'已通电','未通电')
    return '\n'.join(['NIU Monitor '+VERSION+' · '+text_value(s.get('model')),f'{state} | {lock} | {power}',f'🔋 {battery_soc(m)}  ·  续航 {number(m.get("estimatedMileage"))} km',f'充电：{boolean(m.get("isCharging"),"是","否")}  ·  车速：{number(m.get("nowSpeed"))} km/h',f'上报：{local_time(m.get("infoTimestamp"))}',f'数据年龄：{age_text(s.get("queried_at"),m.get("infoTimestamp"))}',f'查询：{local_time(s.get("queried_at"))}（北京时间）','官方微信负责实时报警；控车仅限现场单次试验。'])

def format_battery(s):
    m=s['data']; ctrl=numeric(m.get('centreCtrlBattery')); ctrl_text=f'{ctrl}%' if ctrl is not None and 0<=ctrl<=100 else '未知'
    return '\n'.join(['🔋 电池详情','车辆：'+text_value(s.get('model')),'动力电池：'+battery_soc(m),'中控电池：'+ctrl_text,'充电：'+boolean(m.get('isCharging'),'是','否'),'估算续航：'+number(m.get('estimatedMileage'))+' km（云端值）','上报：'+local_time(m.get('infoTimestamp')),'数据年龄：'+age_text(s.get('queried_at'),m.get('infoTimestamp')),'本版未验证电压、电流或电池容量字段。'])

def report_num(value,unit='',minimum=0,maximum=1e12,integer=False):
    """Only bounded numeric values; zero is a value, empty is not."""
    if isinstance(value,str) and len(value)>32:return '暂无数据'
    try:n=numeric(value)
    except (OverflowError,ValueError):n=None
    if n is None or not minimum<=n<=maximum or (integer and n!=int(n)):return '暂无数据'
    return str(n)+unit

def report_footer(s):
    return ['查询时间：'+local_time(s.get('queried_at'))+'（北京时间）','云端值；接口无已验证的电池/统计上报时间，不代表实时测量。']

def format_battery_report(s):
    m=s['data'];lines=['🔋 电池详情','车辆：'+text_value(s.get('model'))]
    found=False
    for slot in ('A','B'):
        b=m.get('battery'+slot)
        if not isinstance(b,dict):continue
        found=True
        connected=boolean(b.get('is_connected'),'yes','no')
        lines.append(slot+'仓：'+{'yes':'已连接','no':'未连接','未知':'连接状态未知'}[connected])
        if connected!='yes':
            lines.append('  无已验证的联网电池数据');continue
        lines.extend(['  电量：'+report_num(b.get('battery_charging'),'%',maximum=100),
            '  温度：'+report_num(b.get('battery_temperature'),'°C',minimum=-80,maximum=150),
            '  充电循环（云端值）：'+report_num(b.get('battery_cycle'),' 次',integer=True),
            '  电池里程原始值：'+report_num(b.get('battery_total_mileage'),integer=True)])
    if not found:lines.append('暂无电池仓数据')
    lines.extend(['中控电量：'+report_num(m.get('slave_battery_charging'),'%',maximum=100),
        '动态续航：'+report_num(m.get('dynamic_estimated_mileage'),' km',maximum=10000),
        '标准续航：'+report_num(m.get('standard_estimated_mileage'),' km',maximum=10000),
        '充电状态请查看车况；电池里程、耗电统计单位待核实。暂不显示实际电压、电流、功率或容量。'])
    return '\n'.join(lines+report_footer(s))

def format_battery_health(s):
    lines=['💚 电池健康','车辆：'+text_value(s.get('model'))]
    b=s['data'].get('batteries');found=False
    if isinstance(b,dict):
        for slot in ('A','B'):
            v=b.get('compartment'+slot)
            if not isinstance(v,dict):continue
            found=True;connected=boolean(v.get('isConnected'),'yes','no')
            lines.append(slot+'仓：'+{'yes':'已连接','no':'未连接','未知':'连接状态未知'}[connected])
            if connected!='yes':
                lines.append('  无已验证的联网电池数据');continue
            lines.append('  健康度（云端值）：'+report_num(v.get('gradeBattery'),'%',maximum=100))
            for key,label in (('faults','故障记录'),('healthRecords','健康记录')):
                entries=v.get(key)
                lines.append('  '+label+'：'+(str(len(entries))+' 条（仅云端返回数量）' if isinstance(entries,list) else '暂无数据'))
    if not found:lines.append('暂无电池健康数据')
    lines.append('健康度及空故障列表不代表蚂蚁保护板的实测健康状态或无故障。')
    return '\n'.join(lines+report_footer(s))

def ride_report_fields(report):
    if not isinstance(report,dict) or not isinstance(report.get('data'),dict):return {}
    items=report['data'].get('items')
    cards=[i['datas'] for i in items if isinstance(i,dict) and isinstance(i.get('datas'),dict)] if isinstance(items,list) else []
    values={}
    for key in RIDE_RAW_KEYS:
        matches=[c[key] for c in cards if key in c]
        if len(matches)!=1:continue
        try:values[key]=numeric(matches[0])
        except (ValueError,OverflowError):pass
    return ride_raw_values(values)

def ride_km_text(v):
    from decimal import Decimal, ROUND_HALF_UP
    if v is None:return '暂无数据'
    km=(Decimal(str(v))/1000).quantize(Decimal('0.01'),rounding=ROUND_HALF_UP)
    return format(km.normalize(),'f')+' km'

def ride_time_seconds(v):
    return int(v) if v is not None and 0<=v<=31536000 and v==int(v) else None

def ride_time_text(v):
    v=ride_time_seconds(v)
    if v is None:return '暂无数据'
    h,m=divmod(v,3600);m,sec=divmod(m,60)
    return (f'{h}小时' if h else '')+f'{m}分{sec}秒'

def format_ride_stats(s):
    fields=ride_report_fields(s)
    lines=['📊 骑行统计','车辆：'+text_value(s.get('model')),
           '最近骑行距离：'+ride_km_text(fields.get('mileage')),
           '累计里程：'+ride_km_text(fields.get('mileage_total')),
           '最近骑行耗时：'+ride_time_text(fields.get('time'))]
    # Energy fields are retained in the scoped raw cache, not interpreted as
    # Ah/Wh or a real zero. Never fabricate daily mileage or average speed.
    return '\n'.join(lines+report_footer(s))

REPORT_FORMATTERS={'battery':format_battery_report,'battery_health':format_battery_health,'ride_stats':format_ride_stats}

def format_service(s):
    v=s.get('expire_time'); parsed=parse_time(v)
    if parsed: expiry=local_time(v)+'（北京时间）'
    elif isinstance(v,str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?',v):expiry=v+'（云端原始日期，时区未确认）'
    else: expiry='暂无可识别的到期日期'
    return '📅 智能服务\n车辆：'+text_value(s.get('model'))+'\n服务到期：'+expiry+'\n实际套餐与续费以官方 App 为准。'

def gcj_to_wgs(lat,lon):
    # Standard approximate inverse of mainland GCJ-02 coordinate transform.
    if not (0.8293<=lat<=55.8271 and 72.004<=lon<=137.8347):return lat,lon
    x,y=lon-105,lat-35; root=math.sqrt(abs(x)); pi=math.pi
    common=(20*math.sin(6*x*pi)+20*math.sin(2*x*pi))*2/3
    dlat=-100+2*x+3*y+0.2*y*y+0.1*x*y+0.2*root+common
    dlat+=(20*math.sin(y*pi)+40*math.sin(y*pi/3))*2/3+(160*math.sin(y*pi/12)+320*math.sin(y*pi/30))*2/3
    dlon=300+x+2*y+0.1*x*x+0.1*x*y+0.1*root+common
    dlon+=(20*math.sin(x*pi)+40*math.sin(x*pi/3))*2/3+(150*math.sin(x*pi/12)+300*math.sin(x*pi/30))*2/3
    rad=lat*pi/180; magic=1-0.006693421622965943*math.sin(rad)**2; root=math.sqrt(magic); a=6378245.0
    dlat=dlat*180/((a*(1-0.006693421622965943))/(magic*root)*pi)
    dlon=dlon*180/(a/root*math.cos(rad)*pi)
    return lat-dlat,lon-dlon

def location_info(s):
    m=s['data']; pos=m.get('postion'); stamp=parse_time(m.get('gpsTimestamp')); queried=parse_time(s.get('queried_at'))
    if not isinstance(pos,dict) or not stamp or not queried or stamp>queried:return None
    lat,lon=numeric(pos.get('lat')),numeric(pos.get('lng'))
    if lat is None or lon is None or not (-90<lat<90 and -180<lon<180) or lat==0 or lon==0:return None
    # Domestic API coordinates are treated as GCJ-02 by the mainland integration.
    # Do not publish coordinates into chat text/logs; only send the private map pin.
    lat,lon=gcj_to_wgs(lat,lon)
    result='📍 最后已知车辆位置\nGPS 上报：'+local_time(m.get('gpsTimestamp'))+'（北京时间）\n数据年龄：'+age_text(s.get('queried_at'),m.get('gpsTimestamp'))+'\n国内坐标按 GCJ-02 转换为 WGS-84（近似），请与官方 App 对照。不代表车辆当前位置。'
    return result,lat,lon

def allowed(msg, owners):
    sender=msg.get('from',{}); chat=msg.get('chat',{})
    return isinstance(sender,dict) and isinstance(chat,dict) and chat.get('type')=='private' and type(sender.get('id')) is int and sender['id'] in owners and sender['id']==chat.get('id') and sender.get('is_bot') is not True

PROBE_INTERVAL=1800
FAILURE_RETRY=300
READ_RETRY_STEPS=(30,60,120,240,300)
HTTP5XX_RETRY_STEPS=READ_RETRY_STEPS+(600,1800,3600)
REPORT_ENDPOINTS={
    'battery':'/v5/service/battery/get_battery_info',
    'battery_health':'/v3/motor_data/battery_info/health',
    'ride_stats':'/v5/car_condition/info',
}
READ_ENDPOINTS={'/v5/scooter/list':'车辆列表','/v5/scooter/motor_data/index_info':'车辆状态',
    REPORT_ENDPOINTS['battery']:'电池详情',REPORT_ENDPOINTS['battery_health']:'电池健康',
    REPORT_ENDPOINTS['ride_stats']:'骑行统计'}
REPORT_CACHE_SECONDS=60
REPORT_FAILURE_SECONDS=300

def read_retry_steps(kind,status=None):
    return HTTP5XX_RETRY_STEPS if kind=='http_error' and type(status) is int and 500<=status<=599 else READ_RETRY_STEPS

def transient_read_error(kind,status=None):
    return kind in TRANSIENT_READ_ERRORS or kind=='http_error' and type(status) is int and 500<=status<=599

def read_error_label(kind,status=None):
    labels={'network_timeout':'网络请求超时','network_dns_error':'DNS 解析失败','network_connection_error':'网络连接异常','network_tls_error':'TLS 证书或握手异常','response_json_error':'云端响应无法解析','network_or_json_error':'网络或响应解析异常（旧记录）','cloud_read_paused':'云端限流','cloud_access_restricted':'云端访问受限','manual_authorization_required':'需要人工授权','refresh_failed':'续期失败或中断','business_error':'云端业务错误','invalid_data':'云端数据格式异常','owner_required':'车主身份未确认','vehicle_missing':'车辆不存在','invalid_response':'云端响应结构错误','response_too_large':'云端响应过大','http_error':'HTTP 请求错误','cloud_retry_wait':'云端读取退避期间','query_cooldown':'查询冷却期间','login_cooldown':'授权冷却期间','cloud_rate_limited':'云端限流'}
    return labels.get(kind,'未分类错误')+(f'（HTTP {status}）' if type(status) is int and 100<=status<=599 else '')
AUTH_ALERTS={
    'manual_authorization_required':'Token 未授权、过期或已被云端拒绝。小牛请求已暂停；请先检查官方 App，再在 VPS 查看授权状态；如有续期凭据可手动试验，否则仅在账号正常时授权。',
    'cloud_access_restricted':'小牛云端拒绝访问，已暂停请求。请检查官方 App 或联系官方客服，不要反复授权。',
    'cloud_read_paused':'小牛云端限流，已暂停读取30分钟；不自动密码登录。',
    'refresh_failed':'续期失败或中断，小牛请求已暂停；不会重试或回退密码登录。请检查官方 App 及 VPS 授权状态。',
}

def utc_now():return dt.datetime.now(dt.timezone.utc).isoformat()

# Optional MotoDash read-only bridge. One bounded queue, consumed ONLY by the
# existing Bot main loop, so auth cache/SQLite/token refresh never race a second client.
DASH_PATH='/motodash/v1/status'
DASH_LIST='/motodash/v1/vehicles'
def dash_vehicle_id(sn,token):return hmac.new(token.encode(),vehicle_digest(sn).encode(),hashlib.sha256).hexdigest()
def dash_status(s, token):
    m=s.get('data')
    key=s.get('vehicle_key')
    if not isinstance(m,dict) or not isinstance(key,str) or not re.fullmatch(r'[0-9a-f]{64}',key):raise APIError('vehicle_missing')
    def flag(v):
        t=boolean(v,'yes','no')
        return True if t=='yes' else False if t=='no' else None
    def value(v,lo=0,hi=None):
        n=numeric(v)
        return n if n is not None and n>=lo and (hi is None or n<=hi) else None
    def ms(v):
        t=parse_time(v)
        return int(t.timestamp()*1000) if t else None
    queried=ms(s.get('queried_at'))
    if queried is None:raise APIError('invalid_data')
    reported=ms(m.get('infoTimestamp'))
    if reported is not None and not 0<reported<=queried:reported=None
    compartments={}
    batteries=m.get('batteries')
    for slot in ('A','B'):
        v=batteries.get('compartment'+slot) if isinstance(batteries,dict) else None
        if not isinstance(v,dict):continue
        connected=flag(v.get('isConnected'))
        compartments[slot]={'connected':connected,'soc':value(v.get('batteryCharging',v.get('batteryCharge')),0,100) if connected is True else None,'reportedAt':None}
    return {'schema':1,'vehicle':hmac.new(token.encode(),key.encode(),hashlib.sha256).hexdigest(),
        'model':text_value(s.get('model')), 'reportedAt':reported,'vehicleReportedAt':reported,'batteryReportedAt':None,'queriedAt':queried,
        'online':flag(m.get('isConnected')),'acc':flag(m.get('isAccOn')),'locked':flag(m.get('lockStatus')),
        'charging':flag(m.get('isCharging')),'batteries':compartments,'controllerSoc':value(m.get('centreCtrlBattery'),0,100),
        'rangeRaw':value(m.get('estimatedMileage')),
        'frontPressureRaw':value(m.get('front_wheel_pressure'),.000001),
        'rearPressureRaw':value(m.get('back_wheel_pressure'),.000001),**unknown_mileage()}

def unknown_mileage():
    # Only owner-verified ride_stats meters/seconds are converted. The daily
    # reporting window and energy fields remain unverified.
    return {'mileageTotalRaw':None,'mileageTodayRaw':None,'mileageTotalKm':None,'mileageTodayKm':None,
            'mileageReportedAt':None,'mileageQueriedAt':None,'mileageProvenance':None,
            'lastRideDistanceM':None,'lastRideDurationSeconds':None}

def ride_stats_total_projection(report):
    if not isinstance(report,dict) or not isinstance(report.get('data'),dict):return None
    fields=ride_report_fields(report)
    value=fields.get('mileage_total');stamp=parse_time(report.get('queried_at'))
    if value is None or not stamp:return None
    queried=int(stamp.timestamp()*1000)
    if not 0<queried<=int(time.time()*1000):return None
    return dict(unknown_mileage(),mileageTotalRaw=value,mileageTotalKm=value/1000,mileageQueriedAt=queried,mileageProvenance='ride_stats_raw',
                lastRideDistanceM=fields.get('mileage') if fields.get('mileage',float('inf'))<=1e9 else None,
                lastRideDurationSeconds=ride_time_seconds(fields.get('time')))

RIDE_RAW_KEYS=('mileage','mileage_total','time','energy','energy_mile','energy_use','energy_use_mile')

def ride_raw_values(value):
    # Bounded numeric projection only; no upstream cards or identifiers.
    if not isinstance(value,dict):return {}
    out={}
    for k in RIDE_RAW_KEYS:
        v=value.get(k)
        if type(v) in (int,float) and 0<=v<=1e12 and math.isfinite(v):out[k]=v
    return out

def cached_mileage_projection(value,now):
    if not isinstance(value,dict) or value.get('mileageProvenance')!='ride_stats_raw':return None
    raw=value.get('mileageTotalRaw');stamp=value.get('mileageQueriedAt')
    if type(raw) not in (int,float) or not math.isfinite(raw) or not 0<=raw<=1e12 or type(stamp) is not int or not 0<stamp<=now:return None
    # Re-derive from sanitized raw fields, including old RC7.4 cached reports.
    fields=ride_raw_values(value.get('rideStatsRaw'))
    distance=fields.get('mileage')
    return dict(unknown_mileage(),mileageTotalRaw=raw,mileageTotalKm=raw/1000,mileageQueriedAt=stamp,mileageProvenance='ride_stats_raw',
                lastRideDistanceM=distance if distance is not None and distance<=1e9 else None,
                lastRideDurationSeconds=ride_time_seconds(fields.get('time')))

# RC7.2 display cache: HTTP threads access only immutable projected
# snapshots and bounded queues. All NIU reads, auth and SQLite writes remain
# on the dispatcher thread. Control safety never uses this cache.
DASH_CACHE_KEY='dash_read_cache_v2'
DASH_CACHE_TTL_MS=60000
DASH_REFRESH_QUEUE_LIMIT=8
DASH_COLD_WAIT=0.8
DASH_REFRESH_READ_TIMEOUT=8
DASH_CACHE_LIST='@list'
DASH_CACHE_DEFAULT='@default'

def dash_cache_timestamp(value,upper):
    return value if type(value) is int and 0<value<=upper else None

def dash_cache_status_projection(value,key,cached_at):
    if not isinstance(value,dict) or value.get('schema')!=1 or value.get('vehicle')!=key:return None
    if not isinstance(key,str) or not re.fullmatch(r'[a-f0-9]{64}',key):return None
    queried=dash_cache_timestamp(value.get('queriedAt'),cached_at)
    if queried is None:return None
    def flag(name,source=value):
        v=source.get(name)
        return v if type(v) is bool else None
    def num(name,lo=0,hi=None,source=value):
        v=source.get(name)
        return v if type(v) in (int,float) and math.isfinite(v) and v>=lo and (hi is None or v<=hi) else None
    reported=dash_cache_timestamp(value.get('reportedAt'),queried)
    battery_reported=dash_cache_timestamp(value.get('batteryReportedAt'),queried)
    compartments={}
    batteries=value.get('batteries')
    for slot in ('A','B'):
        v=batteries.get(slot) if isinstance(batteries,dict) else None
        if not isinstance(v,dict):continue
        connected=flag('connected',v)
        compartments[slot]={'connected':connected,'soc':num('soc',0,100,v) if connected is True else None,
                            'reportedAt':dash_cache_timestamp(v.get('reportedAt'),queried)}
    return {'schema':1,'vehicle':key,'model':text_value(value.get('model')),'reportedAt':reported,
            'vehicleReportedAt':reported,'batteryReportedAt':battery_reported,'queriedAt':queried,
            'online':flag('online'),'acc':flag('acc'),'locked':flag('locked'),'charging':flag('charging'),
            'batteries':compartments,'controllerSoc':num('controllerSoc',0,100),'rangeRaw':num('rangeRaw'),
            'frontPressureRaw':num('frontPressureRaw',.000001),'rearPressureRaw':num('rearPressureRaw',.000001),**unknown_mileage()}

def dash_cache_owner_projection(items,token,index):
    # A structurally ambiguous list is not proof that prior ownership was
    # revoked. Only a complete valid list may purge missing owner entries.
    if not isinstance(items,list) or len(items)>256:raise APIError('invalid_data')
    owned={};default=None
    for pos,item in enumerate(items):
        if not isinstance(item,dict) or type(item.get('isMaster')) is not bool:raise APIError('invalid_data')
        if item['isMaster'] is False:continue
        sn=item.get('sn_id') or item.get('sn')
        if not isinstance(sn,str) or not sn:raise APIError('invalid_data')
        key=dash_vehicle_id(sn,token)
        if key in owned:raise APIError('invalid_data')
        owned[key]=(sn,item)
        if pos==index:default=key
    if len(owned)>32:raise APIError('invalid_data')
    return owned,default

class DashDisplayCache:
    def __init__(self,bridge,bot):
        self.bridge=bridge;self.bot=bot
        self.cv=threading.Condition(threading.RLock())
        self.generation=None;self.expires=0;self.auth_transition=False
        self.list_entry=None;self.default=None;self.owners=set();self.statuses={};self.mileage={}
        self.pending={};self.active=set();self.errors={};self.dirty=set();self.post_control=set()
        self.next_read=0;self.selection_available=False;self.control_view={}
        self.observing_refresh=False
        self.selection_proof=None
        self.sync_auth(load=True)
        self.sync_control()
    def binding(self):
        api=self.bot.niu
        binding=getattr(api.auth_cache,'binding',None) if api.auth_cache else None
        token=api.token
        if not self.bridge.runtime_valid() or not isinstance(binding,str) or not isinstance(token,str) or not token or time.monotonic()>=api.expires:return None
        # The persisted generation is opaque; no NIU token, read credential,
        # account string, VIN, serial or raw upstream data goes into cache.
        account=self.bot.c.get('account')
        if not isinstance(account,str):return None
        material=json.dumps([binding,account,token],ensure_ascii=False,separators=(',',':'))
        return hmac.new(self.bridge.token.encode(),material.encode(),hashlib.sha256).hexdigest()
    def sync_auth(self,load=False):
        generation=self.binding()
        with self.cv:
            if not load and generation==self.generation:
                self.expires=self.bot.niu.expires if generation else 0
                return
            self.generation=generation;self.expires=self.bot.niu.expires if generation else 0
            self.list_entry=None;self.default=None;self.owners=set();self.statuses={};self.mileage={}
            self.pending.clear();self.active.clear();self.errors.clear();self.dirty.clear();self.post_control.clear()
            self.next_read=0;self.selection_available=False;self.selection_proof=None
            self.bot.cache=None;self.bot.last_query=0
            if load and generation:
                try:saved=self.bot.store.get(DASH_CACHE_KEY)
                except (sqlite3.Error,ValueError,TypeError):saved=None
                self.load_locked(saved)
            self.cv.notify_all()
        # Fail closed in memory first; a stale disk generation cannot reload
        # because it is cryptographically bound to the previous credentials.
        self.persist()
    def load_locked(self,saved):
        if not isinstance(saved,dict) or saved.get('version')!=2 or saved.get('binding')!=self.generation:return
        now=int(time.time()*1000);raw=saved.get('list')
        if not isinstance(raw,dict):return
        stamp=dash_cache_timestamp(raw.get('cachedAt'),now)
        payload=raw.get('payload')
        vehicles=payload.get('vehicles') if isinstance(payload,dict) else None
        if stamp is None or not isinstance(vehicles,list) or len(vehicles)>32:return
        projected=[];ids=set()
        for v in vehicles:
            if not isinstance(v,dict):return
            key=v.get('vehicle')
            if not isinstance(key,str) or not re.fullmatch(r'[a-f0-9]{64}',key) or key in ids:return
            ids.add(key);projected.append({'vehicle':key,'model':text_value(v.get('model')),'name':text_value(v.get('name'))})
        self.list_entry={'cachedAt':stamp,'payload':{'schema':1,'vehicles':projected}}
        self.owners=ids
        default=saved.get('default')
        self.default=default if isinstance(default,str) and default in ids else None
        mileage=saved.get('mileage')
        if isinstance(mileage,dict):
            for key,entry in mileage.items():
                if key not in ids:continue
                projected=cached_mileage_projection(entry,now)
                if projected:self.mileage[key]=dict(projected,rideStatsRaw=ride_raw_values(entry.get('rideStatsRaw')))
        statuses=saved.get('statuses')
        if not isinstance(statuses,dict):return
        for key,entry in statuses.items():
            if key not in ids or not isinstance(entry,dict):continue
            stamp=dash_cache_timestamp(entry.get('cachedAt'),now)
            if stamp is None:continue
            payload=dash_cache_status_projection(entry.get('payload'),key,stamp)
            if payload is not None:self.statuses[key]={'cachedAt':stamp,'payload':payload}
    def persist(self):
        # Only the dispatcher calls this; release the HTTP lock before SQLite
        # I/O, so a busy writer cannot delay cache/capability reads.
        with self.cv:
            generation=self.generation
            data={'version':2,'binding':generation,'list':self.list_entry,'default':self.default,
                  'statuses':dict(self.statuses),'mileage':dict(self.mileage)} if generation else None
        try:self.bot.store.set(DASH_CACHE_KEY,data)
        except (sqlite3.Error,ValueError,TypeError):LOG.warning('Local display cache persistence failed')
    def sync_control(self):
        # Called only on dispatcher and immediately after durable receipt/policy
        # commits. Publish immutable local authorization, not an owner proof.
        view={}
        try:
            blocked=unresolved_trial(self.bot.store)
            for key,token in self.bridge.control_tokens.items():
                actions=dash_allowed_actions(self.bot.store,self.bot.niu,key,self.bridge.token,token)
                view[key]=(tuple(actions),blocked)
        except Exception:
            view={}
        with self.cv:self.control_view=view
    def capability(self,vehicle):
        if not self.bridge.runtime_valid(vehicle):return 403,dash_error_payload('control_not_allowed','capabilities'),None
        with self.cv:
            actions,blocked=self.control_view.get(vehicle,((),True))
            auth_ready=bool(self.generation) and time.monotonic()<self.expires
        return 200,{'ok':True,'enabled':bool(actions),'actions':list(actions),'blocked':blocked,
                    'stage':'capabilities','localAuthorization':True,'ownerVerified':False,'authReady':auth_ready},None
    def observe(self,kind,value):
        if kind=='auth_transition':
            with self.cv:self.auth_transition=value is True;self.cv.notify_all()
            return
        if kind=='auth':
            self.sync_auth();return
        if self.observing_refresh:return
        self.sync_auth()
        if not self.generation:return
        if kind=='owners':
            try:self.accept_owners(value)
            except APIError:pass
        elif kind=='status':
            self.accept_status(value)
        elif kind=='control_attempt':
            self.schedule_after_control(value)
        elif kind=='ride_stats':
            self.accept_mileage(value)
    def accept_owners(self,items):
        owned,default=dash_cache_owner_projection(items,self.bridge.token,self.bot.c.get('vehicle_index',0))
        stamp=int(time.time()*1000)
        data={'schema':1,'vehicles':[{'vehicle':key,'model':text_value(item.get('sku_name')),'name':text_value(item.get('scooter_name'))} for key,(_,item) in owned.items()]}
        with self.cv:
            if not self.generation:raise APIError('manual_authorization_required')
            missing=self.owners-set(owned)
            self.selection_proof=None;self.selection_available=False
            if missing or self.default!=default:
                # Don't keep a raw Telegram snapshot after detected ownership
                # change. Persistent entries contain only sanitized projection.
                self.bot.cache=None;self.bot.last_query=0
            self.owners=set(owned);self.default=default
            if default and DASH_CACHE_DEFAULT in self.pending:
                requested=self.pending.pop(DASH_CACHE_DEFAULT)
                if default not in self.active:self.pending.setdefault(default,requested)
            self.list_entry={'cachedAt':stamp,'payload':data}
            self.errors.pop(DASH_CACHE_LIST,None)
            for key in list(self.statuses):
                if key not in self.owners:self.statuses.pop(key,None);self.dirty.discard(key)
            for key in list(self.mileage):
                if key not in self.owners:self.mileage.pop(key,None)
            for key in missing:
                self.errors[key]=(403,'vehicle_changed',time.monotonic()+60)
                self.pending.pop(key,None);self.post_control.discard(key)
            # Error map bounded too; unknown arbitrary IDs cannot accumulate.
            self.trim_errors_locked()
            self.cv.notify_all()
        self.persist()
        return owned,default
    def accept_status(self,s):
        projected=dash_status(s,self.bridge.token)
        key=projected['vehicle'];stamp=int(time.time()*1000)
        payload=dash_cache_status_projection(projected,key,stamp)
        if payload is None:raise APIError('invalid_data')
        with self.cv:
            if not self.generation or key not in self.owners:return False
            self.statuses[key]={'cachedAt':stamp,'payload':payload}
            self.dirty.discard(key);self.errors.pop(key,None)
            self.pending.pop(key,None);self.post_control.discard(key)
            if self.default==key:
                self.errors.pop(DASH_CACHE_DEFAULT,None);self.pending.pop(DASH_CACHE_DEFAULT,None)
            self.cv.notify_all()
        self.persist()
        return True
    def accept_mileage(self,report):
        # Piggyback only a user-initiated already existing ride_stats query.
        # Exact owner and account generation; no extra mileage API call.
        digest=report.get('vehicle_key') if isinstance(report,dict) else None
        if not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest):return
        key=hmac.new(self.bridge.token.encode(),digest.encode(),hashlib.sha256).hexdigest()
        projected=ride_stats_total_projection(report)
        with self.cv:
            if not self.generation or key not in self.owners:return
            if projected:
                self.mileage[key]=dict(projected,rideStatsRaw=ride_report_fields(report))
            else:self.mileage.pop(key,None)
            self.cv.notify_all()
        self.persist()
    def historical_ride_stats(self):
        # Display-only; scope must still match current credentials and default
        # owned vehicle. Never use persisted statistics for safety admission.
        if self.binding()!=self.generation or self.auth_transition:return None
        with self.cv:
            if not self.generation or self.default not in self.owners:return None
            entry=self.mileage.get(self.default)
            projection=cached_mileage_projection(entry,int(time.time()*1000))
            if not projection:return None
            fields=ride_raw_values(entry.get('rideStatsRaw'))
            fields['mileage_total']=projection['mileageTotalRaw']
            model=next((v['model'] for v in self.list_entry['payload']['vehicles'] if v['vehicle']==self.default),'') if self.list_entry else ''
            stamp=dt.datetime.fromtimestamp(projection['mileageQueriedAt']/1000,dt.timezone.utc).isoformat()
        return '历史缓存 · 云端暂未更新\n'+format_ride_stats({'model':model,'queried_at':stamp,'data':{'items':[{'datas':fields}]}})
    def schedule_after_control(self,value):
        # Observer fires once per actual command attempt, never prepare,
        # blocked commit, duplicate receipt or UI action. Read-only GET only.
        digest=value.get('vehicle_key') if isinstance(value,dict) else None
        if not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest):return
        key=hmac.new(self.bridge.token.encode(),digest.encode(),hashlib.sha256).hexdigest()
        with self.cv:
            if not self.generation or key not in self.owners:return
            self.dirty.add(key)
            # The same dispatcher owns commands and refreshes; coalesce any
            # already queued status with this one bounded post-attempt read.
            if key not in self.pending and key not in self.active:
                if len(self.pending)>=DASH_REFRESH_QUEUE_LIMIT:
                    optional=next((k for k in self.pending if k not in self.post_control),None)
                    if optional is not None:self.pending.pop(optional,None)
                    elif len(self.pending)>=DASH_REFRESH_QUEUE_LIMIT+1:return
                self.pending[key]=time.monotonic()
            if key in self.pending:
                self.post_control.add(key)
                # Fresh 60-second bound from actual attempt, no infinite retry.
                self.pending[key]=time.monotonic()
                self.next_read=max(self.next_read,time.monotonic()+15);self.selection_available=False
                self.bridge.wake.set()
    def after_execute(self,vehicle,body):
        rid=body.get('request_id') if isinstance(body,dict) else None
        if not isinstance(rid,str) or not re.fullmatch(DASH_UUID,rid):return
        r=dash_diagnostic_get(self.bot.store,DASH_RECEIPT_PREFIX+rid)
        if isinstance(r,dict) and r.get('vehicle')==vehicle and r.get('state') in ('accepted','unknown'):
            with self.cv:self.dirty.add(vehicle)
    def trim_errors_locked(self):
        while len(self.errors)>64:self.errors.pop(next(iter(self.errors)))
    def entry_locked(self,key):
        target=self.default if key==DASH_CACHE_DEFAULT else key
        entry=self.list_entry if key==DASH_CACHE_LIST else self.statuses.get(target) if target in self.owners else None
        # Wall-clock rollback must never present a future cache timestamp as
        # valid/fresh. Refill from a new actual query instead.
        return entry if entry and entry['cachedAt']<=int(time.time()*1000) else None
    def refreshing_locked(self,key):
        target=self.default if key==DASH_CACHE_DEFAULT else key
        return key in self.pending or key in self.active or target in self.pending or target in self.active or (target is not None and target==self.default and (DASH_CACHE_DEFAULT in self.pending or DASH_CACHE_DEFAULT in self.active))
    def schedule_locked(self,key):
        if self.refreshing_locked(key):return True
        # Alias the default to its exact previously verified target when
        # available, so two UI routes coalesce into one physical refresh.
        target=self.default if key==DASH_CACHE_DEFAULT and self.default else key
        error=self.errors.get(key) or self.errors.get(target)
        if error and time.monotonic()<error[2]:return False
        if len(self.pending)>=DASH_REFRESH_QUEUE_LIMIT:return False
        if target in self.pending or target in self.active:return True
        self.pending[target]=time.monotonic()
        self.bridge.wake.set()
        return True
    def retry_delay_locked(self,key):
        target=self.default if key==DASH_CACHE_DEFAULT else key
        if key in self.active or target in self.active or (target==self.default and DASH_CACHE_DEFAULT in self.active):return 2
        if self.selection_available and key!=DASH_CACHE_LIST:return 2
        return max(2,math.ceil(self.next_read-time.monotonic()))
    def response_locked(self,key,initial_hit):
        entry=self.entry_locked(key)
        now=time.monotonic()
        target=self.default if key==DASH_CACHE_DEFAULT else key
        error=self.errors.get(key) or self.errors.get(target)
        if error and error[0] in (401,403) and now<error[2]:
            return error[0],{'error':error[1]},None
        if entry is not None:
            stale=int(time.time()*1000)-entry['cachedAt']>=DASH_CACHE_TTL_MS or target in self.dirty
            backoff=max(self.bot.retry_after,self.bot.niu.read_after)-now
            if stale and backoff<=0:self.schedule_locked(key)
            refreshing=self.refreshing_locked(key)
            data=dict(entry['payload'],cachedAt=entry['cachedAt'],cacheHit=initial_hit,refreshing=refreshing)
            if key!=DASH_CACHE_LIST:
                mileage=cached_mileage_projection(self.mileage.get(target),int(time.time()*1000))
                if mileage:data.update(mileage)
            retry=self.retry_delay_locked(key) if refreshing else None
            if backoff>0:
                data['refreshError']='upstream_retry'
                retry=max(1,math.ceil(backoff))
            if error and now<error[2]:
                data['refreshError']=error[1]
                if retry is None:retry=max(1,math.ceil(error[2]-now))
            return 200,data,retry
        if error and now<error[2] and not self.refreshing_locked(key):
            return error[0],{'error':error[1]},max(1,math.ceil(error[2]-now)) if error[0] in (429,503) else None
        backoff=max(self.bot.retry_after,self.bot.niu.read_after)-now
        if backoff>0:return 429,{'error':'upstream_retry'},max(1,math.ceil(backoff))
        self.schedule_locked(key)
        return None
    def read(self,path):
        if not self.bridge.runtime_valid():return 401,{'error':'upstream_auth'},None
        key=DASH_CACHE_LIST if path==DASH_LIST else DASH_CACHE_DEFAULT if path==DASH_PATH else path[len(DASH_PATH)+1:]
        with self.cv:
            if not self.generation or time.monotonic()>=self.expires:
                return (503,{'error':'refresh_pending'},2) if self.auth_transition else (401,{'error':'upstream_auth'},None)
            initial=self.entry_locked(key) is not None
            result=self.response_locked(key,initial)
            if result:return result
            deadline=time.monotonic()+DASH_COLD_WAIT
            while time.monotonic()<deadline:
                self.cv.wait(max(0,deadline-time.monotonic()))
                if not self.generation or time.monotonic()>=self.expires:
                    return (503,{'error':'refresh_pending'},2) if self.auth_transition else (401,{'error':'upstream_auth'},None)
                result=self.response_locked(key,False)
                if result:return result
            return 503,{'error':'refresh_pending'},self.retry_delay_locked(key)
    def refresh_one(self):
        self.sync_auth()
        with self.cv:
            if not self.generation or not self.pending:return False
            now=time.monotonic()
            for k in list(self.post_control):
                if k not in self.pending or now-self.pending[k]>=60:
                    self.pending.pop(k,None);self.post_control.discard(k)
            # Post-attempt display refresh is one optional GET sequence,
            # respects global upstream read cooldown/backoff; never resend.
            available=[k for k in self.pending if (now>=self.next_read or (self.selection_available and k!=DASH_CACHE_LIST)) and
                       (k not in self.post_control or now>=max(self.bot.retry_after,self.bot.niu.read_after,self.errors.get(k,(0,'',0))[2]))]
            if not available:return False
            key=next((k for k in available if k in self.post_control),available[0])
            proof=self.selection_proof if self.selection_available and key!=DASH_CACHE_LIST and key not in self.post_control else None
            self.pending.pop(key);self.post_control.discard(key);self.active.add(key)
            self.next_read=now+15;self.selection_available=False;self.selection_proof=None
        try:
            problem=self.bot.auth_problem()
            if problem:raise APIError(problem)
            if time.monotonic()<self.bot.retry_after:raise APIError('cloud_retry_wait')
            self.observing_refresh=True
            # The list->selected-status UI sequence may reuse one proof from
            # a real immediately preceding owner-list read, never disk or
            # expired/auth-changed evidence. Control does not consult this.
            if proof and proof[0]==self.generation and 0<=time.monotonic()-proof[1]<15:
                owned,default=proof[2],proof[3]
            else:
                items=self.bot.niu.query('/v5/scooter/list',timeout=DASH_REFRESH_READ_TIMEOUT).get('items')
                owned,default=self.accept_owners(items)
            if key==DASH_CACHE_LIST:
                self.bot.mark_success()
                with self.cv:
                    self.selection_available=True
                    self.selection_proof=(self.generation,time.monotonic(),owned,default)
                return True
            target=default if key==DASH_CACHE_DEFAULT else key
            if target not in owned:
                with self.cv:
                    self.errors[key]=(403,'vehicle_changed',time.monotonic()+60)
                    self.trim_errors_locked()
                self.bot.mark_success()
                return True
            sn,v=owned[target]
            snap=self.bot.niu.snapshot_for(sn,v,timeout=DASH_REFRESH_READ_TIMEOUT)
            if not isinstance(snap,dict) or snap.get('vehicle_key')!=vehicle_digest(sn):raise APIError('invalid_data')
            if not self.accept_status(snap):raise APIError('manual_authorization_required' if not self.generation else 'invalid_data')
            self.bot.mark_success()
            # Sharing raw current status only in dispatcher RAM, for the
            # configured Telegram vehicle. Raw location never enters SQLite.
            if default==target:
                self.bot.cache=snap;self.bot.last_query=time.monotonic()
            return True
        except APIError as ex:
            # Unknown transport/rate errors preserve last-good authorized UI
            # cache. A confirmed ownership loss or auth generation change
            # instead removes the appropriate projection.
            if ex.endpoint or ex.kind not in ('cloud_retry_wait','query_cooldown','cloud_read_paused'):
                self.bot.mark_failure(ex.kind,ex.status,ex.endpoint)
            self.sync_auth()
            auth=ex.kind in ('manual_authorization_required','auth_expired','refresh_failed','cloud_access_restricted')
            ownership=ex.kind in ('owner_required','vehicle_changed')
            rate=ex.kind in ('cloud_read_paused','cloud_rate_limited','query_cooldown','cloud_retry_wait') or ex.status==429
            code,error=(401,'upstream_auth') if auth else (403,'vehicle_changed') if ownership else (429,'upstream_retry') if rate else (503,'upstream_unavailable')
            with self.cv:
                if ownership:
                    # Only explicit owner rejection can reach here. Shape/
                    # target mismatch was classified invalid_data and retained.
                    if key==DASH_CACHE_LIST:
                        self.list_entry=None;self.owners.clear();self.default=None;self.statuses.clear();self.mileage.clear();self.dirty.clear();self.post_control.clear()
                    else:
                        target=self.default if key==DASH_CACHE_DEFAULT else key
                        self.statuses.pop(target,None);self.mileage.pop(target,None);self.owners.discard(target);self.dirty.discard(target);self.post_control.discard(target);self.pending.pop(target,None)
                        if self.list_entry:
                            p=self.list_entry['payload']
                            self.list_entry=dict(self.list_entry,payload=dict(p,vehicles=[v for v in p['vehicles'] if v['vehicle']!=target]))
                        if self.default==target:self.default=None
                if self.generation:
                    self.errors[key]=(code,error,max(time.monotonic()+15,self.bot.retry_after,self.bot.niu.read_after))
                    self.trim_errors_locked()
            if ownership:self.persist()
            return True
        except Exception:
            LOG.warning('Display refresh failed; preserving last verified projection')
            with self.cv:
                self.errors[key]=(503,'upstream_unavailable',time.monotonic()+60);self.trim_errors_locked()
            return True
        finally:
            self.observing_refresh=False
            with self.cv:self.active.discard(key);self.cv.notify_all()

class DashReadBridge:
    def __init__(self,token,port,control_tokens=None):
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}',token):raise ValueError('Dash 只读凭据格式错误')
        control_tokens=control_tokens or {}
        valid=isinstance(control_tokens,dict) and len(control_tokens)<=32 and all(isinstance(k,str) and re.fullmatch(r'[a-f0-9]{64}',k) and isinstance(t,str) and re.fullmatch(r'[A-Za-z0-9_-]{32,128}',t) and not hmac.compare_digest(t,token) for k,t in control_tokens.items())
        self.control_tokens=dict(control_tokens) if valid and len(set(control_tokens.values()))==len(control_tokens) else {}
        self.control=DashControlBridge(token,self.control_tokens) if self.control_tokens else None
        self.token=token;self.port=port;self.pending=queue.Queue(maxsize=1);self.control_pending=queue.Queue(maxsize=2);self.wake=threading.Event();self.display=None;self.file_signatures={};self.control_signatures={};self.server=None;self.last=None;self.vehicle_cache={};self.list_cache=None;self.next_read=0;self.list_selection_available=False
    @classmethod
    def configured(cls):
        raw=os.environ.get('NIU_DASH_READ_PORT')
        if not raw:return None
        if not raw.isdigit() or not 1024<=int(raw)<=65535:raise ValueError('Dash 只读端口无效')
        p=CFG.parent/'dash-read-token'
        if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:raise ValueError('Dash 只读凭据必须为 0600 私有文件')
        token=p.read_text().strip();control_tokens={}
        if os.environ.get('NIU_DASH_CONTROL')=='1':
            try:control_tokens=dash_control_tokens(CFG.parent/'dash-control-tokens')
            except (OSError,ValueError):LOG.warning('Dash 控车凭据缺失或无效，控车关闭；只读保留')
        bridge=cls(token,int(raw),control_tokens)
        # Normal service configuration is immutable until owner restart.
        # Detect externally replaced credentials/config and fail closed.
        bridge.file_signatures={f:bridge.file_signature(f) for f in (CFG,p) if f.exists()}
        bridge.control_signatures={key:(CFG.parent/'dash-control-tokens'/(key+'.token'),bridge.file_signature(CFG.parent/'dash-control-tokens'/(key+'.token'))) for key in control_tokens}
        return bridge
    @staticmethod
    def file_signature(path):
        try:
            st=path.stat()
            return (st.st_dev,st.st_ino,st.st_mtime_ns,st.st_size,st.st_mode&0o777) if not path.is_symlink() and path.is_file() else None
        except OSError:return None
    def runtime_valid(self,vehicle=None):
        if any(sig is None or self.file_signature(p)!=sig for p,sig in self.file_signatures.items()):return False
        if vehicle in self.control_signatures:
            p,sig=self.control_signatures[vehicle]
            if sig is None or self.file_signature(p)!=sig:return False
        return True
    def bind_dispatcher(self,bot):
        if self.display:return
        bot.dash_bridge=self
        self.display=DashDisplayCache(self,bot)
        bot.niu.observer=self.display.observe
        def committed(keys):
            if any(k in ('dash_control_policy','last_trial') for k in keys):self.display.sync_control()
        bot.store.after_commit=committed
        if self.control:self.control.runtime_allowed=self.runtime_valid
    def refresh_one(self):
        return self.display.refresh_one() if self.display else False
    def start(self):
        bridge=self
        class Server(ThreadingHTTPServer):
            daemon_threads=True
            limiter=threading.BoundedSemaphore(16)
            def process_request(self,request,addr):
                if not self.limiter.acquire(False):self.shutdown_request(request);return
                try:super().process_request(request,addr)
                except BaseException:self.limiter.release();raise
            def process_request_thread(self,request,addr):
                try:super().process_request_thread(request,addr)
                finally:self.limiter.release()
            def handle_error(self,*_):pass
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(8);super().setup()
            def log_message(self,*_):pass
            def control_request(self,method):
                match=DASH_CONTROL_PATH.fullmatch(self.path)
                if not match:return False
                vehicle,operation,receipt=match.groups()
                stage=dash_stage(operation)
                def rejected(code,error):
                    payload=dash_error_payload(error,stage)
                    if stage=='prepare':payload['sent']=False
                    self.reply(code,payload)
                if not bridge.control:
                    rejected(404,'control_disabled');return True
                token=bridge.control_tokens.get(vehicle)
                supplied=self.headers.get('Authorization','')
                if not token or not supplied.isascii() or not hmac.compare_digest(supplied,'Bearer '+token):
                    rejected(401,'control_auth');return True
                if (method=='GET')!=(operation in ('capabilities','result/'+(receipt or ''))):
                    rejected(405,'method_not_allowed');return True
                if bridge.display and not bridge.runtime_valid(vehicle):
                    rejected(403,'control_not_allowed');return True
                if bridge.display and operation=='capabilities':
                    code,body,retry=bridge.display.capability(vehicle)
                    self.reply(code,body,retry);return True
                payload=None
                if method=='POST':
                    try:
                        length=self.headers.get('Content-Length','')
                        if not re.fullmatch(r'[0-9]{1,4}',length) or not 0<int(length)<=4096 or self.headers.get('Transfer-Encoding') or self.headers.get_content_type()!='application/json':raise ValueError()
                        payload=json.loads(self.rfile.read(int(length)),object_pairs_hook=dash_unique_json)
                        if not isinstance(payload,dict):raise ValueError()
                    except (ValueError,OSError):
                        rejected(400,'invalid_request');return True
                job=(time.monotonic()+55,queue.Queue(maxsize=1),self.path,payload)
                self.enqueue(job,control=stage);return True
            def do_POST(self):
                if not self.control_request('POST'):self.reply(501,{'error':'method_not_allowed'})
            def do_GET(self):
                if self.control_request('GET'):return
                if self.path!=DASH_PATH and self.path!=DASH_LIST and not re.fullmatch(DASH_PATH+r'/[a-f0-9]{64}',self.path):self.reply(404,{'error':'not_found'});return
                expected='Bearer '+bridge.token
                supplied=self.headers.get('Authorization','')
                if not supplied.isascii() or not hmac.compare_digest(supplied,expected):
                    self.reply(401,{'error':'bridge_auth'});return
                if bridge.display:
                    code,body,retry=bridge.display.read(self.path);self.reply(code,body,retry);return
                job=(time.monotonic()+55,queue.Queue(maxsize=1),self.path)
                self.enqueue(job)
            def enqueue(self,job,control=False):
                error=dash_error_payload('busy',control,retry=15) if control else {'error':'busy'}
                if control=='prepare':error['sent']=False
                destination=bridge.control_pending if bridge.display and control else bridge.pending
                try:destination.put_nowait(job)
                except queue.Full:self.reply(429,error,15);return
                bridge.wake.set()
                try:code,body,retry=job[1].get(timeout=56)
                except queue.Empty:code,body,retry=503,error,15
                self.reply(code,body,retry)
            def reply(self,code,body,retry=None):
                try:
                    raw=json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
                    self.send_response(code);self.send_header('Content-Type','application/json')
                    self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(raw)))
                    if retry:self.send_header('Retry-After',str(retry))
                    self.end_headers();self.wfile.write(raw)
                except OSError:pass
        self.server=Server(('0.0.0.0',self.port),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True,name='niu-dash-read').start()
    def serve_one(self,bot):
        try:
            try:job=self.control_pending.get_nowait()
            except queue.Empty:job=self.pending.get_nowait()
            deadline,result=job[:2];path=job[2] if len(job)>2 else DASH_PATH
        except queue.Empty:return
        match=DASH_CONTROL_PATH.fullmatch(path)
        if time.monotonic()>=deadline:
            if match:
                stage=dash_stage(match.group(2))
                payload=dash_error_payload('control_execution_timeout',stage,['preflight_deadline'])
                if stage=='prepare':
                    payload['sent']=False
                    dash_prepare_audit(bot,match.group(1),job[3] if len(job)>3 else None,payload)
                result.put_nowait((409,payload,None))
            return
        if match:
            if not self.control:
                stage=dash_stage(match.group(2));payload=dash_error_payload('control_disabled',stage)
                if stage=='prepare':payload['sent']=False
                return result.put_nowait((404,payload,None))
            try:return self.control.serve(bot,match.groups(),job[3] if len(job)>3 else None,deadline,result)
            finally:
                if match.group(2)=='execute':
                    self.last=None;self.vehicle_cache.pop(match.group(1),None)
                    if self.display:self.display.after_execute(match.group(1),job[3] if len(job)>3 else None)
        try:
            problem=bot.auth_problem()
            if problem:raise APIError(problem)
            if time.monotonic()<bot.retry_after:raise APIError('cloud_retry_wait')
            now=time.monotonic()
            # The app may request every 60s; shared bridge cache limits upstream
            # requests to one per minute, while Telegram keeps its existing policy.
            if path==DASH_PATH:
                if self.last is None or now-self.last[0]>=60:
                    self.last=(now,dash_status(bot.snapshot(),self.token))
                result.put_nowait((200,self.last[1],None));return
            if path==DASH_LIST and self.list_cache and now-self.list_cache[0]<60:
                result.put_nowait((200,self.list_cache[1],None));return
            target=path[len(DASH_PATH)+1:] if path!=DASH_LIST else None
            cached=self.vehicle_cache.get(target)
            if target and cached and now-cached[0]<60:
                result.put_nowait((200,cached[1],None));return
            # Limit aggregate reads across cars, not just per identity. A manual
            # list followed by one selected status may bypass the short cooldown;
            # the owner list is still revalidated before telemetry.
            selection=target is not None and self.list_selection_available and self.list_cache is not None and now-self.list_cache[0]<60
            if now<self.next_read and not selection:
                result.put_nowait((429,{'error':'upstream_retry'},max(1,math.ceil(self.next_read-now))));return
            self.next_read=now+15;self.list_selection_available=False
            try:
                items=bot.niu.query('/v5/scooter/list').get('items')
                if not isinstance(items,list):raise APIError('invalid_data')
                owned={}
                for item in items:
                    if not isinstance(item,dict) or item.get('isMaster') is not True:continue
                    sn=item.get('sn_id') or item.get('sn')
                    if not isinstance(sn,str) or not sn:continue
                    key=dash_vehicle_id(sn,self.token)
                    if key in owned:raise APIError('invalid_data')
                    owned[key]=(sn,item)
                if not owned or len(owned)>32:raise APIError('owner_required')
                if path==DASH_LIST:
                    data={'schema':1,'vehicles':[{'vehicle':key,'model':text_value(item.get('sku_name')),'name':text_value(item.get('scooter_name'))} for key,(_,item) in owned.items()]}
                    self.list_cache=(now,data);self.list_selection_available=True;bot.mark_success()
                    result.put_nowait((200,data,None));return
                if target not in owned:
                    self.vehicle_cache.pop(target,None);result.put_nowait((403,{'error':'vehicle_changed'},None));return
                sn,item=owned[target]
                data=dash_status(bot.niu.snapshot_for(sn,item),self.token)
                if data['vehicle']!=target:raise APIError('owner_required')
                self.vehicle_cache[target]=(now,data)
                while len(self.vehicle_cache)>32:self.vehicle_cache.pop(next(iter(self.vehicle_cache)))
                bot.mark_success()
                result.put_nowait((200,data,None))
            except APIError as ex:
                bot.mark_failure(ex.kind,ex.status,ex.endpoint or '/v5/scooter/list');raise
        except APIError as ex:
            self.last=None;self.vehicle_cache.clear();self.list_cache=None;self.list_selection_available=False
            code=401 if ex.kind in ('manual_authorization_required','auth_expired','refresh_failed') else 403 if ex.kind in ('owner_required','cloud_access_restricted') else 429 if ex.kind in ('cloud_read_paused','cloud_rate_limited','query_cooldown','cloud_retry_wait') or ex.status==429 else 503
            retry=max(15,min(3600,math.ceil(max(bot.retry_after,bot.niu.read_after)-time.monotonic()))) if code in (429,503) else None
            result.put_nowait((code,{'error':'upstream_auth' if code in (401,403) else 'upstream_retry' if code==429 else 'upstream_unavailable'},retry))
        except Exception:
            self.last=None;self.vehicle_cache.clear();self.list_cache=None;result.put_nowait((503,{'error':'upstream_unavailable'},60))
    def close(self):
        if self.server:self.server.shutdown();self.server.server_close()

class TelegramPoller:
    """Single long-poll transport thread, never touches Niu or SQLite.

    At most one unacknowledged update enters the dispatcher. Poll offset
    advances only after dispatcher commits the handled update. No control
    callback is automatically replayed after an uncertain delivery.
    """
    def __init__(self,api,offset,wake):
        self.api=api;self.offset=offset;self.wake=wake
        self.pending=queue.Queue(maxsize=1);self.stop=threading.Event();self.thread=None
    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True,name='niu-telegram-poll')
        self.thread.start()
    def close(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(timeout=.2)
    def run(self):
        delay=2;verified=False
        while not self.stop.is_set():
            try:
                if not verified:
                    self.api('getMe',{});verified=True
                    LOG.info('Telegram Bot 验证成功')
                p={'timeout':30,'allowed_updates':['message','callback_query']}
                if self.offset is not None:p['offset']=self.offset
                updates=self.api('getUpdates',p)
                if not isinstance(updates,list):raise APIError('invalid_updates')
                failed=False
                for update in updates:
                    if self.stop.is_set():return
                    if not isinstance(update,dict) or type(update.get('update_id')) is not int:continue
                    uid=update['update_id']
                    if self.offset is not None and uid<self.offset:continue
                    ack=queue.Queue(maxsize=1)
                    while not self.stop.is_set():
                        try:self.pending.put((update,ack),timeout=.1);break
                        except queue.Full:continue
                    if self.stop.is_set():return
                    self.wake.set()
                    while not self.stop.is_set():
                        try:success,offset=ack.get(timeout=.1);break
                        except queue.Empty:continue
                    if self.stop.is_set():return
                    self.offset=offset
                    if not success:
                        # Dispatcher did not commit this update. Do not fetch
                        # later messages or acknowledge a discarded offset.
                        failed=True;break
                if failed:self.stop.wait(delay);delay=min(60,delay*2)
                else:
                    delay=2
                    # Real getUpdates blocks; avoid a busy loop if Telegram
                    # instantly returns an empty batch.
                    if not updates:self.stop.wait(.05)
            except APIError as ex:
                LOG.warning('Telegram transport request failed: %s (%s)',ex.kind,ex.status or '-')
                self.stop.wait(delay);delay=min(60,delay*2)
            except Exception:
                LOG.warning('Telegram transport unavailable')
                self.stop.wait(delay);delay=min(60,delay*2)
    def dispatch_one(self,bot):
        try:update,ack=self.pending.get_nowait()
        except queue.Empty:return False
        success=bot.dispatch_telegram_update(update)
        ack.put_nowait((success,bot.offset))
        return True

class Bot:
    def __init__(self,c,store,auth_cache=None,auto_refresh=False):
        self.auto_refresh=auto_refresh;self.c=c; self.store=store; self.niu=Niu(c,auth_cache); self.url='https://api.telegram.org/bot'+c['telegram_token']+'/'
        self.offset=store.get('offset'); self.last_query=0; self.cache=None
        self.report_cache={};self.report_retry={}
        self.control_session=secrets.token_hex(12);self.resolve_prompt=None
        self.next_probe=0;self.retry_after=0;self.started=utc_now();self.alert_retry={};self.verified=False;self.read_failure_streak=0
        previous=store.get('cloud_health')
        if isinstance(previous,dict) and isinstance(previous.get('state'),str) and transient_read_error(previous['state'],previous.get('status')):
            end=previous.get('retry_until');count=previous.get('consecutive_failures');wall=time.time()
            steps=read_retry_steps(previous['state'],previous.get('status'))
            if type(end) in (int,float) and -86400<end-wall<=steps[-1]+1 and type(count) is int and 1<=count<=len(steps):
                self.retry_after=time.monotonic()+max(0,end-wall);self.next_probe=self.retry_after;self.read_failure_streak=count
    def api(self,method,params):
        if method not in ('getUpdates','sendMessage','getMe','answerCallbackQuery','editMessageText','sendLocation'):raise APIError('telegram_method_not_allowed')
        r=http(self.url+method,'POST',params,timeout=45)
        if r.get('ok') is not True: raise APIError('telegram_error')
        return r.get('result')
    def auth_problem(self):
        if not self.niu.token and self.niu.refresh_result=='failed_or_interrupted':return 'refresh_failed'
        if time.monotonic()<self.niu.read_after:return 'cloud_read_paused'
        if not self.niu.token or time.monotonic()>=self.niu.expires:
            incident=self.store.get('auth_incident')
            if isinstance(incident,dict) and incident.get('kind')=='cloud_access_restricted':return 'cloud_access_restricted'
            return 'manual_authorization_required'
        return None
    def mark_failure(self,kind,status=None,endpoint=None):
        self.cache=None;self.report_cache.clear();self.verified=False
        record={'state':kind,'checked_at':utc_now()}
        if type(status) is int:record['status']=status
        if endpoint in READ_ENDPOINTS:record['endpoint']=endpoint
        if transient_read_error(kind,status):
            steps=read_retry_steps(kind,status)
            self.read_failure_streak=min(self.read_failure_streak+1,len(steps))
            delay=steps[self.read_failure_streak-1]
            record.update(retry_until=time.time()+delay,consecutive_failures=self.read_failure_streak)
        else:
            self.read_failure_streak=0;delay=FAILURE_RETRY
        self.store.set('cloud_health',record);self.store.set('cloud_last_failure',record)
        self.retry_after=time.monotonic()+delay;self.next_probe=self.retry_after
        LOG.warning('云端读取/状态异常：%s (%s)，接口 %s，读取退避 %s 秒',kind,status if type(status) is int else '-',READ_ENDPOINTS.get(endpoint,'未知'),delay)
        if kind in AUTH_ALERTS:
            existing=self.store.get('auth_incident')
            if not isinstance(existing,dict) or existing.get('kind')!=kind:
                self.store.set('auth_incident',{'kind':kind,'sent':[]})
        elif self.auth_problem() is None:self.store.set('auth_incident',None)
    def mark_success(self):
        now=utc_now();self.verified=True;self.read_failure_streak=0
        self.store.set('cloud_health',{'state':'ok','checked_at':now})
        self.store.set('cloud_last_success',now)
        self.store.set('auth_incident',None)
        self.alert_retry={k:v for k,v in self.alert_retry.items() if k[0]!='auth_incident'}
        self.retry_after=0;self.next_probe=time.monotonic()+PROBE_INTERVAL
        notice=self.store.get('refresh_notice')
        if isinstance(notice,dict) and notice.get('attempt')==self.niu.last_refresh_at and notice.get('verified') is False:self.store.set('refresh_notice',dict(notice,verified=True))
    def snapshot(self):
        problem=self.auth_problem()
        if problem:
            self.mark_failure(problem);raise APIError(problem)
        now=time.monotonic()
        if now<self.retry_after:raise APIError('cloud_retry_wait')
        if self.cache is None and self.last_query and now-self.last_query<15:raise APIError('query_cooldown')
        if now-self.last_query>=15 or self.cache is None:
            self.cache=None;self.last_query=now
            try:self.cache=self.niu.snapshot()
            except APIError as ex:self.mark_failure(ex.kind,ex.status,ex.endpoint);raise
            self.mark_success()
        return self.cache
    def report_panel(self,action):
        # User-initiated optional reads only; no extra heartbeat requests.
        if action not in REPORT_ENDPOINTS:raise APIError('endpoint_not_allowed')
        problem=self.auth_problem()
        if problem:
            self.mark_failure(problem);raise APIError(problem)
        now=time.monotonic()
        def historical():
            bridge=getattr(self,'dash_bridge',None)
            return bridge.display.historical_ride_stats() if action=='ride_stats' and bridge and bridge.display and not self.auth_problem() else None
        if now<self.retry_after:
            saved=historical()
            if saved:return saved
            raise APIError('cloud_retry_wait')
        if now<self.report_retry.get(action,0):
            saved=historical()
            if saved:return saved
            raise APIError('report_retry_wait')
        cached=self.report_cache.get(action)
        if cached and now-cached[0]<REPORT_CACHE_SECONDS:return cached[1]
        self.report_cache.pop(action,None)
        try:report=self.niu.read_report(action)
        except APIError as ex:
            if ex.kind in AUTH_ALERTS or ex.endpoint!=REPORT_ENDPOINTS[action]:
                self.mark_failure(ex.kind,ex.status,ex.endpoint)
            else:
                # Optional endpoint errors must not disable ordinary status or alter control state.
                self.report_retry[action]=time.monotonic()+REPORT_FAILURE_SECONDS
                LOG.warning('扩展只读查询失败：%s (%s)，接口 %s',ex.kind,ex.status if type(ex.status) is int else '-',READ_ENDPOINTS[ex.endpoint])
            if transient_read_error(ex.kind,ex.status):
                saved=historical()
                if saved:return saved
            raise
        out=REPORT_FORMATTERS[action](report)
        self.report_retry.pop(action,None)
        self.report_cache[action]=(time.monotonic(),out)
        return out
    def maybe_auto_refresh(self):
        due=self.niu.auto_refresh_at() if self.auto_refresh else None
        now=time.monotonic()
        if due is None or time.time()<due or now<max(self.retry_after,self.niu.next_login,self.niu.read_after):return False
        # Fresh owner read before any authentication request: no refresh after rejection.
        try:self.niu.owner_vehicle()
        except APIError as ex:self.mark_failure(ex.kind,ex.status,ex.endpoint);return True
        # Discard cached vehicle response from previous auth generation.
        self.cache=None;self.report_cache.clear();self.verified=False
        self.niu.allow_refresh=True
        try:self.niu.refresh_once()
        except APIError as ex:
            LOG.warning('自动续期停止：%s (%s)',ex.kind,ex.status or '-')
            # Never retry an attempted authentication, including after a restart.
            self.mark_failure(self.auth_problem() or 'refresh_failed');return True
        # Unexpected short/unknown lifetimes or missing refresh token require manual review,
        # not a loop of authentication attempts.
        if self.niu.auto_refresh_at() is None:
            self.niu.refresh_result='review_required';self.niu.persist_auth()
        self.alert_retry={k:v for k,v in self.alert_retry.items() if k[0]!='refresh_notice'}
        self.store.set('refresh_notice',{'attempt':self.niu.last_refresh_at,'verified':False,'review':self.niu.refresh_result=='review_required','sent':[]})
        try:self.niu.owner_vehicle()
        except APIError as ex:self.mark_failure(ex.kind,ex.status,ex.endpoint)
        else:self.mark_success()
        return True
    def heartbeat(self):
        # Low-frequency owner read; credential renewal only via the gated scheduled path.
        # Never wake or control the vehicle, and never auto-submit a password.
        now=time.monotonic()
        if not self.maybe_auto_refresh():
            problem=self.auth_problem()
            if problem:
                incident=self.store.get('auth_incident')
                if not isinstance(incident,dict) or incident.get('kind')!=problem:self.mark_failure(problem)
            elif now>=self.next_probe and now>=self.retry_after:
                try:self.niu.owner_vehicle()
                except APIError as ex:self.mark_failure(ex.kind,ex.status,ex.endpoint)
                else:self.mark_success()
        self.notify_incident()
        self.notify_refresh()
    def send_notice(self,key,record,out):
        sent=record.get('sent',[])
        for owner in set(self.c['owner_ids']):
            retry_key=(key,owner)
            if owner in sent or time.monotonic()<self.alert_retry.get(retry_key,0):continue
            self.alert_retry[retry_key]=time.monotonic()+FAILURE_RETRY
            try:self.api('sendMessage',{'chat_id':owner,'text':out})
            except APIError as ex:LOG.warning('认证通知发送失败：%s (%s)',ex.kind,ex.status or '-');continue
            sent.append(owner)
            self.store.set(key,dict(record,sent=sent))
    def notify_incident(self):
        incident=self.store.get('auth_incident')
        if not isinstance(incident,dict) or incident.get('kind') not in AUTH_ALERTS or self.auth_problem()!=incident['kind']:return
        self.send_notice('auth_incident',incident,'⚠️ NIU Monitor 登录状态\n'+AUTH_ALERTS[incident['kind']]+'\n官方微信报警不由本服务负责。')
    def notify_refresh(self):
        notice=self.store.get('refresh_notice')
        if not isinstance(notice,dict) or notice.get('verified') is not True or notice.get('attempt')!=self.niu.last_refresh_at or self.auth_problem():return
        suffix='；续期条件异常，后续自动续期已暂停，请人工核对。' if notice.get('review') else '；后续按有效期自动安排。'
        self.send_notice('refresh_notice',notice,'NIU Monitor 自动续期成功\n新 Token 已通过云端车主验证'+suffix+'\n没有重新提交密码。')
    def health(self):
        state=self.store.get('cloud_health')
        problem=self.auth_problem()
        current=(AUTH_ALERTS[problem] if problem else
                 '本地 Token 有效；最近云端验证成功' if self.verified and isinstance(state,dict) and state.get('state')=='ok' and self.store.get('auth_incident') is None else
                 '本地 Token 有效；尚无本次有效验证或查询失败')
        now=time.monotonic()
        ttl=math.ceil(max(0,self.niu.expires-now)) if self.niu.token else 0
        failure=self.store.get('cloud_last_failure')
        last_failure=(read_error_label(failure.get('state'),failure.get('status'))+' · '+local_time(failure.get('checked_at'))) if isinstance(failure,dict) and isinstance(failure.get('state'),str) else '暂无记录'
        return '\n'.join(['NIU Monitor '+VERSION+' · 服务状态',
            'Telegram：运行中','小牛：'+current,
            'Token 本地剩余：'+str(ttl//60)+' 分 '+str(ttl%60)+' 秒',
            '有效期来源：'+expiry_label(self.niu.expiry_source),
            '续期凭据：'+('已保存' if self.niu.refresh_available() else '不可用'),
            '自动续期：'+('已开启' if self.auto_refresh else '关闭'),
            '计划续期：'+(local_time(self.niu.auto_refresh_at())+'（北京时间）' if self.auto_refresh and self.niu.auto_refresh_at() else '暂无计划／需人工核对'),
            '最近续期尝试：'+local_time(self.niu.last_refresh_at)+'（北京时间）',
            '请求暂停剩余：'+str(math.ceil(max(0,self.niu.read_after-now,self.retry_after-now)))+' 秒',
            '最近云端成功：'+local_time(self.store.get('cloud_last_success'))+'（北京时间）',
            '最近失败：'+last_failure+(' · '+READ_ENDPOINTS[failure['endpoint']] if isinstance(failure,dict) and failure.get('endpoint') in READ_ENDPOINTS else ''),
            '过去60分钟本进程上游读取次数（不含登录/控车写入）：'+str(sum(self.niu.read_counts().values())),
            *[f'  {source} · {READ_ENDPOINTS.get(path,path)}：{count}' for (source,path),count in sorted(self.niu.read_counts().items())],
            '云端检查：低频只读；自动密码登录关闭',
            '车辆控制：'+('现场菜单已启用（关机试验）' if any(menu_control_policy(self.store,self.niu,o) for o in self.c['owner_ids']) else '现场单次授权试验'),'本次启动：'+local_time(self.started)+'（北京时间）',
            '本页不主动请求小牛云端。'])
    def control_rows(self):
        if unresolved_trial(self.store):return []
        start=[{'text':'开机','callback_data':'ctl:begin:acc-on'},{'text':'打开座桶','callback_data':'ctl:begin:seat'}]
        stop=[{'text':'关机试验','callback_data':'ctl:begin:acc-off'}]
        # Presentation only. Unknown/old data must not be interpreted as a permission.
        snap=self.cache
        if isinstance(snap,dict) and isinstance(snap.get('data'),dict):
            age=telemetry_age(snap)
            if age is not None and 0<=age<=TRIAL_MAX_AGE and boolean(snap['data'].get('isConnected'),'yes','no')=='yes':
                power=boolean(snap['data'].get('isAccOn'),'yes','no')
                if power=='yes':return [stop]
                if power=='no':return [start]
        return [start,stop]
    def menu_for(self,owner):
        if not menu_control_policy(self.store,self.niu,owner):return MENU
        return {'inline_keyboard':MENU['inline_keyboard'][:-1]+[[{'text':'⚙️ 服务状态','callback_data':'health'},{'text':'🔑 控车','callback_data':'control'}]]+self.control_rows()+[[{'text':'最近控车诊断','callback_data':'trial'}]]}
    def reply_panel(self,chat_id,out,msg=None):
        params={'chat_id':chat_id,'text':out,'reply_markup':self.menu_for(chat_id)}
        try:
            if msg is not None and type(msg.get('message_id')) is int:
                if msg.get('text')==out and msg.get('reply_markup')==params['reply_markup']:return
                try:self.api('editMessageText',dict(params,message_id=msg['message_id']));return
                except APIError as ex:
                    if ex.status!=400:raise
                    LOG.info('旧车况消息无法编辑，改为发送新面板')
            self.api('sendMessage',params)
        except APIError as ex:
            LOG.warning('只读面板发送失败：%s (%s)',ex.kind,ex.status or '-')
            raise APIError('telegram_panel_delivery_failed',ex.status) from None
    def action(self,action,chat_id,msg=None):
        if action not in ACTIONS:return
        if action=='health':self.reply_panel(chat_id,self.health(),msg);return
        if action=='control':self.control_panel(chat_id);return
        if action=='trial':self.reply_panel(chat_id,trial_details(self.store.get('last_trial')),msg);return
        loc=None
        try:
            if action in REPORT_ENDPOINTS:out=self.report_panel(action)
            else:
                snap=self.snapshot()
                if action=='location':
                    loc=location_info(snap)
                    out=loc[0] if loc else '📍 暂无有效定位或 GPS 时间，未发送地图。'
                elif action=='service':out=format_service(snap)
                elif action=='details':out=format_status(snap)
                else:out=format_panel(snap)
        except APIError as ex:
            if ex.kind=='cloud_retry_wait':out='云端暂时无法读取，约 '+str(math.ceil(max(0,self.retry_after-time.monotonic())))+' 秒后恢复查询尝试。'
            elif ex.kind=='report_retry_wait':out=READ_ENDPOINTS[REPORT_ENDPOINTS[action]]+'暂时无法读取，约 '+str(math.ceil(max(0,self.report_retry.get(action,0)-time.monotonic())))+' 秒后可主动查询。其他功能不受此扩展接口退避影响。'
            elif action in REPORT_ENDPOINTS and ex.kind not in AUTH_ALERTS:
                out=READ_ENDPOINTS[REPORT_ENDPOINTS[action]]+'暂时无法获取（'+read_error_label(ex.kind,ex.status)+'）。请稍后再试；基础车况可通过 /status 查询。'
            else:out=AUTH_ALERTS.get(ex.kind,'暂时无法查询车辆（'+read_error_label(ex.kind,ex.status)+'）。请稍后再试。')
        self.reply_panel(chat_id,out,None if loc else msg)
        if loc:self.api('sendLocation',{'chat_id':chat_id,'latitude':loc[1],'longitude':loc[2]})
    def control_reply(self,owner,text,buttons=None):
        try:self.api('sendMessage',{'chat_id':owner,'text':text,'reply_markup':{'inline_keyboard':buttons} if buttons else self.menu_for(owner)})
        except APIError as ex:
            LOG.warning('控车消息发送失败：%s (%s)',ex.kind,ex.status or '-')
            raise APIError('control_telegram_delivery_failed',ex.status) from None
    def control_panel(self,owner):
        previous=self.store.get('last_trial')
        policy=menu_control_policy(self.store,self.niu,owner)
        if unresolved_trial(self.store):
            text='上次'+CONTROL_LABELS.get(previous.get('action'),'控车')+'结果待现场核对；不能重复发送。请恢复安全状态后处理未决记录。'
            if policy and self.can_resolve_menu(previous,owner,policy):
                nonce=secrets.token_hex(12)
                self.resolve_prompt=(owner,nonce,record_digest(previous),time.monotonic()+60)
                self.control_reply(owner,text+'\n仅在现场确认实际动作、车辆已恢复安全状态且没有待执行动作时解除记录。解除不是重新发送。',[[{'text':'现场已核对并恢复安全状态','callback_data':'ctl:resolve:'+nonce}]])
            else:self.control_reply(owner,text)
            return
        if policy:
            self.store.set('telegram_arm',None)
            self.control_reply(owner,'现场控车：请选择动作。关机仍为试验功能。',self.control_rows()+[[{'text':'最近控车诊断','callback_data':'trial'}]])
            return
        arm=active_arm(self.store,self.niu,owner,allow_expired_confirmation=True)
        if arm and arm['phase']=='confirm':
            # Explicit /control request starts a new read-only selection with a new nonce.
            arm=rearm_control(self.store,arm)
        if not arm:
            self.control_reply(owner,'控车试验默认关闭。请本人在车旁通过 VPS 为指定动作创建5分钟单次授权。')
            return
        label=CONTROL_LABELS[arm['action']]
        self.control_reply(owner,'现场控车试验：'+label+'\n授权到期：'+local_time(arm['expires_at'])+'（北京时间）\n仅限本人在车辆旁，停车稳固、无人骑乘、未充电。',[[{'text':label,'callback_data':'ctl:select:'+arm['nonce']}],[{'text':'取消授权','callback_data':'ctl:cancel:'+arm['nonce']}]])
    def can_resolve_menu(self,record,owner,policy):
        return isinstance(record,dict) and record.get('control_source')=='menu' and record.get('control_owner')==owner and record.get('vehicle_binding')==policy['vehicle'] and record.get('config_binding')==policy['binding']
    def control_callback(self,data,owner):
        if owner not in self.c['owner_ids']:return
        policy=menu_control_policy(self.store,self.niu,owner)
        if data.startswith('ctl:begin:'):
            action=data.split(':')[-1]
            if not policy or action not in CONTROL_LABELS:return
            if unresolved_trial(self.store):self.control_panel(owner);return
            now=time.time();nonce=secrets.token_hex(12)
            self.resolve_prompt=None
            self.store.set('telegram_arm',{'owner':owner,'action':action,'vehicle':policy['vehicle'],'binding':policy['binding'],'source':'menu','session':self.control_session,'created_at':now,'expires_at':now+TELEGRAM_ARM_SECONDS,'phase':'armed','nonce':nonce})
            self.control_callback('ctl:select:'+nonce,owner)
            return
        if data.startswith('ctl:resolve:'):
            prompt=self.resolve_prompt;self.resolve_prompt=None
            record=self.store.get('last_trial')
            if not policy or not prompt or prompt[0]!=owner or not secrets.compare_digest(prompt[1],data.split(':')[-1]) or time.monotonic()>=prompt[3] or not unresolved_trial(self.store) or not self.can_resolve_menu(record,owner,policy) or prompt[2]!=record_digest(record):
                self.control_reply(owner,'核对按钮失效；请重新打开控车菜单。');return
            record['result']='manually_resolved';self.store.set('last_trial',record)
            self.control_reply(owner,'已记录本人现场核对并恢复安全状态；未发送控制指令。')
            return
        match=re.fullmatch(r'ctl:(select|confirm|cancel):([0-9a-f]{24})',data)
        if not match:return
        phase,nonce=match.groups()
        arm=active_arm(self.store,self.niu,owner,'confirm' if phase=='confirm' else 'armed' if phase=='select' else None)
        if not arm or not secrets.compare_digest(arm['nonce'],nonce) or arm.get('source')=='menu' and (not policy or arm.get('session')!=self.control_session or arm['vehicle']!=policy['vehicle']):
            self.control_reply(owner,'本次按钮已过期、已使用或无效；本次点击未发送控制指令。请重新发送 /control 查看当前状态。');return
        if phase=='cancel':
            self.store.set('telegram_arm',None)
            self.control_reply(owner,'已取消现场控制授权，未发送指令。');return
        # Consume the current nonce before any network call. Old messages cannot re-arm a trial.
        self.store.set('telegram_arm',None)
        try:
            if self.auth_problem():raise APIError(self.auth_problem())
            if time.monotonic()<self.retry_after:raise APIError('cloud_retry_wait')
            if unresolved_trial(self.store):raise APIError('previous_trial_unresolved')
            if phase=='select':
                message='正在只读核对车辆状态。所有动作均需30秒内真实上报；仅上报过期且其余条件明确时有限复核，尚未发送控制指令。'
                self.control_reply(owner,message)
                preflight_start=time.monotonic()
                snap,checks=telegram_preflight(self.niu,arm)
                LOG.info('控车 %s 初次核验 %.2f 秒 / %s 次真实只读',arm['action'],time.monotonic()-preflight_start,checks)
                data_age=telemetry_age(snap)
                if arm['expires_at']<=time.time():raise APIError('trial_confirmation_expired')
                arm=dict(arm,phase='confirm',nonce=secrets.token_hex(12))
                label=CONTROL_LABELS[arm['action']]
                safety={'seat':'确认车锁已锁定、未通电、座桶已关闭且活动范围安全。','acc-on':'确认车锁已锁定、未通电、座桶已关闭，不触碰油门。','acc-off':'确认已通电且静止。'}[arm['action']]
                freshness=f'（本阶段真实只读 {checks} 次）'
                delivery_start=time.monotonic()
                expiry_hint='60秒内确认，执行前再次复核。' if arm.get('source')=='menu' else f'消息送达后最多60秒内确认（不超过授权到期 {local_time(arm["expires_at"])}），执行前再次复核。'
                self.control_reply(owner,f'确认{label}？\n车辆上报：{data_age:.1f} 秒前{freshness}。\n本人必须仍在车旁，亲眼确认停车稳固、无人骑乘、未充电、周围安全。{safety}\n{expiry_hint}',[[{'text':'本人在车旁，确认'+label,'callback_data':'ctl:confirm:'+arm['nonce']}],[{'text':'取消','callback_data':'ctl:cancel:'+arm['nonce']}]])
                now=time.time();expires=min(arm['expires_at'],now+TELEGRAM_CONFIRM_SECONDS)
                LOG.info('控车 %s 确认消息发送 %.2f 秒；可用确认窗口 %.1f 秒',arm['action'],time.monotonic()-delivery_start,max(0,expires-now))
                if expires<=now:raise APIError('trial_confirmation_expired')
                self.store.set('telegram_arm',dict(arm,confirmed_until=expires))
                return
            # This callback is the final explicit on-site confirmation. No future queued control.
            observed=[]
            bridge=getattr(self,'dash_bridge',None)
            legacy_key=hmac.new(bridge.token.encode(),arm['vehicle'].encode(),hashlib.sha256).hexdigest() if bridge and bridge.runtime_valid() else None
            record=telegram_control_once(self.niu,arm,self.store,on_observed=observed.append,legacy_vehicle_key=legacy_key)
            self.cache=observed[0] if observed else None
            self.last_query=time.monotonic() if observed else 0
            desc={'cloud_observed':'云端已观测到目标 ACC 状态，仍需现场核对。','ack_unverified':'云端已应答，实际动作仍需现场确认。','uncertain':'结果不明确，不得重发。'}[record['result']]
            details=('\n'+format_panel(observed[0]) if observed else '') if arm.get('source')=='menu' else trial_command_report(record)+trial_readback_report(record)
            self.control_reply(owner,CONTROL_LABELS[arm['action']]+'：'+desc+'\n请求耗时 '+str(record['http_elapsed_seconds'])+' 秒。'+details+(('\n现场核对并恢复安全状态后，打开控车菜单解除未决记录。' if arm.get('source')=='menu' else '\n请恢复安全状态后，在 VPS 使用 trial-resolve 清除未决记录。') if record['result']!='cloud_observed' else ''))
        except APIError as ex:
            if ex.kind=='control_telegram_delivery_failed':
                if phase=='select':rearm_control(self.store,arm)
                raise
            if ex.kind not in CONTROL_REJECTIONS and ex.kind not in ('cloud_retry_wait','query_cooldown'):
                self.mark_failure(ex.kind,ex.status,ex.endpoint)
            retry=ex.kind in ('trial_confirmation_expired','control_execution_timeout') and rearm_control(self.store,arm)
            reason=CONTROL_REJECTIONS.get(ex.kind,AUTH_ALERTS.get(ex.kind,read_error_label(ex.kind,ex.status)))
            if ex.kind=='cloud_retry_wait':
                failure=self.store.get('cloud_last_failure')
                reason+='，剩余 '+str(math.ceil(max(0,self.retry_after-time.monotonic())))+' 秒'
                if isinstance(failure,dict):reason+='；最近失败：'+read_error_label(failure.get('state'),failure.get('status'))
            if ex.endpoint in READ_ENDPOINTS:reason+=' · '+READ_ENDPOINTS[ex.endpoint]
            if isinstance(ex,DashControlError):
                labels=control_reason_text(ex.reasons)
                if labels:reason+='；'+labels
                if ex.age_seconds is not None:reason+=f'；车辆上报年龄 {ex.age_seconds:.1f} 秒（要求≤30秒）'
                if type(ex.fresh_checks) is int:reason+=f'；本阶段真实只读 {ex.fresh_checks} 次'
                if ex.retry_after is not None:reason+=f'；约 {math.ceil(ex.retry_after)} 秒后可重新主动尝试'
            if reason=='未分类错误' and re.fullmatch(r'[a-z_]{1,64}',ex.kind):reason+='（'+ex.kind+'）'
            self.control_reply(owner,'本次试验已停止（'+reason+'）。不会自动重发。'+('\n未发送车辆指令；仍在车旁时重新发送 /control。' if retry else ''))
    def handle(self,update):
        callback=update.get('callback_query')
        if isinstance(callback,dict):
            msg=callback.get('message');data=callback.get('data');qid=callback.get('id')
            if not isinstance(msg,dict) or not allowed({'from':callback.get('from'),'chat':msg.get('chat')},self.c['owner_ids']):return
            if not isinstance(qid,str) or not isinstance(data,str) or (data not in ACTIONS and not re.fullmatch(r'ctl:(select|confirm|cancel|resolve):[0-9a-f]{24}|ctl:begin:(seat|acc-on|acc-off)',data)) or type(msg.get('message_id')) is not int:return
            try:self.api('answerCallbackQuery',{'callback_query_id':qid})
            except APIError as ex:
                # Expired callback IDs must not cause endless replay after restart.
                if data.startswith('ctl:'):
                    LOG.warning('控车按钮应答失败：%s (%s)，不执行本次点击',ex.kind,ex.status or '-')
                    return
                if ex.status==400:return
                raise
            if data.startswith('ctl:'):self.control_callback(data,msg['chat']['id'])
            else:self.action(data,msg['chat']['id'],msg)
            return
        msg=update.get('message')
        if not isinstance(msg,dict) or not allowed(msg,self.c['owner_ids']):return
        cmd=msg.get('text','').strip().split(maxsplit=1)[0] if isinstance(msg.get('text'),str) and msg['text'].strip() else ''
        if cmd in COMMANDS:self.action(COMMANDS[cmd],msg['chat']['id'])
    def dispatch_telegram_update(self,update):
        uid=update['update_id']
        if self.offset is not None and uid<self.offset:return True
        callback=update.get('callback_query')
        data=callback.get('data') if isinstance(callback,dict) else None
        control=isinstance(data,str) and data.startswith('ctl:')
        try:self.handle(update)
        except APIError as ex:
            if ex.kind=='control_telegram_delivery_failed' or control:
                LOG.warning('控车消息送达不明，跳过本次 Telegram 更新，不重放；实际结果以未决记录和现场核对为准')
            elif ex.kind=='telegram_panel_delivery_failed':
                LOG.warning('只读面板未送达，跳过本次更新；可重新发送查询或 /trial')
            elif ex.status in (400,403):
                LOG.warning('Telegram 单条消息拒绝（%s），跳过该请求',ex.status)
            else:
                LOG.warning('Telegram update unavailable: %s (%s)',ex.kind,ex.status or '-')
                return False
        # A crash or SQLite failure here must not acknowledge an uncommitted
        # offset. Existing nonce consumption and pending receipt are durable.
        self.store.set('offset',uid+1);self.offset=uid+1
        return True
    def run(self):
        bridge=DashReadBridge.configured()
        if bridge:
            bridge.bind_dispatcher(self)
            bridge.start()
        try:self.run_loop(bridge)
        finally:
            if bridge:bridge.close()
    def run_loop(self,bridge=None,stop_event=None):
        # This thread owns Store and *every* NIU upstream operation. Telegram
        # getUpdates remains a 30s long poll in its own transport thread.
        stop_event=stop_event or threading.Event()
        wake=bridge.wake if bridge else threading.Event()
        poller=TelegramPoller(self.api,self.offset,wake);poller.start()
        LOG.info('NIU dispatcher started; %s','现场控车菜单已启用' if any(menu_control_policy(self.store,self.niu,o) for o in self.c['owner_ids']) else '控制默认关闭，仅本地单次授权')
        next_heartbeat=0
        try:
            while not stop_event.is_set():
                # One request from each bounded lane per iteration: actual
                # authorization/control, one Telegram update, one UI refresh.
                # No lane can bypass the same dispatcher/unknown receipt guard.
                if bridge:
                    with self.niu.read_scope('dash_control'):bridge.serve_one(self)
                with self.niu.read_scope('telegram'):poller.dispatch_one(self)
                if bridge:
                    with self.niu.read_scope('dash_display'):bridge.refresh_one()
                if time.monotonic()>=next_heartbeat:
                    next_heartbeat=time.monotonic()+15
                    try:
                        with self.niu.read_scope('heartbeat'):self.heartbeat()
                    except APIError as ex:LOG.warning('Health check failed: %s (%s)',ex.kind,ex.status or '-')
                wake.wait(.1);wake.clear()
        finally:poller.close()

# Experimental local-only trial. Never registered as a Telegram action.
# Protocol reference: scythk/home-assistant-niu-component, custom_components/niu/api.py.
# API 0/HTTP 200 is acknowledgment, not proof of physical actuation.
TRIAL_COMMANDS={'acc-on':'acc_on','acc-off':'acc_off','seat':'cushion_lock_on'}
TRIAL_MAX_AGE=30
def confirm_keyword(keyword):
    answer=input(f'请手动输入英文确认口令 {keyword} 后按回车（其他输入取消）：\n> ').strip()
    if not answer.isascii() or answer.upper()!=keyword:raise APIError('trial_cancelled')

def control_reasons(s,action=None,now=None):
    m=s['data']; stamp=parse_time(m.get('infoTimestamp')); now=now or dt.datetime.now(dt.timezone.utc)
    reasons=[]
    if not stamp or not 0<=(now-stamp).total_seconds()<=TRIAL_MAX_AGE:reasons.append('上报时间超过30秒或无有效时间')
    if boolean(m.get('isConnected'),'yes','no')!='yes':reasons.append('车辆在线未确认')
    if numeric(m.get('nowSpeed'))!=0:reasons.append('车辆静止未确认')
    if boolean(m.get('isCharging'),'yes','no')!='no':reasons.append('未确认停止充电')
    power=boolean(m.get('isAccOn'),'yes','no')
    if power=='未知':reasons.append('ACC状态未知')
    if action=='acc-on' and power!='no':reasons.append('开机试验要求当前未通电')
    if action=='acc-off' and power!='yes':reasons.append('关机试验要求当前已通电且静止')
    if action=='seat' and power!='no':reasons.append('座桶试验要求车辆未通电')
    return reasons

def control_report(s):
    m=s['data']; lines=['NIU Monitor '+VERSION+' 控车前置检查（只读）','车辆：'+text_value(s.get('model')),'上报：'+local_time(m.get('infoTimestamp')),'数据年龄：'+age_text(s.get('queried_at'),m.get('infoTimestamp')),'速度：'+number(m.get('nowSpeed'))+' km/h','在线：'+boolean(m.get('isConnected'),'是','否'),'充电：'+boolean(m.get('isCharging'),'是','否'),'ACC：'+boolean(m.get('isAccOn'),'已通电','未通电'),'座桶锁原始状态：'+text_value(m.get('is_cushion_lock_on'))]
    for action in TRIAL_COMMANDS:
        reasons=control_reasons(s,action)
        lines.append(action+'：'+('；'.join(reasons) if reasons else '前置条件满足（仍需本人在车旁确认）'))
    return '\n'.join(lines)

def watch_telemetry(api, samples=5):
    """Bounded read-only observation; never wake the ECU, authenticate or control it."""
    if type(samples) is not int or not 1<=samples<=5:raise ValueError('观察次数必须为1至5')
    sn,v=api.owner_vehicle()
    print('车辆上报观察（只读，最多5次车况查询，间隔15秒）',flush=True)
    print('只使用现有 Token；遇到错误立即停止，不自动重试。',flush=True)
    prev=None;valid_count=0;advance_count=0;fresh_count=0
    for i in range(samples):
        if i:time.sleep(15)
        snap=api.snapshot_for(sn,v);m=snap['data']
        queried=parse_time(snap.get('queried_at'));stamp=parse_time(m.get('infoTimestamp'))
        age=(queried-stamp).total_seconds() if queried and stamp else None
        if age is None or age<0:
            timing='无有效上报时间';change='未知'
        else:
            valid_count+=1
            timing=f'{age:.1f} 秒'+('（30秒内）' if age<=TRIAL_MAX_AGE else '（数据较旧）')
            if age<=TRIAL_MAX_AGE:fresh_count+=1
            change='初次样本' if prev is None else '已更新' if stamp>prev else '时间未变' if stamp==prev else '时间倒退'
            if prev is not None and stamp>prev:advance_count+=1
            prev=stamp
        print(f'[{i+1}/{samples}] 查询 {local_time(snap.get("queried_at"))} | 上报 {local_time(m.get("infoTimestamp"))} | 年龄 {timing} | {change} | 在线 {boolean(m.get("isConnected"),"是","否")} | ACC {boolean(m.get("isAccOn"),"通电","未通电")}',flush=True)
    print(f'观察结束：有效样本 {valid_count}/{samples}；上报时间推进 {advance_count} 次；30秒内样本 {fresh_count} 次。',flush=True)
    print('时间推进仅表示云端收到较新的上报，不能证明查询本身触发了唤醒。未发送控制指令。',flush=True)

# Static APK clues only. These fields are diagnostic; none is a success criterion.
COMMAND_ID_FIELDS=('cmdId','cmd_id','commandId','command_id')
COMMAND_STATE_FIELDS=('cmdStatus','cmd_status','cmdState','cmd_state','commandStatus','command_status','commandResult','command_result')
COMMAND_STATE_WORDS=frozenset(('success','failed','failure','pending','queued','accepted','sent','executing','executed','timeout','cancelled','canceled','unknown','ok','error','done'))

def command_field_type(value):
    return {dict:'object',list:'array',str:'string',int:'integer',bool:'boolean',float:'number',type(None):'null'}.get(type(value),'other')

def inspect_command_fields(response):
    """Inspect only fixed paths/keys, never persist identifiers or raw payloads."""
    if not isinstance(response,dict):return {'data_type':'unknown','fields':[]}
    data=response.get('data')
    scopes=[('root',response)]
    if isinstance(data,dict):scopes.append(('data',data))
    elif isinstance(data,list):
        scopes.extend((f'data[{i}]',x) for i,x in enumerate(data[:3]) if isinstance(x,dict))
    fields=[]
    for path,obj in scopes:
        for key in COMMAND_ID_FIELDS+COMMAND_STATE_FIELDS:
            if key not in obj:continue
            val=obj[key];item={'path':path,'field':key,'type':command_field_type(val)}
            if key in COMMAND_STATE_FIELDS:
                if type(val) is bool or type(val) is int and -99999<=val<=99999:item['value']=val
                elif isinstance(val,str) and (re.fullmatch(r'-?[0-9]{1,5}',val) or val.lower() in COMMAND_STATE_WORDS):item['value']=val.lower()
            fields.append(item)
    return {'data_type':command_field_type(data) if 'data' in response else 'absent','fields':fields}

def trial_command_report(record):
    diag=record.get('command_diagnostic')
    if not isinstance(diag,dict):return ''
    status=record.get('command_status')
    pieces=[f'云端业务状态：{status if type(status) is int else "未知"}（不代表车辆执行成功）',f'应答 data 类型：{diag["data_type"]}']
    fields=diag['fields']
    if not fields:pieces.append('已检查范围未发现已知命令 ID / 状态字段。')
    else:
        for f in fields[:12]:
            value=f.get('value')
            suffix=(' = '+str(value)) if 'value' in f else '（不显示内容）'
            pieces.append(f'{f["path"]}.{f["field"]}：{f["type"]}{suffix}')
        if len(fields)>12:pieces.append(f'其余 {len(fields)-12} 个已识别字段见本地诊断记录。')
    return '\n'+'\n'.join(pieces)

def observe_trial_acc(api,sn,v,before,record,store):
    """Same bounded read-only observation for both control entry points."""
    target='yes' if record['action']=='acc-on' else 'no'
    record['readback']=[]
    for i in range(3):
        time.sleep(5)
        started=time.monotonic()
        try:post=api.snapshot_for(sn,v)
        except APIError as ex:
            sample={'sample':i+1,'error':ex.kind,'http_status':ex.status,'elapsed_seconds':round(time.monotonic()-started,3)}
            record['readback'].append(sample);store.set('last_trial',record)
            LOG.info('控车回读 %s 第%d次：%s (%s)',record['action'],i+1,ex.kind,ex.status or '-')
            break
        m=post['data'];stamp=parse_time(m.get('infoTimestamp'));now=dt.datetime.now(dt.timezone.utc)
        age=(now-stamp).total_seconds() if stamp else None
        movement='invalid' if not stamp or not before else 'newer' if stamp>before else 'same' if stamp==before else 'older'
        acc=boolean(m.get('isAccOn'),'yes','no')
        online=boolean(m.get('isConnected'),'yes','no')
        speed=numeric(m.get('nowSpeed'))
        sample={'sample':i+1,'timestamp_relation':movement,'age_seconds':round(age,1) if age is not None else None,'acc':acc,'online':online,'stationary':speed==0 if speed is not None else None,'elapsed_seconds':round(time.monotonic()-started,3)}
        record['readback'].append(sample)
        if movement=='newer' and age is not None and 0<=age<=TRIAL_MAX_AGE and online=='yes' and speed==0 and acc==target:
            record['result']='cloud_observed'
        store.set('last_trial',record)
        LOG.info('控车回读 %s 第%d次：ACC=%s 时间=%s 年龄=%s 在线=%s 静止=%s',record['action'],i+1,acc,movement,sample['age_seconds'],online,sample['stationary'])
        if record['result']=='cloud_observed':return post

def trial_readback_report(record):
    rows=record.get('readback')
    if not isinstance(rows,list) or not rows:return ''
    result=[]
    for row in rows:
        if 'error' in row:
            result.append(f'第{row["sample"]}次：读取失败（{read_error_label(row["error"],row.get("http_status"))}）')
        else:
            acc={'yes':'已通电','no':'未通电'}.get(row.get('acc'),'未知')
            stamp={'newer':'新上报','same':'时间未变','older':'时间倒退','invalid':'无效时间'}.get(row.get('timestamp_relation'),'未知')
            result.append(f'第{row["sample"]}次：{acc} · {stamp} · 年龄 {row["age_seconds"] if row["age_seconds"] is not None else "未知"} 秒')
    return '\n回读记录：\n'+'\n'.join(result)

def trial_details(record):
    if not isinstance(record,dict):return '暂无控车试验记录。'
    label=CONTROL_LABELS.get(record.get('action'),'未知动作')
    state={'pending':'结果待核对','ack_unverified':'云端应答，动作未验证','uncertain':'结果不明确','cloud_observed':'云端观测到目标 ACC','manually_resolved':'本人已现场解除未决记录','cancelled_before_send':'发送前取消'}.get(record.get('result'),'未知')
    elapsed=record.get('http_elapsed_seconds')
    return '最近控车诊断\n动作：'+label+'\n结果：'+state+'\n试验时间：'+local_time(record.get('time'))+'（北京时间）'+(f'\n请求耗时：{elapsed} 秒' if type(elapsed) in (int,float) else '')+trial_command_report(record)+trial_readback_report(record)+'\n以现场核对为准；本页不发送控制指令。'

def local_trial(api,action,confirmed_sn,store):
    # Fresh owner and telemetry recheck; identity must still match pre-confirmation.
    if action not in TRIAL_COMMANDS:raise APIError('control_not_allowed')
    previous=store.get('last_trial')
    if isinstance(previous,dict) and previous.get('result') in ('pending','uncertain','ack_unverified'):
        raise APIError('previous_trial_unresolved')
    sn,v=api.owner_vehicle()
    if sn!=confirmed_sn:raise APIError('vehicle_changed')
    snap=api.snapshot_for(sn,v)
    if control_reasons(snap,action):raise APIError('control_precondition_failed')
    if not api.token or time.monotonic()>=api.expires:raise APIError('control_auth_not_ready')
    before=parse_time(snap['data'].get('infoTimestamp'))
    record={'action':action,'mode':'local_onsite','time':utc_now(),'result':'pending','data_age_seconds':round(telemetry_age(snap),1)}
    store.set('last_trial',record)
    start=time.monotonic()
    try:
        resp=http('https://app-api.niu.com/v5/cmd/creat','POST',{'sn':sn,'type':TRIAL_COMMANDS[action]},headers={'token':api.token,'User-Agent':UA})
        record['command_status']=resp['status'] if type(resp.get('status')) is int else None
        record['result']='ack_unverified' if record['command_status']==0 else 'uncertain'
        record['command_diagnostic']=inspect_command_fields(resp)
    except APIError as ex:
        record['result']='uncertain';record['command_error']=ex.kind;record['command_http_status']=ex.status
    record['http_elapsed_seconds']=round(time.monotonic()-start,3);store.set('last_trial',record)
    if action!='seat' and record['result']=='ack_unverified':observe_trial_acc(api,sn,v,before,record,store)
    return record['result']

def trial_cli(action):
    if os.environ.get('NIU_ENABLE_LOCAL_TRIAL')!='1' or not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('local_interactive_trial_disabled')
    with exclusive():
        api=Niu(read_config(),local_auth_cache());sn,v=api.owner_vehicle();snap=api.snapshot_for(sn,v);print(control_report(snap))
        if control_reasons(snap,action):raise APIError('control_precondition_failed')
        print('仅限本人在车辆旁、停车稳固、无人骑乘、未充电、周围安全时执行。请准备官方 App/钥匙或物理关机。')
        print('动作：',action,'；仅发送一次，不重试。座桶动作的实际含义尚未确认。')
        confirm_keyword('TRIAL')
        store=Store()
        try:
            result=local_trial(api,action,sn,store);record=store.get('last_trial')
        finally:store.close()
        print('试验结果：',result,'；必须现场检查车辆。HTTP成功不等于动作成功。')
        print(trial_command_report(record) or '无命令应答诊断。')
        print(trial_readback_report(record) or '无 ACC 回读记录。')
        if result!='cloud_observed':print('不要重复发送。现场核对并恢复车辆安全状态后，才可使用 trial-resolve 清除未决记录。')

# Separate one-shot on-site seat-latch experiment; NOT a relaxation of control-trial.
# Stale telemetry is an experiment input, not evidence that the scene is safe.
STALE_SEAT_MAX_AGE=1200
STALE_SEAT_CONFIRM_SECONDS=30

def stale_seat_reasons(s,now=None):
    now=now or dt.datetime.now(dt.timezone.utc)
    m=s['data'];stamp=parse_time(m.get('infoTimestamp'))
    age=(now-stamp).total_seconds() if stamp else None
    reasons=[]
    model=s.get('model')
    if not isinstance(model,str) or not model.startswith('FX 风速'):reasons.append('仅限已现场验收的 FX 风速车型')
    if age is None or not TRIAL_MAX_AGE<age<=STALE_SEAT_MAX_AGE:reasons.append('试验要求有效上报时间超过30秒且不超过20分钟')
    if boolean(m.get('isConnected'),'yes','no')!='yes':reasons.append('云端在线状态不明')
    if numeric(m.get('nowSpeed'))!=0:reasons.append('上次上报速度不是明确的0')
    if boolean(m.get('isCharging'),'yes','no')!='no':reasons.append('上次上报未确认未充电')
    if boolean(m.get('isAccOn'),'yes','no')!='no':reasons.append('上次上报未确认未通电')
    if boolean(m.get('lockStatus'),'yes','no')!='yes':reasons.append('上次上报未确认车锁已锁定')
    return reasons,age

def stale_seat_once(api,confirmed_sn,store,deadline):
    previous=store.get('last_trial')
    if isinstance(previous,dict) and previous.get('result') in ('pending','uncertain','ack_unverified'):
        raise APIError('previous_trial_unresolved')
    if time.monotonic()>=deadline:raise APIError('trial_confirmation_expired')
    sn,v=api.owner_vehicle()
    if sn!=confirmed_sn:raise APIError('vehicle_changed')
    snap=api.snapshot_for(sn,v)
    reasons,age=stale_seat_reasons(snap)
    if reasons:
        print('试验未发送：'+'；'.join(reasons),flush=True)
        raise APIError('stale_seat_precondition_failed')
    now=time.monotonic()
    if now>=deadline:raise APIError('trial_confirmation_expired')
    if not api.token or now>=api.expires or now<api.read_after:raise APIError('control_auth_not_ready')
    record={'action':'seat','mode':'stale_seat_local','time':utc_now(),'result':'pending','data_age_seconds':round(age,1)}
    store.set('last_trial',record)
    start=time.monotonic()
    # Hard-coded previously observed seat latch command; no power action or retry.
    try:
        resp=http('https://app-api.niu.com/v5/cmd/creat','POST',{'sn':sn,'type':'cushion_lock_on'},headers={'token':api.token,'User-Agent':UA},timeout=15)
        record['result']='ack_unverified' if type(resp.get('status')) is int and resp['status']==0 else 'uncertain'
        if resp.get('status') in (20021,'20021'):
            api.read_after=time.monotonic()+1800;api.persist_auth()
    except APIError as ex:
        record['result']='uncertain'
        if ex.status==429:
            api.read_after=time.monotonic()+1800;api.persist_auth()
        elif ex.status in (401,403):api.invalidate()
    record['http_elapsed_seconds']=round(time.monotonic()-start,3)
    store.set('last_trial',record)
    return record

def stale_seat_cli():
    if os.environ.get('NIU_ENABLE_STALE_SEAT_TRIAL')!='1' or not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('local_interactive_trial_disabled')
    with exclusive():
        api=Niu(read_config(),local_auth_cache());store=Store()
        try:
            previous=store.get('last_trial')
            if isinstance(previous,dict) and previous.get('result') in ('pending','uncertain','ack_unverified'):raise APIError('previous_trial_unresolved')
            sn,v=api.owner_vehicle();snap=api.snapshot_for(sn,v)
            reasons,age=stale_seat_reasons(snap)
            print(control_report(snap))
            print('旧上报座桶试验：' + ('；'.join(reasons) if reasons else f'上次上报 {age:.1f} 秒前（不代表现场现状）'))
            if reasons:raise APIError('stale_seat_precondition_failed')
            print('仅限本人在自己的车辆旁，亲眼确认停车稳固、车辆锁定、未通电、未充电、无人骑乘、座桶已关闭，周围与座桶活动范围无人员障碍。')
            print('旧数据不是现场安全证据。此试验仅测试座桶打开，不开机、不关机，最多发送一次。确认后30秒内复核及发送，数据变新则取消。')
            confirm_keyword('STALESEAT')
            deadline=time.monotonic()+STALE_SEAT_CONFIRM_SECONDS
            result=stale_seat_once(api,sn,store,deadline)
            print(f'试验结果：{result["result"]}；发送前上报年龄：{result["data_age_seconds"]:.1f} 秒；HTTP 请求耗时：{result["http_elapsed_seconds"]:.3f} 秒')
            print('请现场观察座桶是否打开及实际打开耗时。不要重复发送；恢复安全状态后使用 trial-resolve 清除未决记录。')
        finally:store.close()

CONTROL_LABELS={'seat':'打开座桶','acc-on':'开机','acc-off':'关机'}
CONTROL_REJECTIONS={'control_precondition_failed':'车辆状态不符合条件','trial_confirmation_expired':'授权或确认已过期','vehicle_changed':'车辆身份已变化','previous_trial_unresolved':'上次试验未完成现场核对','control_auth_not_ready':'授权未就绪','control_wait_timeout':'等待新上报超时','control_execution_timeout':'最终车况核验超时','control_not_allowed':'动作不允许','control_rate_limited':'控制发送频率保护'}
TELEGRAM_ARM_SECONDS=300
TELEGRAM_CONFIRM_SECONDS=60
TELEGRAM_EXEC_SECONDS=30

def unresolved_trial(store):
    previous=store.get('last_trial')
    return isinstance(previous,dict) and previous.get('result') in ('pending','uncertain','ack_unverified')

def vehicle_digest(sn):
    return hashlib.sha256(sn.encode()).hexdigest()

def menu_control_policy(store,api,owner):
    p=store.get('telegram_control_policy')
    if not isinstance(p,dict) or not api.auth_cache or type(owner) is not int or p.get('owner')!=owner or p.get('binding')!=api.auth_cache.binding:return None
    if not isinstance(p.get('vehicle'),str) or not re.fullmatch(r'[0-9a-f]{64}',p['vehicle']):return None
    return p

def record_digest(record):
    return hashlib.sha256(json.dumps(record,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def active_arm(store,api,owner,phase=None,allow_expired_confirmation=False):
    arm=store.get('telegram_arm');now=time.time()
    if not isinstance(arm,dict) or not api.auth_cache or arm.get('binding')!=api.auth_cache.binding or arm.get('owner')!=owner or arm.get('action') not in CONTROL_LABELS:return None
    if arm.get('phase') not in ('armed','confirm') or phase and arm['phase']!=phase:return None
    if not isinstance(arm.get('nonce'),str) or not re.fullmatch(r'[0-9a-f]{24}',arm['nonce']):return None
    end=arm.get('expires_at');created=arm.get('created_at')
    if type(end) not in (int,float) or type(created) not in (int,float) or not created<=now<end<=created+TELEGRAM_ARM_SECONDS:return None
    if arm['phase']=='confirm':
        c=arm.get('confirmed_until')
        if type(c) not in (int,float) or not created<c<=end or c-now>TELEGRAM_CONFIRM_SECONDS:return None
        if c<=now and not allow_expired_confirmation:return None
    return arm

def rearm_control(store,arm):
    # Re-open only a read-only selection, within the original permit. Never send or extend.
    if time.time()>=arm['expires_at'] or unresolved_trial(store):return None
    arm=dict(arm,phase='armed',nonce=secrets.token_hex(12))
    arm.pop('confirmed_until',None)
    store.set('telegram_arm',arm)
    return arm

def control_enable_cli(owner=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    with exclusive():
        c=read_config();owner=owner if owner is not None else c['owner_ids'][0] if len(set(c['owner_ids']))==1 else None
        if type(owner) is not int or owner not in c['owner_ids']:raise ValueError('多个授权用户时必须指定 --owner')
        store=Store()
        try:
            if unresolved_trial(store):raise APIError('previous_trial_unresolved')
            api=Niu(c,local_auth_cache());sn,v=api.owner_vehicle()
            if not isinstance(v.get('sku_name'),str) or not v['sku_name'].startswith('FX 风速'):raise APIError('control_not_allowed')
            print('启用本人私聊现场控车菜单：开机、打开座桶、关机试验。长期启用仅绑定指定车主和车辆；仅限本人在车旁操作，每次仍需现场确认。保护 Telegram 账号和 Bot Token。')
            confirm_keyword('ENABLE')
            store.set('telegram_arm',None)
            store.set('telegram_control_policy',{'owner':owner,'binding':api.auth_cache.binding,'vehicle':vehicle_digest(sn)})
            print('已启用。启动 Bot 后无需再次执行 VPS 授权。')
        finally:store.close()

def control_disable_cli():
    with exclusive():
        store=Store()
        try:
            store.set('telegram_control_policy',None);store.set('telegram_arm',None)
        finally:store.close()
    print('已关闭现场控车菜单及旧授权。未决记录保留。')

def telegram_arm_cli(action,owner=None):
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    with exclusive():
        c=read_config();owner=owner if owner is not None else c['owner_ids'][0] if len(set(c['owner_ids']))==1 else None
        if type(owner) is not int or owner not in c['owner_ids']:raise ValueError('多个授权用户时必须指定 --owner 为白名单数字ID')
        store=Store()
        try:
            if unresolved_trial(store):raise APIError('previous_trial_unresolved')
            api=Niu(c,local_auth_cache());sn,v=api.owner_vehicle()
            if not isinstance(v.get('sku_name'),str) or not v['sku_name'].startswith('FX 风速'):raise APIError('control_not_allowed')
            print('单次 Telegram 现场授权：'+CONTROL_LABELS[action]+'。仅本人在车旁、停车稳固、无人骑乘、未充电、周围安全时启用。不是无人现场远程控制。')
            if action=='acc-on':print('开机前确认车锁已锁定、未通电、座桶已关闭，不触碰油门。旧上报不能证明现场安全。')
            print('授权有效5分钟，只能选中指定动作；Telegram 还需二次确认，超时自动失效。')
            confirm_keyword('ARM')
            now=time.time()
            store.set('telegram_arm',{'owner':owner,'action':action,'vehicle':vehicle_digest(sn),'binding':api.auth_cache.binding,'created_at':now,'expires_at':now+TELEGRAM_ARM_SECONDS,'phase':'armed','nonce':secrets.token_hex(12)})
            print('已创建一次性授权。启动 Bot 并在私人聊天发送 /control。')
        finally:store.close()

def telemetry_age(s):
    stamp=parse_time(s['data'].get('infoTimestamp'))
    return (dt.datetime.now(dt.timezone.utc)-stamp).total_seconds() if stamp else None

def telegram_control_reasons(s,action):
    # Normal Telegram and MotoDash use the same strict evidence. The old
    # stale-seat local experiment remains a separate opt-in local command,
    # never an exception for ordinary Telegram or HTTP controls.
    return control_safety_evidence(s,action)[0]

def telegram_auth_ready(api):
    now=time.monotonic()
    if not api.token or now>=api.expires or now<api.read_after:raise APIError('control_auth_not_ready')

def telegram_control_snapshot(api,arm,deadline):
    def owner(timeout):
        sn,v=api.owner_vehicle(timeout=timeout)
        if vehicle_digest(sn)!=arm['vehicle']:raise APIError('vehicle_changed')
        return sn,v
    return control_fresh_snapshot(arm['action'],deadline,owner,
        lambda sn,v,timeout:api.snapshot_for(sn,v,timeout=timeout),
        check_auth=lambda:telegram_auth_ready(api))

def telegram_preflight(api,arm):
    if arm['action'] not in CONTROL_LABELS:raise APIError('control_not_allowed')
    now=time.monotonic()
    deadline=now+min(60,max(0,arm['expires_at']-time.time()))
    _,_,snap,checks=telegram_control_snapshot(api,arm,deadline)
    return snap,checks

def telegram_control_once(api,arm,store,on_observed=None,legacy_vehicle_key=None):
    action=arm.get('action')
    if action not in CONTROL_LABELS:raise APIError('control_not_allowed')
    if unresolved_trial(store):raise APIError('previous_trial_unresolved')
    # Human confirmation and bounded final execution retain their independent
    # budgets. No delayed queued command: every actual send is checked again.
    wall=time.time();limit=min(arm['expires_at'],arm['confirmed_until'])
    if not wall<limit or limit-wall>TELEGRAM_CONFIRM_SECONDS:raise APIError('trial_confirmation_expired')
    begin=time.monotonic();deadline=begin+min(TELEGRAM_EXEC_SECONDS,arm['expires_at']-wall)
    sn,v,snap,checks=telegram_control_snapshot(api,arm,deadline)
    now=time.monotonic()
    reasons,age=control_safety_evidence(snap,action)
    LOG.info('控车 %s 最终核验 %.2f 秒 / %s 次真实只读',action,now-begin,checks)
    if now>=deadline:raise DashControlError('control_execution_timeout',['preflight_deadline'],age,fresh_checks=checks)
    if reasons:raise DashControlError('control_precondition_failed',reasons,age,fresh_checks=checks)
    telegram_auth_ready(api)
    before=parse_time(snap['data'].get('infoTimestamp'))
    digest=vehicle_digest(sn)
    record={'action':action,'mode':'telegram_onsite','time':utc_now(),'result':'pending','data_age_seconds':round(age,1),
            'fresh_checks':checks,'vehicle_binding':digest}
    if arm.get('source')=='menu':record.update(control_source='menu',control_owner=arm['owner'],config_binding=arm['binding'])
    wall=time.time();wait=control_dispatch_wait(store,digest,wall,legacy_vehicle_key)
    if wait>0:raise DashControlError('control_rate_limited',['rate_limited'],age,wait,fresh_checks=checks)
    store.set_many([('last_trial',record)]+control_dispatch_pairs(digest,wall,legacy_vehicle_key))
    start=time.monotonic()
    reasons,age=control_safety_evidence(snap,action)
    auth_ready=bool(api.token) and start<api.expires and start>=api.read_after
    if start>=deadline or not auth_ready or reasons:
        record['result']='cancelled_before_send';store.set('last_trial',record)
        reason='control_execution_timeout' if start>=deadline else 'control_auth_not_ready' if not auth_ready else 'control_precondition_failed'
        raise DashControlError(reason,reasons if reason=='control_precondition_failed' else ['preflight_deadline' if start>=deadline else 'auth_not_ready'],age,fresh_checks=checks)
    return send_control_wire_once(api,sn,v,before,record,store,start,on_observed)

def send_control_wire_once(api,sn,v,before,record,store,start,on_observed=None):
    """Single existing verified command send and bounded readback. No replay."""
    action=record['action']
    try:
        try:
            resp=http('https://app-api.niu.com/v5/cmd/creat','POST',{'sn':sn,'type':TRIAL_COMMANDS[action]},headers={'token':api.token,'User-Agent':UA},timeout=15)
            record['command_status']=resp['status'] if type(resp.get('status')) is int else None
            record['result']='ack_unverified' if record['command_status']==0 else 'uncertain'
            record['command_diagnostic']=inspect_command_fields(resp)
            if resp.get('status') in (20021,'20021'):api.read_after=time.monotonic()+1800;api.persist_auth()
        except APIError as ex:
            record['result']='uncertain';record['command_error']=ex.kind;record['command_http_status']=ex.status
            if ex.status==429:api.read_after=time.monotonic()+1800;api.persist_auth()
            elif ex.status in (401,403):api.invalidate()
        record['http_elapsed_seconds']=round(time.monotonic()-start,3);store.set('last_trial',record)
        if action!='seat' and record['result']=='ack_unverified':
            observed=observe_trial_acc(api,sn,v,before,record,store)
            if observed is not None and on_observed is not None:on_observed(observed)
        return record

    finally:
        observe=getattr(api,'_observe',None)
        if observe:observe('control_attempt',{'vehicle_key':vehicle_digest(sn)})


# RC7 independent, opt-in, locally authorized on-site control. The same Bot
# thread owns both HTTP bridges and Telegram. All upstream control uses the
# already validated single-send helper; never execute from HTTP worker threads.
DASH_ACTIONS={'acc_on':'acc-on','acc_off':'acc-off','seat':'seat'}
DASH_UUID=r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}'
DASH_CONTROL_PATH=re.compile(r'/motodash/v1/control/([a-f0-9]{64})/(capabilities|prepare|execute|result/('+DASH_UUID+r'))')
DASH_RECEIPT_PREFIX='dash_control_receipt:'
DASH_CONFIRM_SECONDS=60
DASH_ACTION_COOLDOWN=30
DASH_GLOBAL_COOLDOWN=15

def dash_unique_json(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError('duplicate JSON key')
        result[key]=value
    return result

def dash_private_token(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:raise ValueError('Dash 凭据必须为 0600 私有普通文件')
    token=path.read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}',token):raise ValueError('Dash 凭据格式错误')
    return token

def dash_control_tokens(directory):
    if not directory.exists():return {}
    if directory.is_symlink() or not directory.is_dir() or directory.stat().st_mode & 0o077:raise ValueError('Dash 控车凭据目录必须为 0700')
    tokens={p.stem:dash_private_token(p) for p in directory.iterdir() if re.fullmatch(r'[a-f0-9]{64}\.token',p.name)}
    if len(tokens)>32 or len(set(tokens.values()))!=len(tokens):raise ValueError('Dash 控车凭据范围无效')
    return tokens

def dash_token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()

def dash_allowed_actions(store,api,vehicle,read_token,control_token):
    p=store.get('dash_control_policy')
    if not isinstance(p,dict) or not api.auth_cache or p.get('binding')!=api.auth_cache.binding:return ()
    if not control_token or p.get('read_key')!=dash_token_digest(read_token):return ()
    vehicles=p.get('vehicles')
    if not isinstance(vehicles,dict):return ()
    entry=vehicles.get(vehicle)
    if not isinstance(entry,dict) or entry.get('key')!=dash_token_digest(control_token):return ()
    rules=entry.get('actions')
    if not isinstance(rules,list) or any(not isinstance(x,str) or x not in DASH_ACTIONS for x in rules) or len(rules)!=len(set(rules)):return ()
    return tuple(rules)

def dash_owned_vehicle(api,read_token,target,*,timeout=None):
    # Never use the default vehicle index selected by Telegram. Re-read the
    # owner list and match exact opaque identity before every control stage.
    try:items=(api.query('/v5/scooter/list') if timeout is None else api.query('/v5/scooter/list',timeout=timeout)).get('items')
    except APIError as ex:ex.endpoint='/v5/scooter/list';raise
    if not isinstance(items,list):raise APIError('invalid_data')
    matches=[]
    for item in items:
        if not isinstance(item,dict):continue
        sn=item.get('sn_id') or item.get('sn')
        if not isinstance(sn,str) or not sn:continue
        if hmac.compare_digest(dash_vehicle_id(sn,read_token),target):matches.append((sn,item))
    if len(matches)!=1 or matches[0][1].get('isMaster') is not True:raise APIError('owner_required')
    sn,v=matches[0]
    if not isinstance(v.get('sku_name'),str) or not v['sku_name'].startswith('FX 风速'):raise DashControlError('control_not_allowed',['model_unverified'])
    return sn,v

# RC7.1: fail closed as before, but report the exact evidence that
# blocked a safe control. Never infer freshness from HTTP query time.
DASH_RECHECK_DELAYS=(3,5)
DASH_MAX_READ_TIMEOUT=8
DASH_PREPARE_AUDIT_KEY='dash_control_prepare_failures'
DASH_PREPARE_AUDIT_LIMIT=32

class DashControlError(APIError):
    def __init__(self,kind,reasons,age_seconds=None,retry_after=None,status=None,fresh_checks=None):
        super().__init__(kind,status)
        self.reasons=list(reasons);self.age_seconds=age_seconds;self.retry_after=retry_after;self.fresh_checks=fresh_checks

def control_safety_evidence(s,action,now=None):
    # One predicate for both wire clients. Normalize only action names.
    action={'acc-on':'acc_on','acc-off':'acc_off'}.get(action,action) if isinstance(action,str) else None
    if action not in DASH_ACTIONS:return ['control_not_allowed'],None
    m=s.get('data') if isinstance(s,dict) else None
    if not isinstance(m,dict):m={}
    stamp=parse_time(m.get('infoTimestamp'))
    age=((now or dt.datetime.now(dt.timezone.utc))-stamp).total_seconds() if stamp else None
    reasons=[]
    if age is None:reasons.append('telemetry_time_unknown')
    elif age<0:reasons.append('telemetry_time_future')
    elif age>TRIAL_MAX_AGE:reasons.append('telemetry_stale')
    online=boolean(m.get('isConnected'),'yes','no')
    if online!='yes':reasons.append('vehicle_offline' if online=='no' else 'vehicle_online_unknown')
    speed=numeric(m.get('nowSpeed'))
    if speed is None:reasons.append('speed_unknown')
    elif speed!=0:reasons.append('vehicle_moving')
    charging=boolean(m.get('isCharging'),'yes','no')
    if charging!='no':reasons.append('charging' if charging=='yes' else 'charging_unknown')
    acc=boolean(m.get('isAccOn'),'yes','no')
    if acc not in ('yes','no'):reasons.append('acc_unknown')
    elif acc!=('yes' if action=='acc_off' else 'no'):reasons.append('acc_state_mismatch')
    if not isinstance(s,dict) or not isinstance(s.get('model'),str) or not s['model'].startswith('FX 风速'):reasons.append('model_unverified')
    if action in ('acc_on','seat') and boolean(m.get('lockStatus'),'yes','no')!='yes':reasons.append('lock_unconfirmed')
    return reasons,age

def dash_control_evidence(s,action,now=None):
    return control_safety_evidence(s,action,now)

def dash_control_reasons(s,action):
    return control_safety_evidence(s,action)[0]

DASH_REASON_BY_ERROR={'control_execution_timeout':'preflight_deadline','trial_confirmation_expired':'preflight_deadline','confirmation_expired':'preflight_deadline',
    'manual_authorization_required':'auth_not_ready','auth_expired':'auth_not_ready','refresh_failed':'auth_not_ready',
    'control_auth_not_ready':'auth_not_ready','owner_required':'owner_unverified','vehicle_changed':'owner_unverified',
    'previous_trial_unresolved':'previous_unresolved','control_rate_limited':'rate_limited','cloud_rate_limited':'rate_limited',
    'cloud_read_paused':'rate_limited','query_cooldown':'rate_limited','cloud_retry_wait':'rate_limited'}
DASH_PUBLIC_ERRORS={'invalid_request','request_not_found','request_already_used','confirmation_invalid',
    'trial_confirmation_expired','confirmation_expired','previous_trial_unresolved','control_pending','control_precondition_failed',
    'control_execution_timeout','control_not_allowed','owner_required','vehicle_changed','manual_authorization_required',
    'auth_expired','refresh_failed','cloud_access_restricted','cloud_rate_limited','cloud_read_paused','query_cooldown',
    'cloud_retry_wait','control_rate_limited','control_auth_not_ready','control_unavailable','upstream_unavailable',
    'control_disabled','control_auth','method_not_allowed','busy'}
DASH_PUBLIC_REASONS=DASH_PUBLIC_ERRORS|set(DASH_REASON_BY_ERROR.values())|{
    'telemetry_time_unknown','telemetry_time_future','telemetry_stale','vehicle_offline','vehicle_online_unknown',
    'speed_unknown','vehicle_moving','charging','charging_unknown','acc_unknown','acc_state_mismatch','model_unverified',
    'lock_unconfirmed'}

def dash_stage(operation):
    return 'result' if operation.startswith('result/') else operation

CONTROL_REASON_TEXT={'telemetry_stale':'未取得新鲜车辆上报','telemetry_time_unknown':'上报时间未知',
    'telemetry_time_future':'上报时间异常','vehicle_offline':'车辆离线','vehicle_online_unknown':'在线状态不明',
    'speed_unknown':'车速未知','vehicle_moving':'车辆非静止','charging':'车辆充电中','charging_unknown':'充电状态不明',
    'acc_unknown':'ACC 状态不明','acc_state_mismatch':'ACC 状态不满足动作','model_unverified':'车型未验收',
    'lock_unconfirmed':'车锁状态未确认','preflight_deadline':'安全复核已超时','auth_not_ready':'授权未就绪',
    'rate_limited':'频率保护','owner_unverified':'车主身份未核实','previous_unresolved':'上次控制仍未核对',
    'upstream_unavailable':'云端读取异常'}
def control_reason_text(reasons):
    return '；'.join(CONTROL_REASON_TEXT[x] for x in reasons if x in CONTROL_REASON_TEXT)

def dash_safe_age(value):
    return round(value,1) if type(value) in (int,float) and math.isfinite(value) else None

def dash_safe_retry(value):
    return max(0,math.ceil(value)) if type(value) in (int,float) and math.isfinite(value) else None

def dash_error_payload(error,stage,reasons=None,age=None,retry=None,fresh_checks=None):
    public=error if error in DASH_PUBLIC_ERRORS else 'upstream_unavailable'
    safe_reasons=[r for r in (reasons or []) if isinstance(r,str) and r in DASH_PUBLIC_REASONS]
    result={'ok':False,'error':public,'stage':stage,'reasons':safe_reasons or [DASH_REASON_BY_ERROR.get(public,public)],
            'ageSeconds':dash_safe_age(age),'retryAfter':dash_safe_retry(retry)}
    if type(fresh_checks) is int and 0<=fresh_checks<=1+len(DASH_RECHECK_DELAYS):result['freshChecks']=fresh_checks
    return result

def dash_diagnostic_get(store,key):
    """Best effort for error reporting only; never use to authorize a send."""
    try:return store.get(key)
    except (sqlite3.Error,ValueError,TypeError):return None

def dash_prepare_audit(bot,vehicle,body,payload):
    # Keep a small local-only diagnostic history; no raw status, VIN,
    # authorization, challenge, coordinates or arbitrary upstream strings.
    action=body.get('action') if isinstance(body,dict) else None
    rid=body.get('request_id') if isinstance(body,dict) else None
    row={'at':utc_now(),'stage':'prepare','action':action if isinstance(action,str) and action in DASH_ACTIONS else None,
         'vehicleRef':hashlib.sha256(vehicle.encode()).hexdigest()[:12],
         'requestRef':hashlib.sha256(rid.encode()).hexdigest()[:12] if isinstance(rid,str) and re.fullmatch(DASH_UUID,rid) else None,
         'error':payload['error'],'reasons':payload['reasons'],'ageSeconds':payload['ageSeconds'],
         'retryAfter':payload['retryAfter'],'freshChecks':payload.get('freshChecks'),'sent':False}
    try:
        old=bot.store.get(DASH_PREPARE_AUDIT_KEY)
        recent=old[-(DASH_PREPARE_AUDIT_LIMIT-1):] if isinstance(old,list) else []
        bot.store.set(DASH_PREPARE_AUDIT_KEY,recent+[row])
    except (sqlite3.Error,ValueError,TypeError):
        LOG.warning('Dash prepare diagnostic persistence failed')
    LOG.info('Dash prepare refused: %s reasons=%s age=%s retry=%s reads=%s',row['error'],','.join(row['reasons']),row['ageSeconds'],row['retryAfter'],row['freshChecks'])

def dash_bounded_timeout(deadline):
    remaining=deadline-time.monotonic()
    if remaining<1:raise DashControlError('control_execution_timeout',['preflight_deadline'])
    return min(DASH_MAX_READ_TIMEOUT,remaining)

def dash_cooldown(previous,previous_car,now):
    # Preserve persistent wall-clock protection on rollback/restart.
    waits=[0]
    if type(previous) in (float,int) and math.isfinite(previous):waits.append(DASH_GLOBAL_COOLDOWN-(now-previous))
    if type(previous_car) in (float,int) and math.isfinite(previous_car):waits.append(DASH_ACTION_COOLDOWN-(now-previous_car))
    return max(waits)

def control_fresh_snapshot(action,deadline,find_owner,read_snapshot,check_auth=None,on_sample=None):
    """Common normal safety core: verify exact owner, take fresh real reads.

    The caller supplies only channel authorization and target resolver. Both
    use the same evidence, deadline and bounded stale-only GET observation.
    No UI cache, vehicle wake, arbitrary request or write is available here.
    """
    reads=0;age=None
    def auth():
        if check_auth:check_auth()
    try:
        auth()
        sn,v=find_owner(dash_bounded_timeout(deadline))
        if not isinstance(sn,str) or not sn or not isinstance(v,dict) or v.get('isMaster') is not True:
            raise APIError('owner_required')
        if not isinstance(v.get('sku_name'),str) or not v['sku_name'].startswith('FX 风速'):
            raise DashControlError('control_not_allowed',['model_unverified'],fresh_checks=0)
        def sample():
            nonlocal reads
            auth()
            timeout=dash_bounded_timeout(deadline)
            reads+=1
            result=read_snapshot(sn,v,timeout)
            if not isinstance(result,dict) or result.get('vehicle_key')!=vehicle_digest(sn):
                raise APIError('vehicle_changed')
            if on_sample:on_sample()
            return result
        s=sample()
        reasons,age=control_safety_evidence(s,action)
        # Exactly the existing bounded recheck; only sole stale known-safe
        # telemetry may be observed again. Reads do not cause ECU wake.
        for delay in DASH_RECHECK_DELAYS:
            if reasons!=['telemetry_stale'] or deadline-time.monotonic()<delay+2:break
            time.sleep(delay)
            if deadline-time.monotonic()<1:break
            s=sample()
            reasons,age=control_safety_evidence(s,action)
        if reasons:raise DashControlError('control_precondition_failed',reasons,age,fresh_checks=reads)
        if time.monotonic()>=deadline:raise DashControlError('control_execution_timeout',['preflight_deadline'],age,fresh_checks=reads)
        return sn,v,s,reads
    except APIError as ex:
        public=ex.kind if ex.kind in DASH_PUBLIC_ERRORS else 'upstream_unavailable'
        wrapped=DashControlError(ex.kind,getattr(ex,'reasons',None) or [DASH_REASON_BY_ERROR.get(public,public)],
            getattr(ex,'age_seconds',None) if getattr(ex,'age_seconds',None) is not None else age,
            getattr(ex,'retry_after',None),status=ex.status,fresh_checks=reads)
        wrapped.endpoint=ex.endpoint
        raise wrapped from None

def control_dispatch_wait(store,digest,now,legacy_vehicle_key=None):
    prior=store.get('dash_control_send_rate')
    canonical=store.get('control_send_rate:'+digest)
    wait=dash_cooldown(prior,canonical,now)
    if legacy_vehicle_key:
        wait=max(wait,dash_cooldown(prior,store.get('dash_control_send_rate:'+legacy_vehicle_key),now))
    return wait

def control_dispatch_pairs(digest,wall,legacy_vehicle_key=None):
    pairs=[('dash_control_send_rate',wall),('control_send_rate:'+digest,wall)]
    if legacy_vehicle_key:pairs.append(('dash_control_send_rate:'+legacy_vehicle_key,wall))
    return pairs

class DashControlBridge:
    def __init__(self,read_token,control_tokens):
        self.read_token=read_token;self.control_tokens=dict(control_tokens)
        self.runtime_allowed=lambda vehicle:True
        self.challenges={};self.capability_cache={};self.capability_next=0
    def actions(self,bot,vehicle):
        if not self.runtime_allowed(vehicle):return ()
        return dash_allowed_actions(bot.store,bot.niu,vehicle,self.read_token,self.control_tokens.get(vehicle))
    def auth(self,bot):
        problem=bot.auth_problem()
        if problem:raise APIError(problem)
        if time.monotonic()<bot.retry_after:raise APIError('cloud_retry_wait')
    def owner(self,bot,vehicle,deadline):
        self.auth(bot)
        try:return dash_owned_vehicle(bot.niu,self.read_token,vehicle,timeout=dash_bounded_timeout(deadline))
        except APIError as ex:
            if ex.endpoint:bot.mark_failure(ex.kind,ex.status,ex.endpoint)
            raise
    def snapshot(self,bot,vehicle,action,deadline):
        def owner(timeout):
            self.auth(bot)
            try:return dash_owned_vehicle(bot.niu,self.read_token,vehicle,timeout=timeout)
            except APIError as ex:
                if ex.endpoint:bot.mark_failure(ex.kind,ex.status,ex.endpoint)
                raise
        def read(sn,v,timeout):
            try:return bot.niu.snapshot_for(sn,v,timeout=timeout)
            except APIError as ex:
                if ex.endpoint or not isinstance(ex,DashControlError):bot.mark_failure(ex.kind,ex.status,ex.endpoint or '/v5/scooter/motor_data/index_info')
                raise
        return control_fresh_snapshot(action,deadline,owner,read,
            check_auth=lambda:self.auth(bot),on_sample=bot.mark_success)
    @staticmethod
    def response(receipt):
        result={'ok':True,'request_id':receipt['request_id'],'state':receipt['state']}
        if receipt.get('state')=='unknown' and receipt.get('resolved') is True:result['resolved']=True
        if type(receipt.get('freshChecks')) is int:result['freshChecks']=receipt['freshChecks']
        if receipt.get('state')=='failed':
            metadata=dash_error_payload(receipt.get('reason','control_precondition_failed'),'result',receipt.get('reasons'),receipt.get('ageSeconds'),receipt.get('retryAfter'))
            result.update(sent=False,error=metadata['error'],reasons=metadata['reasons'],ageSeconds=metadata['ageSeconds'],retryAfter=metadata['retryAfter'])
        return result
    def receipt(self,bot,vehicle,request_id):
        receipt=bot.store.get(DASH_RECEIPT_PREFIX+request_id)
        if not isinstance(receipt,dict) or receipt.get('vehicle')!=vehicle:return None
        # A crash between durable acceptance and result storage can never be
        # interpreted as permission to send again; expose UNKNOWN. Expired or
        # restart-lost unused challenges cannot execute.
        if receipt.get('state')=='pending':
            pending=self.challenges.get(request_id)
            if not pending or pending['expires']<=time.monotonic():
                self.challenges.pop(request_id,None)
                receipt=dict(receipt,state='failed',finished_at=utc_now(),reason='confirmation_expired')
                bot.store.set(DASH_RECEIPT_PREFIX+request_id,receipt)
        elif receipt.get('state')=='accepted':
            receipt=dict(receipt,state='unknown',finished_at=utc_now(),reason='send_result_unconfirmed')
            bot.store.set(DASH_RECEIPT_PREFIX+request_id,receipt)
        # If RC6 rollback resolved the shared last_trial, recover the proof on
        # re-upgrade while the matching record is still available.
        last=bot.store.get('last_trial')
        if receipt.get('state')=='unknown' and receipt.get('resolved') is not True and isinstance(last,dict) and last.get('dash_request_id')==request_id and last.get('result')=='manually_resolved':
            receipt=dict(receipt,resolved=True,resolved_at=utc_now())
            bot.store.set(DASH_RECEIPT_PREFIX+request_id,receipt)
        return receipt
    def capability(self,bot,vehicle,deadline):
        actions=self.actions(bot,vehicle)
        if not actions:return {'ok':True,'enabled':False,'actions':[]}
        self.auth(bot)
        now=time.monotonic()
        cached=self.capability_cache.get(vehicle)
        if not cached or now-cached>=15:
            if now<self.capability_next:raise DashControlError('control_rate_limited',['rate_limited'],retry_after=self.capability_next-now)
            self.capability_next=now+15
            self.owner(bot,vehicle,deadline);bot.mark_success()
            self.capability_cache[vehicle]=now
            while len(self.capability_cache)>32:self.capability_cache.pop(next(iter(self.capability_cache)))
        return {'ok':True,'enabled':True,'actions':list(actions),'blocked':unresolved_trial(bot.store)}
    def prepare(self,bot,vehicle,body,deadline):
        if not isinstance(body,dict) or set(body)!= {'request_id','action'}:raise APIError('invalid_request')
        rid=body.get('request_id');action=body.get('action')
        if not isinstance(rid,str) or not re.fullmatch(DASH_UUID,rid) or not isinstance(action,str) or action not in DASH_ACTIONS:raise APIError('invalid_request')
        if action not in self.actions(bot,vehicle):raise APIError('control_not_allowed')
        if bot.store.get(DASH_RECEIPT_PREFIX+rid) is not None:raise APIError('request_already_used')
        if unresolved_trial(bot.store):raise APIError('previous_trial_unresolved')
        if any(v['vehicle']==vehicle and v['expires']>time.monotonic() for v in self.challenges.values()):raise APIError('control_pending')
        self.auth(bot)
        now=time.time()
        last=bot.store.get('dash_control_rate')
        last_car=bot.store.get('dash_control_rate:'+vehicle)
        wait=dash_cooldown(last,last_car,now)
        if wait>0:raise DashControlError('control_rate_limited',['rate_limited'],retry_after=wait)
        # Persist rate before upstream work, including rejected preflights.
        bot.store.set_many([('dash_control_rate',now),('dash_control_rate:'+vehicle,now)])
        _,_,s,checks=self.snapshot(bot,vehicle,action,deadline)
        reasons,age=dash_control_evidence(s,action)
        if reasons:raise DashControlError('control_precondition_failed',reasons,age,fresh_checks=checks)
        if time.monotonic()>=deadline:raise DashControlError('control_execution_timeout',['preflight_deadline'],age,fresh_checks=checks)
        self.challenges={k:v for k,v in self.challenges.items() if v['expires']>time.monotonic()}
        challenge=secrets.token_urlsafe(32)
        self.challenges[rid]={'vehicle':vehicle,'action':action,'challenge':challenge,'expires':time.monotonic()+DASH_CONFIRM_SECONDS}
        # No challenge or access credential enters the audit record.
        receipt={'request_id':rid,'vehicle':vehicle,'action':action,'state':'pending','created_at':utc_now()}
        bot.store.set(DASH_RECEIPT_PREFIX+rid,receipt)
        return {'ok':True,'request_id':rid,'action':action,'challenge':challenge,'expires_in':DASH_CONFIRM_SECONDS,'ageSeconds':dash_safe_age(age),'freshChecks':checks}
    def execute(self,bot,vehicle,body,deadline):
        if not isinstance(body,dict) or set(body)!={'request_id','challenge','confirmed'}:raise APIError('invalid_request')
        rid=body.get('request_id');challenge=body.get('challenge')
        if not isinstance(rid,str) or not re.fullmatch(DASH_UUID,rid) or not isinstance(challenge,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',challenge) or body.get('confirmed') is not True:raise APIError('invalid_request')
        if not self.actions(bot,vehicle):raise APIError('control_not_allowed')
        receipt=self.receipt(bot,vehicle,rid)
        if receipt is None:raise APIError('request_not_found')
        if receipt['state']!='pending':return self.response(receipt)
        pending=self.challenges.get(rid)
        if not pending or pending['vehicle']!=vehicle or not hmac.compare_digest(pending['challenge'],challenge):raise APIError('confirmation_invalid')
        # The one-time confirmation is consumed even if final preflight fails.
        self.challenges.pop(rid,None)
        try:
            action=receipt['action']
            if action!=pending['action'] or action not in self.actions(bot,vehicle):raise APIError('control_not_allowed')
            if unresolved_trial(bot.store):raise APIError('previous_trial_unresolved')
            self.auth(bot)
            start=time.monotonic();wire_deadline=min(deadline,pending['expires'],start+30)
            if start>=wire_deadline:raise APIError('trial_confirmation_expired')
            sn,v,s,checks=self.snapshot(bot,vehicle,action,wire_deadline)
            now=time.monotonic()
            if now>=wire_deadline:raise DashControlError('control_execution_timeout',['preflight_deadline'],dash_control_evidence(s,action)[1],fresh_checks=checks)
            if action not in self.actions(bot,vehicle) or unresolved_trial(bot.store):raise APIError('control_not_allowed')
            if not bot.niu.token or now>=bot.niu.expires or now<bot.niu.read_after:raise APIError('control_auth_not_ready')
            before=parse_time(s['data'].get('infoTimestamp'))
            record={'action':DASH_ACTIONS[action],'mode':'dash_onsite','time':utc_now(),'result':'pending',
                    'data_age_seconds':round(telemetry_age(s),1),'dash_request_id':rid,
                    'vehicle_binding':vehicle_digest(sn),'fresh_checks':checks}
            # Atomic transaction makes rollback to RC6 safe: the old Telegram
            # channel already checks the same last_trial unresolved guard.
            # Rate-limit actual dispatch as well as prepare. Two previously
            # prepared requests must not bunch together into a burst of writes.
            wall=time.time();digest=vehicle_digest(sn)
            wait=control_dispatch_wait(bot.store,digest,wall,vehicle)
            if wait>0:raise DashControlError('control_rate_limited',['rate_limited'],dash_control_evidence(s,action)[1],wait,fresh_checks=checks)
            receipt=dict(receipt,state='accepted',accepted_at=utc_now(),freshChecks=checks)
            bot.store.set_many([(DASH_RECEIPT_PREFIX+rid,receipt),('last_trial',record)]+control_dispatch_pairs(digest,wall,vehicle))
            now=time.monotonic()
            auth_ready=bool(bot.niu.token) and now<bot.niu.expires and now>=bot.niu.read_after
            reasons,age=dash_control_evidence(s,action)
            if now>=wire_deadline or not auth_ready or reasons:
                record['result']='cancelled_before_send'
                reason='control_execution_timeout' if now>=wire_deadline else 'control_auth_not_ready' if not auth_ready else 'control_precondition_failed'
                metadata=dash_error_payload(reason,'execute',reasons if reason=='control_precondition_failed' else None,age,fresh_checks=checks)
                receipt=dict(receipt,state='failed',finished_at=utc_now(),reason=metadata['error'],reasons=metadata['reasons'],ageSeconds=metadata['ageSeconds'],retryAfter=metadata['retryAfter'])
                bot.store.set_many([(DASH_RECEIPT_PREFIX+rid,receipt),('last_trial',record)])
                return self.response(receipt)
        except APIError as ex:
            metadata=dash_error_payload(ex.kind,'execute',getattr(ex,'reasons',None),getattr(ex,'age_seconds',None),getattr(ex,'retry_after',None),getattr(ex,'fresh_checks',None))
            receipt=dict(receipt,state='failed',finished_at=utc_now(),reason=metadata['error'],reasons=metadata['reasons'],ageSeconds=metadata['ageSeconds'],retryAfter=metadata['retryAfter'],freshChecks=metadata.get('freshChecks'))
            bot.store.set(DASH_RECEIPT_PREFIX+rid,receipt)
            raise
        # This is the only actual write. No retry, no delayed background resend.
        # Once accepted, any missing/uncertain result keeps last_trial unresolved.
        record=send_control_wire_once(bot.niu,sn,v,before,record,bot.store,now)
        receipt=dict(receipt,state='success' if record['result']=='cloud_observed' else 'unknown',finished_at=utc_now())
        bot.store.set(DASH_RECEIPT_PREFIX+rid,receipt)
        # Clear previous UI read caches after a control attempt, but don't
        # modify existing read rates, account authorization or renewal policy.
        self.capability_cache.clear();bot.cache=None;bot.report_cache.clear()
        return self.response(receipt)
    def serve(self,bot,parts,body,deadline,out):
        vehicle,operation,rid=parts
        stage=dash_stage(operation)
        try:
            if operation=='capabilities':response=self.capability(bot,vehicle,deadline)
            elif operation=='prepare':response=self.prepare(bot,vehicle,body,deadline)
            elif operation=='execute':response=self.execute(bot,vehicle,body,deadline)
            else:
                if not self.actions(bot,vehicle):raise APIError('control_not_allowed')
                r=self.receipt(bot,vehicle,rid)
                if r is None:raise APIError('request_not_found')
                response=self.response(r)
            response=dict(response,stage=stage)
            out.put_nowait((200,response,None))
        except APIError as ex:
            allowed={'invalid_request':400,'request_not_found':404,'request_already_used':409,'confirmation_invalid':409,
                'trial_confirmation_expired':409,'previous_trial_unresolved':409,'control_pending':409,'control_precondition_failed':409,
                'control_execution_timeout':409,'control_not_allowed':403,'owner_required':403,'vehicle_changed':403,
                'manual_authorization_required':401,'auth_expired':401,'refresh_failed':401,'cloud_access_restricted':403,
                'cloud_rate_limited':429,'cloud_read_paused':429,'query_cooldown':429,'cloud_retry_wait':429,'control_rate_limited':429,
                'control_auth_not_ready':409}
            status=allowed.get(ex.kind,503)
            if ex.status==429:status=429
            retry=getattr(ex,'retry_after',None)
            if retry is None and status==429:
                if ex.kind in ('cloud_rate_limited','cloud_read_paused','query_cooldown','cloud_retry_wait') or ex.status==429:
                    retry=max(0,bot.retry_after-time.monotonic(),getattr(bot.niu,'read_after',0)-time.monotonic())
                    if not retry:retry=30
                else:retry=30
            if stage=='prepare':
                # This stage never dispatches, even when it recorded a cooldown.
                remaining=dash_cooldown(dash_diagnostic_get(bot.store,'dash_control_rate'),dash_diagnostic_get(bot.store,'dash_control_rate:'+vehicle),time.time())
                if remaining>0:retry=max(remaining,retry or 0)
            payload=dash_error_payload(ex.kind,stage,getattr(ex,'reasons',None),getattr(ex,'age_seconds',None),retry,getattr(ex,'fresh_checks',None))
            if stage=='prepare':
                payload['sent']=False
                dash_prepare_audit(bot,vehicle,body,payload)
            elif stage=='execute':
                request_id=body.get('request_id') if isinstance(body,dict) else None
                # Only an exact matching durable failed receipt proves no
                # dispatch for *this* UUID. HTTP/queue/auth errors alone do not.
                try:allowed_to_observe=bool(self.actions(bot,vehicle))
                except (sqlite3.Error,ValueError,TypeError):allowed_to_observe=False
                if allowed_to_observe and isinstance(request_id,str) and re.fullmatch(DASH_UUID,request_id):
                    r=dash_diagnostic_get(bot.store,DASH_RECEIPT_PREFIX+request_id)
                    if isinstance(r,dict) and r.get('vehicle')==vehicle and r.get('request_id')==request_id and r.get('state')=='failed':
                        payload.update(request_id=request_id,sent=False)
            out.put_nowait((status,payload,payload['retryAfter'] if status==429 else None))
        except Exception:
            LOG.warning('Dash 控车：处理失败，已持久化请求不得重发')
            payload=dash_error_payload('control_unavailable',stage,retry=60)
            if stage=='prepare':
                payload['sent']=False
                dash_prepare_audit(bot,vehicle,body,payload)
            out.put_nowait((503,payload,60))

def dash_control_diagnostics_cli():
    # Works while the service is running. Restrict output to the fixed
    # diagnostic fields; never dump SQLite meta or config.
    if not DB.exists():
        print('暂无已认证 prepare 失败记录');return
    conn=sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True)
    try:
        row=conn.execute('SELECT value FROM meta WHERE key=?',(DASH_PREPARE_AUDIT_KEY,)).fetchone()
    finally:conn.close()
    history=json.loads(row[0]) if row else []
    if not isinstance(history,list) or not history:
        print('暂无已认证 prepare 失败记录');return
    for r in history[-10:]:
        if not isinstance(r,dict):continue
        # Only records generated by the fixed sanitized audit writer.
        try:when=parse_time(r.get('at'))
        except (ValueError,TypeError):when=None
        meta=dash_error_payload(r.get('error','upstream_unavailable'),'prepare',r.get('reasons'),r.get('ageSeconds'),r.get('retryAfter'),r.get('freshChecks'))
        action=r.get('action')
        print(json.dumps({'at':when.isoformat() if when else None,'stage':'prepare','action':action if isinstance(action,str) and action in DASH_ACTIONS else None,
            'error':meta['error'],'reasons':meta['reasons'],'ageSeconds':meta['ageSeconds'],'retryAfter':meta['retryAfter'],'freshChecks':meta.get('freshChecks'),'sent':False},ensure_ascii=False))
 
def dash_control_vehicles_cli():
    # Local authenticated query; show opaque IDs only, never serials or tokens.
    with exclusive():
        api=Niu(read_config(),local_auth_cache())
        read_token=dash_private_token(CFG.parent/'dash-read-token')
        items=api.query('/v5/scooter/list').get('items')
        if not isinstance(items,list):raise APIError('invalid_data')
        for v in items:
            if not isinstance(v,dict) or v.get('isMaster') is not True:continue
            sn=v.get('sn_id') or v.get('sn')
            if isinstance(sn,str) and sn and isinstance(v.get('sku_name'),str) and v['sku_name'].startswith('FX 风速'):
                print('车辆：',dash_vehicle_id(sn,read_token),'（FX 风速）')

def dash_control_enable_cli(vehicle,actions):
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    if not re.fullmatch(r'[a-f0-9]{64}',vehicle) or not actions or len(actions)!=len(set(actions)):raise ValueError('车辆或动作无效')
    with exclusive():
        c=read_config();store=Store()
        try:
            if unresolved_trial(store):raise APIError('previous_trial_unresolved')
            api=Niu(c,local_auth_cache());read_token=dash_private_token(CFG.parent/'dash-read-token')
            dash_owned_vehicle(api,read_token,vehicle)
            token_dir=CFG.parent/'dash-control-tokens'
            secure_dir(token_dir)
            known=dash_control_tokens(token_dir)
            token_path=token_dir/(vehicle+'.token')
            prior_token=known.get(vehicle)
            if prior_token and hmac.compare_digest(prior_token,read_token):raise ValueError('控车凭据必须与只读凭据独立')
            previous=store.get('dash_control_policy')
            policy={'binding':api.auth_cache.binding,'read_key':dash_token_digest(read_token)}
            entries=previous.get('vehicles') if isinstance(previous,dict) and all(previous.get(k)==val for k,val in policy.items()) else None
            entries=dict(entries) if isinstance(entries,dict) else {}
            old=entries.get(vehicle)
            control_token=prior_token if prior_token and isinstance(old,dict) and old.get('key')==dash_token_digest(prior_token) else None
            if vehicle not in entries and len(entries)>=32:raise ValueError('车辆授权数量超过限制')
            print('仅授权选定车主 FX 风速车辆动作：'+', '.join(actions)+'。每次仍需本人现场停稳、无人骑乘、未充电、安全确认，最新静止上报不超过30秒。凭据必须私下保管。')
            confirm_keyword('ENABLE')
            if not control_token:
                control_token=secrets.token_urlsafe(32)
                if control_token in known.values() or hmac.compare_digest(control_token,read_token):raise ValueError('凭据冲突，请重新启用')
                atomic_write(token_path,(control_token+'\n').encode())
            entries[vehicle]={'key':dash_token_digest(control_token),'actions':list(actions)}
            policy['vehicles']=entries
            store.set('dash_control_policy',policy)
            print('已保存独立控车授权。控车服务仍需显式启用 Compose 控车覆盖文件。凭据只在本机 config/dash-control-tokens/ 对应车辆 .token 文件中读取，不要发到聊天。')
        finally:store.close()

def dash_control_disable_cli(vehicle=None):
    with exclusive():
        store=Store()
        try:
            if vehicle is None:store.set('dash_control_policy',None)
            else:
                if not re.fullmatch(r'[a-f0-9]{64}',vehicle):raise ValueError('车辆身份无效')
                p=store.get('dash_control_policy')
                if isinstance(p,dict) and isinstance(p.get('vehicles'),dict):
                    entries=dict(p['vehicles']);entries.pop(vehicle,None)
                    store.set('dash_control_policy',dict(p,vehicles=entries))
        finally:store.close()
    print('授权已撤销。只读能力及既有审计/未决控车记录保留。')

def dash_resolved_pairs(store,record):
    rid=record.get('dash_request_id')
    if not isinstance(rid,str) or not re.fullmatch(DASH_UUID,rid):return []
    r=store.get(DASH_RECEIPT_PREFIX+rid)
    if not isinstance(r,dict) or r.get('request_id')!=rid or r.get('state') not in ('accepted','unknown'):return []
    # Physical safe-state reconciliation is not proof the command succeeded.
    return [(DASH_RECEIPT_PREFIX+rid,dict(r,state='unknown',resolved=True,resolved_at=utc_now()))]

def dash_control_resolve_cli(rid):
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    if not re.fullmatch(DASH_UUID,rid):raise ValueError('请求编号无效')
    with exclusive():
        store=Store()
        try:
            r=store.get(DASH_RECEIPT_PREFIX+rid)
            if not isinstance(r,dict) or r.get('state') not in ('accepted','unknown'):raise APIError('request_not_found')
            last=store.get('last_trial')
            if unresolved_trial(store) and (not isinstance(last,dict) or last.get('dash_request_id')!=rid):raise APIError('previous_trial_unresolved')
            print('待现场核对：',r.get('action'),'；车辆：',r.get('vehicle'),'。确认本人在选定车辆旁，已检查该动作实际情况并恢复安全状态。仅解除未决保护，不认定操作成功。')
            confirm_keyword('RESOLVE')
            pairs=[(DASH_RECEIPT_PREFIX+rid,dict(r,state='unknown',resolved=True,resolved_at=utc_now()))]
            if isinstance(last,dict) and last.get('dash_request_id')==rid and unresolved_trial(store):
                pairs.append(('last_trial',dict(last,result='manually_resolved')))
            store.set_many(pairs)
        finally:store.close()
    print('已记录本人现场核对；历史结果仍未知，不会重发。')

def trial_resolve():
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    with exclusive():
        store=Store()
        try:
            record=store.get('last_trial')
            if not isinstance(record,dict) or record.get('result') not in ('pending','uncertain','ack_unverified'):
                print('无未决试验');return
            print('未决动作：',record.get('action'),'；请先现场确认并恢复车辆安全状态。')
            confirm_keyword('RESOLVE')
            record['result']='manually_resolved';store.set_many([('last_trial',record)]+dash_resolved_pairs(store,record))
        finally:store.close()

def expiry_label(source):
    return {'legacy':'旧缓存（来源未知）','expires_in':'服务端 expires_in','token_expires_in':'服务端 token_expires_in','both':'服务端两字段取较早时间','fallback':'未识别有效期，保守使用约1小时'}.get(source,'未知')

def print_auth_meta(api):
    now=time.monotonic()
    print('Token 本地剩余：',math.ceil(max(0,api.expires-now)) if api.token else 0,'秒')
    print('有效期来源：'+expiry_label(api.expiry_source))
    print('续期凭据：'+('已保存（不显示内容）' if api.refresh_available() else '不可用'))
    print('续期有效期：'+(local_time(api.refresh_expires_at)+'（北京时间，按绝对时间解析）' if api.refresh_expires_at else '未知'))
    print('续期字段结果：'+api.refresh_result)
    print('自动续期候选时间：'+(local_time(api.auto_refresh_at())+'（北京时间，实际取决于 Bot 开关）' if api.auto_refresh_at() else '暂无计划／需人工核对'))
    print('最近续期尝试：'+local_time(api.last_refresh_at)+'（北京时间）')

def auth_status():
    with exclusive():
        api=Niu(read_config(),local_auth_cache())
        now=time.monotonic()
        print('小牛登录状态（本地检查，不访问小牛服务器）')
        print('Token：'+('本地有效期内，未验证服务器' if api.token and api.expires>now else '未授权或已过期'))
        print_auth_meta(api)
        print('冷却剩余：',max(0,math.ceil(api.next_login-now)),'秒')
        print('读取暂停剩余：',max(0,math.ceil(api.read_after-now)),'秒')
        print('自动密码登录：关闭；需官方 App 恢复后手动授权')

def authorize():
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    with exclusive():
        api=Niu(read_config(),local_auth_cache(),allow_login=True)
        now=time.monotonic()
        if api.token and api.expires>now:
            print('已有有效期内缓存 Token，不重复登录。可使用 check 核对。');return
        if api.next_login>now or api.read_after>now:raise APIError('login_cooldown')
        if api.refresh_available():
            print('已有可尝试的续期凭据，暂不重复密码登录。请先核对官方 App。');return
        print('仅当官方小牛 App 已能正常登录并且账号风控已解除时继续。此操作可能影响官方 App 会话。')
        confirm_keyword('AUTHORIZE')
        api.login();api.allow_login=False
        print('授权成功，Token 已保存。请检查官方 App 是否仍能正常使用。不会自动重复登录。')
        print_auth_meta(api)

def refresh_trial():
    if not sys.stdin.isatty() or not sys.stdout.isatty():raise APIError('interactive_required')
    with exclusive():
        api=Niu(read_config(),local_auth_cache(),allow_refresh=True)
        if not api.refresh_available():raise APIError('refresh_token_unavailable')
        if time.monotonic()<max(api.next_login,api.read_after):raise APIError('login_cooldown')
        print_auth_meta(api)
        print('确认官方 App 正常且没有账号限制。续期可能影响官方 App 会话；单次请求，不重试，不回退密码登录。失败或中断后暂停使用该凭据。')
        confirm_keyword('REFRESH')
        api.refresh_once()
        print('续期响应已通过本地检查并保存；请先检查官方 App 是否仍正常，再用 check 验证云端。')
        print_auth_meta(api)

def prepare_compose():
    """Persist host account identity for Compose; no credential or API changes."""
    uid,gid=os.getuid(),os.getgid()
    if uid==0:raise ValueError('请使用实际运行 NIU Monitor 的普通用户执行 prepare-compose')
    with exclusive():
        read_config()
        for path in (CFG.parent,CFG,DATA,DATA/'instance.lock',DB,DATA/'auth-cache.json',DATA/'niu.db-wal',DATA/'niu.db-shm',DATA/'niu.db-journal'):
            if path.is_symlink():raise ValueError('拒绝符号链接：'+path.name)
            if not path.exists():continue
            st=path.stat()
            if st.st_uid!=uid or st.st_mode & 0o077:raise ValueError('文件属主或权限不匹配：'+path.name+'；请先核对，不自动修改')
            if not (stat.S_ISREG(st.st_mode) or path in (CFG.parent,DATA) and stat.S_ISDIR(st.st_mode)):raise ValueError('文件类型不正确：'+path.name)
        env=ROOT/'.env'
        if env.is_symlink() or env.exists() and (not env.is_file() or env.stat().st_uid!=uid):raise ValueError('.env 必须为当前用户的普通文件')
        # Preserve unrelated simple dotenv entries; reject complex definitions rather
        # than guess or overwrite the operator's settings.
        body=env.read_text() if env.exists() else ''
        updated=compose_env_text(body,uid,gid)
        atomic_write(env,updated.encode())
    print(f'Compose UID/GID 已持久化：{uid}:{gid}（.env，0600）')
    print('执行 unset NIU_UID NIU_GID 清除当前终端覆盖值，再 docker compose up -d --build')

def compose_env_text(body,uid,gid):
    lines=body.splitlines(keepends=True);kept=[]
    for line in lines:
        content=line.rstrip('\r\n')
        if re.match(r'^\s*(?:export\s+)?NIU_(?:UID|GID)\s*=',content):
            if not re.fullmatch(r'\s*(?:export\s+)?NIU_(?:UID|GID)\s*=\s*(?:[0-9]+|"[0-9]+"|\'[0-9]+\')\s*(?:#.*)?',content):raise ValueError('.env 的 UID/GID 定义复杂，请先手动核查')
            continue
        match=re.match(r'^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*([\'"])(.*)$',content)
        if match and not re.search(r'(?<!\\)'+re.escape(match[1])+r'\s*(?:#.*)?$',match[2]):
            raise ValueError('.env 存在多行或复杂引号，请先手动核查')
        kept.append(line)
    prefix=''.join(kept)
    if prefix and not prefix.endswith('\n'):prefix+='\n'
    return prefix+f'NIU_UID={uid}\nNIU_GID={gid}\n'

def configure():
    secure_dir(CFG.parent)
    with exclusive():
        if CFG.exists():raise ValueError('配置已经存在。请停止服务后私下编辑 config.json，不要提交到 Git')
        c={'account':input('小牛账号：').strip(),'password':getpass.getpass('小牛密码：'),'telegram_token':getpass.getpass('Telegram Bot Token：'),'owner_ids':[int(x.strip()) for x in input('本人 Telegram 数字 User ID（多个逗号分隔）：').split(',')],'vehicle_index':int(input('车辆序号 [0]：') or '0')}
        atomic_write(CFG,json.dumps(validate_config(c),ensure_ascii=False,indent=2).encode())
        print('配置已保存，权限 0600。')

def backup(path):
    path=Path(path).resolve()
    if path.exists():raise ValueError('备份目标已存在')
    if not path.parent.exists():raise ValueError('备份目录不存在')
    with exclusive():
        read_config()
        with tempfile.TemporaryDirectory(prefix='niu-backup-') as tmp:
            src=Path(tmp)/'snapshot.db'
            store=Store(); copy=sqlite3.connect(src)
            try:
                store.conn.backup(copy)
                with copy:copy.execute("DELETE FROM meta WHERE key IN ('telegram_arm','telegram_control_policy','dash_control_policy','dash_control_prepare_failures','dash_read_cache_v2')")
            finally: copy.close();store.close()
            zpath=Path(tmp)/'backup.zip'
            with zipfile.ZipFile(zpath,'w',zipfile.ZIP_DEFLATED) as z:
                z.writestr('manifest.json',json.dumps({'format':1,'version':VERSION}));z.write(CFG,'config.json');z.write(src,'niu.db')
            encrypted=Path(tmp)/'backup.gpg'
            subprocess.run(['gpg','--symmetric','--cipher-algo','AES256','--output',str(encrypted),str(zpath)],check=True)
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as f:f.write(encrypted.read_bytes())
    print('已生成加密备份：',path)

def restore(path):
    secure_dir(CFG.parent)
    with exclusive():
        if CFG.exists() or DB.exists() or (DATA/'auth-cache.json').exists():raise ValueError('仅允许恢复到空配置、数据库和授权缓存，避免覆盖现有数据')
        with tempfile.TemporaryDirectory(prefix='niu-restore-') as tmp:
            zpath=Path(tmp)/'backup.zip'
            subprocess.run(['gpg','--output',str(zpath),'--decrypt',str(Path(path).resolve())],check=True)
            with zipfile.ZipFile(zpath) as z:
                if sorted(z.namelist())!=['config.json','manifest.json','niu.db'] or any(x.file_size>64*1024*1024 for x in z.infolist()):raise ValueError('备份结构无效')
                if json.loads(z.read('manifest.json')).get('format')!=1:raise ValueError('备份版本不兼容')
                config=z.read('config.json');validate_config(json.loads(config)); db=z.read('niu.db')
            stage=Path(tmp)/'verify.db';stage.write_bytes(db)
            conn=sqlite3.connect('file:'+str(stage)+'?mode=ro',uri=True)
            try:
                if conn.execute('PRAGMA integrity_check').fetchone()!=('ok',):raise ValueError('数据库完整性检查失败')
                conn.execute('SELECT key,value FROM meta LIMIT 1').fetchall()
            finally:conn.close()
            # Host-specific status/notification deduplication must not follow migration.
            conn=sqlite3.connect(stage)
            try:
                with conn:conn.execute("DELETE FROM meta WHERE key IN ('cloud_health','cloud_last_success','cloud_last_failure','auth_incident','refresh_notice','telegram_arm','telegram_control_policy','dash_control_policy','dash_control_prepare_failures','dash_read_cache_v2')")
            finally:conn.close()
            atomic_write(DB,stage.read_bytes())
            try:atomic_write(CFG,config)
            except Exception: DB.unlink();raise
    print('恢复完成。确认旧服务器已经停止，再启动新服务器。')

def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='command',required=True)
    for name in ('configure','check','run','control-check','trial-resolve','auth-status','authorize','refresh-trial','prepare-compose','telemetry-watch','stale-seat-trial'):sub.add_parser(name)
    sub.add_parser('control-trial').add_argument('action',choices=tuple(TRIAL_COMMANDS))
    sub.add_parser('control-enable').add_argument('--owner',type=int)
    sub.add_parser('control-disable')
    sub.add_parser('dash-control-vehicles')
    sub.add_parser('dash-control-diagnostics')
    dc=sub.add_parser('dash-control-enable');dc.add_argument('vehicle');dc.add_argument('actions',nargs='+',choices=tuple(DASH_ACTIONS))
    sub.add_parser('dash-control-disable').add_argument('--vehicle')
    sub.add_parser('dash-control-resolve').add_argument('request_id')
    arm=sub.add_parser('control-arm');arm.add_argument('action',choices=tuple(CONTROL_LABELS));arm.add_argument('--owner',type=int)
    for name in ('backup','restore'):sub.add_parser(name).add_argument('file')
    a=p.parse_args()
    try:
        if a.command=='configure':configure()
        elif a.command=='prepare-compose':prepare_compose()
        elif a.command=='backup':backup(a.file)
        elif a.command=='restore':restore(a.file)
        elif a.command=='check':
            with exclusive():print(format_status(Niu(read_config(),local_auth_cache()).snapshot()))
        elif a.command=='telemetry-watch':
            with exclusive():watch_telemetry(Niu(read_config(),local_auth_cache()))
        elif a.command=='control-check':
            with exclusive():print(control_report(Niu(read_config(),local_auth_cache()).snapshot()))
        elif a.command=='auth-status':auth_status()
        elif a.command=='authorize':authorize()
        elif a.command=='refresh-trial':refresh_trial()
        elif a.command=='control-trial':trial_cli(a.action)
        elif a.command=='trial-resolve':trial_resolve()
        elif a.command=='stale-seat-trial':stale_seat_cli()
        elif a.command=='control-arm':telegram_arm_cli(a.action,a.owner)
        elif a.command=='control-enable':control_enable_cli(a.owner)
        elif a.command=='control-disable':control_disable_cli()
        elif a.command=='dash-control-vehicles':dash_control_vehicles_cli()
        elif a.command=='dash-control-diagnostics':dash_control_diagnostics_cli()
        elif a.command=='dash-control-enable':dash_control_enable_cli(a.vehicle,a.actions)
        elif a.command=='dash-control-disable':dash_control_disable_cli(a.vehicle)
        elif a.command=='dash-control-resolve':dash_control_resolve_cli(a.request_id)
        else:
            with exclusive():
                c=read_config();store=Store()
                try: Bot(c,store,local_auth_cache(),auto_refresh=os.environ.get('NIU_AUTO_REFRESH')=='1').run()
                finally:store.close()
    except KeyboardInterrupt:return 0
    except PermissionError:
        LOG.error('操作失败：PermissionError；当前 UID:GID=%s:%s，请停止容器并以实际用户执行 prepare-compose',os.getuid(),os.getgid());return 1
    except sqlite3.Error:
        LOG.error('操作失败：SQLiteError；请检查 data 目录及数据库权限，不自动修改数据');return 1
    except (APIError,ValueError,FileNotFoundError,subprocess.CalledProcessError) as ex:
        # Never print arbitrary exception strings: URL, credentials or response may be embedded.
        LOG.error('操作失败：%s', (ex.kind + (f' (code={ex.status})' if type(ex.status) is int else '')) if isinstance(ex,APIError) else str(ex) if type(ex) is ValueError and not isinstance(ex,json.JSONDecodeError) else type(ex).__name__)
        return 1
    return 0

if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    raise SystemExit(main())
