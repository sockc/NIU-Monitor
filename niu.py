"""NIU Monitor 0.1.0: owner-only, read-only cloud client and Telegram bot."""
import argparse
import contextlib
import datetime as dt
import fcntl
import getpass
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

VERSION = '0.1.1'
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

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

OPENER = urllib.request.build_opener(NoRedirect())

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
    except (OSError, ValueError):
        raise APIError('network_or_json_error') from None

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
        self.conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.conn.commit()
    def get(self, key):
        row = self.conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else None
    def set(self, key, value):
        with self.conn:
            self.conn.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,json.dumps(value,ensure_ascii=False)))
    def close(self): self.conn.close()

class Niu:
    def __init__(self,c):
        self.c=c; self.token=None; self.expires=0; self.next_login=0
    def login(self):
        now=time.monotonic()
        if now < self.next_login: raise APIError('login_cooldown')
        self.next_login=now+60
        r=http('https://account.niu.com/v3/api/oauth2/token','POST',{'account':self.c['account'],'password':hashlib.md5(self.c['password'].encode()).hexdigest(),'grant_type':'password','scope':'base','app_id':'niu_ktdrr960'},form=True)
        try:
            t=r['data']['token']; token=t['access_token']
            if not isinstance(token,str) or not token: raise ValueError()
        except (KeyError,TypeError,ValueError): raise APIError('login_failed') from None
        self.token=token
        try: ttl=max(60,min(int(t.get('expires_in',43200))-60,43200))
        except (ValueError,TypeError): ttl=43200
        self.expires=now+ttl
    def query(self,path,params=None):
        if path not in ('/v5/scooter/list','/v5/scooter/motor_data/index_info'):
            raise APIError('endpoint_not_allowed')
        if not self.token or time.monotonic()>=self.expires: self.login()
        for attempt in range(2):
            try:
                url='https://app-api.niu.com'+path
                if params: url+='?'+urllib.parse.urlencode(params)
                r=http(url,headers={'token':self.token,'User-Agent':UA,'Accept-Language':'zh-CN'})
                status=r.get('status')
                if status != 0:
                    msg=str(r.get('message') or r.get('desc') or '').lower()
                    if 'token' in msg and any(s in msg for s in ('invalid','expir','无效','过期','失效')): raise APIError('auth_expired')
                    raise APIError('business_error')
                if not isinstance(r.get('data'),dict): raise APIError('invalid_data')
                return r['data']
            except APIError as ex:
                if not attempt and (ex.status==401 or ex.kind=='auth_expired'):
                    self.token=None; self.login(); continue
                raise
    def snapshot(self):
        items=self.query('/v5/scooter/list').get('items')
        if not isinstance(items,list) or self.c['vehicle_index']>=len(items): raise APIError('vehicle_missing')
        v=items[self.c['vehicle_index']]
        if not isinstance(v,dict) or v.get('isMaster') is not True: raise APIError('owner_required')
        sn=v.get('sn_id') or v.get('sn')
        if not isinstance(sn,str) or not sn: raise APIError('vehicle_missing')
        m=self.query('/v5/scooter/motor_data/index_info',{'sn':sn})
        return {'model':v.get('sku_name'), 'name':v.get('scooter_name'),'expire_time':v.get('expire_time'),'data':m,'queried_at':dt.datetime.now(dt.timezone.utc).isoformat()}

def numeric(v):
    if type(v) in (int,float) and __import__('math').isfinite(v): return v
    if isinstance(v,str) and re.fullmatch(r'-?\d+(?:\.\d+)?',v):
        try:
            x=float(v)
            if __import__('math').isfinite(x):return int(x) if x.is_integer() else x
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

def allowed(msg, owners):
    sender=msg.get('from',{}); chat=msg.get('chat',{})
    return isinstance(sender,dict) and isinstance(chat,dict) and chat.get('type')=='private' and type(sender.get('id')) is int and sender['id'] in owners and sender['id']==chat.get('id') and sender.get('is_bot') is not True

