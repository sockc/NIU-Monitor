#!/usr/bin/env python3
"""Owner-run, bounded GET-only real VPS acceptance; never send control POSTs."""
import argparse
import json
import math
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT=pathlib.Path(__file__).resolve().parents[1]
LIST='/motodash/v1/vehicles'
N=20
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None
OPENER=urllib.request.build_opener(NoRedirect())
def private_token(p):
    if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:raise ValueError('凭据文件必须为本人私有普通文件')
    t=p.read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}',t):raise ValueError('凭据格式无效')
    return t
def get(origin,path,token):
    start=time.perf_counter()
    request=urllib.request.Request(origin+path,method='GET',headers={'Authorization':'Bearer '+token})
    try:
        with OPENER.open(request,timeout=3) as r:
            raw=r.read(65537)
            if len(raw)>65536:raise ValueError('只读响应过大')
            return r.status,json.loads(raw),time.perf_counter()-start,r.headers.get('Retry-After')
    except urllib.error.HTTPError as e:
        try:payload=json.loads(e.read(65536))
        except (ValueError,OSError):payload={}
        return e.code,payload,time.perf_counter()-start,e.headers.get('Retry-After')
    except (OSError,urllib.error.URLError,ValueError):
        return 0,{},time.perf_counter()-start,None
def warm(origin,path,token):
    deadline=time.monotonic()+30
    for _ in range(6):
        if time.monotonic()>=deadline:break
        code,p,_,retry=get(origin,path,token)
        if code==200 and isinstance(p,dict):return p
        if code not in (202,503) or not isinstance(p,dict) or p.get('error')!='refresh_pending':
            raise ValueError('预热读取失败 HTTP '+str(code))
        seconds=min(10,max(1,int(retry))) if retry and retry.isdigit() else 2
        if time.monotonic()+seconds>=deadline:break
        time.sleep(seconds)
    raise ValueError('预热未完成；没有发送控制指令')
def origin_value(v):
    parsed=urllib.parse.urlsplit(v)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ('','/') or parsed.query or parsed.fragment:
        raise ValueError('HTTPS 必须为本人配置域名的根地址')
    return v.rstrip('/')
def measure(origin,path,token,label,threshold,capability=False):
    samples=[];fail=0
    for _ in range(N):
        code,p,elapsed,_=get(origin,path,token)
        if code in (401,403):
            print(label+': 鉴权或归属拒绝 HTTP '+str(code)+'；停止该项')
            return False
        valid=code==200 and isinstance(p,dict)
        if capability:valid=valid and p.get('localAuthorization') is True and p.get('ownerVerified') is False
        else:valid=valid and p.get('cacheHit') is True
        if valid:samples.append(elapsed*1000)
        else:fail+=1
    if not samples:
        print(label+': 无有效缓存样本，失败='+str(fail));return False
    p95=sorted(samples)[math.ceil(.95*len(samples))-1]
    print(f'{label}: N={len(samples)}/{N} P95={p95:.2f}ms 目标<={threshold}ms 失败={fail}')
    return fail==0 and p95<=threshold
def main():
    p=argparse.ArgumentParser()
    p.add_argument('--https',help='可选本人现有 HTTPS 根地址，仅通过受信任 TLS 请求')
    p.add_argument('--vehicle',help='多车辆时指定已绑定的不透明 ID，无需原车 VIN/序号')
    p.add_argument('--port',type=int,default=8787)
    a=p.parse_args()
    try:
        if not 1024<=a.port<=65535:raise ValueError('端口无效')
        if a.vehicle and not re.fullmatch(r'[a-f0-9]{64}',a.vehicle):raise ValueError('不透明车辆 ID 格式错误')
        origins=[('真实 VPS loopback',f'http://127.0.0.1:{a.port}',100)]
        if a.https:origins.append(('真实 VPS HTTPS',origin_value(a.https),1000))
        token=private_token(ROOT/'config/dash-read-token')
        all_ok=True
        for label,origin,threshold in origins:
            listed=warm(origin,LIST,token);items=listed.get('vehicles')
            if not isinstance(items,list):raise ValueError('车辆列表无效')
            ids=[v.get('vehicle') for v in items if isinstance(v,dict) and isinstance(v.get('vehicle'),str) and re.fullmatch(r'[a-f0-9]{64}',v['vehicle'])]
            if a.vehicle:
                if a.vehicle not in ids:raise ValueError('选定车辆尚未确认归属')
                target=a.vehicle
            elif len(ids)==1:target=ids[0]
            else:raise ValueError('车辆不是唯一，请使用已有绑定的不透明 ID --vehicle')
            status_path='/motodash/v1/status/'+target
            warm(origin,status_path,token)
            print('===== '+label+'（GET-only，非模拟数据） =====')
            all_ok=measure(origin,LIST,token,'vehicles cache',threshold) and all_ok
            all_ok=measure(origin,status_path,token,'status cache',threshold) and all_ok
            control_path=ROOT/'config/dash-control-tokens'/(target+'.token')
            if control_path.exists():
                control=private_token(control_path)
                all_ok=measure(origin,'/motodash/v1/control/'+target+'/capabilities',control,'capabilities local',threshold,True) and all_ok
            else:print('capabilities local: 未配置逐车辆控制凭据，跳过')
        print('本次仅 GET 检查，未触发真实控制动作；实车控车未验收。')
        return 0 if all_ok else 2
    except (ValueError,OSError):
        # Never print arbitrary endpoint/credential or upstream response.
        print('接受性检查停止：请核对本机服务、归属、凭据权限、HTTPS 地址及预热状态。',file=sys.stderr)
        return 1
if __name__=='__main__':raise SystemExit(main())