class Bot:
    def __init__(self,c,store):
        self.c=c; self.store=store; self.niu=Niu(c); self.url='https://api.telegram.org/bot'+c['telegram_token']+'/'
        self.offset=store.get('offset'); self.last_query=0; self.cache=None
    def api(self,method,params):
        if method not in ('getUpdates','sendMessage','getMe'):raise APIError('telegram_method_not_allowed')
        r=http(self.url+method,'POST',params,timeout=45)
        if r.get('ok') is not True: raise APIError('telegram_error')
        return r.get('result')
    def handle(self,update):
        msg=update.get('message')
        if not isinstance(msg,dict) or not allowed(msg,self.c['owner_ids']):return
        cmd=msg.get('text','').strip().split(maxsplit=1)[0] if isinstance(msg.get('text'),str) and msg['text'].strip() else ''
        if cmd=='/start': out='NIU Monitor '+VERSION+'\n/status 查询车况\n本版本仅支持只读查询。车辆报警请使用官方微信。'
        elif cmd=='/status':
            try:
                now=time.monotonic()
                if self.cache is None and self.last_query and now-self.last_query<15:
                    raise APIError('query_cooldown')
                if now-self.last_query>=15 or self.cache is None:
                    self.cache=None; self.last_query=now; self.cache=self.niu.snapshot()
                out=format_status(self.cache)
            except APIError as ex:out='暂时无法查询车辆（'+ex.kind+'）。请稍后再试。'
        else:return
        self.api('sendMessage',{'chat_id':msg['chat']['id'],'text':out})
    def run(self):
        self.api('getMe',{})
        LOG.info('Bot 验证成功，只读服务已启动')
        delay=2
        while True:
            try:
                p={'timeout':30,'allowed_updates':['message']}
                if self.offset is not None:p['offset']=self.offset
                updates=self.api('getUpdates',p)
                if not isinstance(updates,list):raise APIError('invalid_updates')
                for update in updates:
                    if not isinstance(update,dict) or type(update.get('update_id')) is not int:continue
                    uid=update['update_id']
                    if self.offset is not None and uid<self.offset:continue
                    self.handle(update)
                    self.store.set('offset',uid+1); self.offset=uid+1
                delay=2
            except APIError as ex:
                LOG.warning('服务请求失败：%s (%s)，稍后重试',ex.kind,ex.status or '-')
                time.sleep(delay); delay=min(60,delay*2)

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
            try: store.conn.backup(copy)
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
        if CFG.exists() or DB.exists():raise ValueError('仅允许恢复到空配置和数据库，避免覆盖现有数据')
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
            atomic_write(DB,db)
            try:atomic_write(CFG,config)
            except Exception: DB.unlink();raise
    print('恢复完成。确认旧服务器已经停止，再启动新服务器。')

def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='command',required=True)
    for name in ('configure','check','run'):sub.add_parser(name)
    for name in ('backup','restore'):sub.add_parser(name).add_argument('file')
    a=p.parse_args()
    try:
        if a.command=='configure':configure()
        elif a.command=='backup':backup(a.file)
        elif a.command=='restore':restore(a.file)
        elif a.command=='check':
            with exclusive():print(format_status(Niu(read_config()).snapshot()))
        else:
            with exclusive():
                c=read_config();store=Store()
                try: Bot(c,store).run()
                finally:store.close()
    except KeyboardInterrupt:return 0
    except (APIError,ValueError,FileNotFoundError,PermissionError,subprocess.CalledProcessError) as ex:
        # Never print arbitrary exception strings: URL, credentials or response may be embedded.
        LOG.error('操作失败：%s', ex.kind if isinstance(ex,APIError) else str(ex) if type(ex) is ValueError and not isinstance(ex,json.JSONDecodeError) else type(ex).__name__)
        return 1
    return 0

if __name__=='__main__':
    signal.signal(signal.SIGTERM,lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    raise SystemExit(main())
