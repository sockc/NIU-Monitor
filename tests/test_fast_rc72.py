import datetime as dt
import json
import math
import pathlib
import statistics
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from unittest.mock import patch
import niu

READ='r'*43
CONTROL='c'*43
SN_A='private-a'
SN_B='private-b'
A=niu.dash_vehicle_id(SN_A,READ)
B=niu.dash_vehicle_id(SN_B,READ)
C={'account':'owned-account','password':'private-password','telegram_token':'123:privatebot','owner_ids':[42],'vehicle_index':0}

class FakeTransport:
    def __init__(self):
        self.lock=threading.Lock()
        self.items=[{'sn_id':SN_A,'isMaster':True,'sku_name':'FX 风速 A','scooter_name':'A'},
                    {'sn_id':SN_B,'isMaster':True,'sku_name':'FX 风速 B','scooter_name':'B'}]
        self.owner_reads=0;self.status_reads=0;self.ride_reads=0;self.writes=[];self.poll_offsets=[];self.poll_timeouts=[]
        self.poll_entered=threading.Event();self.poll_release=threading.Event()
        self.status_entered=threading.Event();self.status_release=threading.Event()
        self.update_ready=threading.Event();self.update=None;self.duplicate=False;self.duplicate_sent=False
        self.block_status=False;self.fail_status=False;self.reject_auth=False
        self.main_thread_ids=set();self.poll_ids=set()
    def __call__(self,url,method='GET',payload=None,headers=None,timeout=25,**kw):
        if 'api.telegram.org' in url:
            route=url.rsplit('/',1)[-1]
            if route=='getMe':return {'ok':True,'result':{'id':123}}
            if route=='getUpdates':
                with self.lock:
                    self.poll_ids.add(threading.get_ident())
                    self.poll_offsets.append(payload.get('offset'))
                    self.poll_timeouts.append(payload.get('timeout'))
                self.poll_entered.set()
                # Simulates a genuinely blocked 30s poll with a manually
                # releasable Event so regression doesn't sleep 30 seconds.
                end=time.monotonic()+30
                while time.monotonic()<end:
                    if self.update_ready.wait(.02) and self.update is not None:
                        if not self.duplicate or self.duplicate_sent:self.update_ready.clear()
                        if self.duplicate and payload.get('offset',0) and payload['offset']>self.update['update_id']:self.duplicate_sent=True;self.update_ready.clear()
                        return {'ok':True,'result':[self.update]}
                    if self.poll_release.is_set():break
                return {'ok':True,'result':[]}
            return {'ok':True,'result':{'message_id':1}}
        self.main_thread_ids.add(threading.get_ident())
        if '/v5/scooter/list' in url:
            with self.lock:self.owner_reads+=1;items=[dict(x) for x in self.items]
            if self.reject_auth:raise niu.APIError('http_error',401)
            return {'status':0,'data':{'items':items}}
        if '/v5/scooter/motor_data/index_info' in url:
            with self.lock:self.status_reads+=1
            if self.block_status:
                self.status_entered.set()
                self.status_release.wait(6)
                if self.fail_status:raise niu.APIError('network_timeout')
            if self.reject_auth:raise niu.APIError('http_error',401)
            sn=urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)['sn'][0]
            stamp=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=2)).isoformat()
            return {'status':0,'data':{'infoTimestamp':stamp,'isConnected':True,'isAccOn':False,'isCharging':False,
                'lockStatus':True,'nowSpeed':0,'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':83 if sn==SN_A else 42}},
                'postion':{'lat':23.456,'lng':113.456},'authSecret':'private-upstream'}}
        if '/v5/car_condition/info' in url:
            with self.lock:self.ride_reads+=1
            return {'status':0,'data':{'items':[{'datas':{'mileage_total':4687908,'mileage':1516,'time':264,'energy':0,'energy_use':8,'energy_use_mile':13}}]}}
        if '/v5/cmd/creat' in url:
            with self.lock:self.writes.append(dict(payload))
            return {'status':0}
        raise AssertionError('unexpected mocked endpoint')
    def release(self):
        self.status_release.set();self.poll_release.set();self.update_ready.set()
    def counts(self):
        with self.lock:return self.owner_reads,self.status_reads,len(self.writes)

class Runtime:
    def __init__(self,root,fake,arm=False):
        self.root=pathlib.Path(root);self.fake=fake;self.arm=arm
        self.ready=threading.Event();self.stop=threading.Event();self.error=None
        self.auth=niu.AuthCache(self.root/'auth-cache','config1')
        if not self.auth.path.exists():self.auth.save('private-niu-token',time.time()+3600,0)
        self.patcher=patch('niu.http',side_effect=fake);self.patcher.start()
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
        if not self.ready.wait(3):raise RuntimeError('dispatcher failed to start')
        if self.error:raise self.error
        self.url='http://127.0.0.1:'+str(self.bridge.server.server_address[1])
    def run(self):
        store=None
        try:
            store=niu.Store(self.root/'state.db')
            if not store.get('dash_control_policy'):
                store.set('dash_control_policy',{'binding':'config1','read_key':niu.dash_token_digest(READ),
                          'vehicles':{A:{'key':niu.dash_token_digest(CONTROL),'actions':['seat','acc_on']}}})
            bot=niu.Bot(C,store,self.auth)
            bot.next_probe=time.monotonic()+3600
            if self.arm:
                now=time.time()
                store.set('telegram_arm',{'owner':42,'action':'seat','vehicle':niu.vehicle_digest(SN_A),
                    'binding':'config1','created_at':now-1,'expires_at':now+60,'phase':'confirm','nonce':'a'*24,'confirmed_until':now+30})
            bridge=niu.DashReadBridge(READ,0,{A:CONTROL})
            bridge.bind_dispatcher(bot);bridge.start()
            self.bridge=bridge;self.bot=bot;self.ready.set()
            try:bot.run_loop(bridge,self.stop)
            finally:bridge.close()
        except BaseException as ex:
            self.error=ex;self.ready.set()
        finally:
            if store:store.close()
    def close(self):
        self.stop.set()
        if hasattr(self,'bridge'):self.bridge.wake.set()
        self.fake.release();self.thread.join(5);self.patcher.stop()
        if self.thread.is_alive():raise AssertionError('dispatcher did not stop')
        if self.error:raise self.error
    def http(self,path,token=READ,data=None):
        req=urllib.request.Request(self.url+path,method='POST' if data is not None else 'GET',
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
        start=time.perf_counter()
        try:
            with urllib.request.urlopen(req,timeout=4) as r:return r.status,json.loads(r.read()),time.perf_counter()-start,r.headers.get('Retry-After')
        except urllib.error.HTTPError as e:return e.code,json.loads(e.read()),time.perf_counter()-start,e.headers.get('Retry-After')
    def warm(self,path):
        end=time.monotonic()+3
        while time.monotonic()<end:
            r=self.http(path)
            if r[0]==200:return r[1]
            if r[0]!=503 or r[1].get('error')!='refresh_pending':raise AssertionError(r)
            time.sleep(.03)
        raise AssertionError('warm cache timeout')
    def allow_refresh(self):
        # HTTP can return the newly published projection before the worker
        # finally clears its active marker. Wait for that initial refresh
        # to finish; otherwise the next fixture request correctly coalesces
        # with the previous one and never exercises the intended fault.
        deadline=time.monotonic()+3
        with self.bridge.display.cv:
            while (self.bridge.display.active or self.bridge.display.pending) and time.monotonic()<deadline:
                self.bridge.display.cv.wait(max(0,deadline-time.monotonic()))
            if self.bridge.display.active or self.bridge.display.pending:raise AssertionError('warm refresh not drained')
            self.bridge.display.next_read=0;self.bridge.display.selection_available=True
        self.bridge.wake.set()
    def db_meta(self,key):
        # Independent read-only test connection, never writes live dispatcher DB.
        import sqlite3
        conn=sqlite3.connect((self.root/'state.db').as_uri()+'?mode=ro',uri=True)
        try:
            row=conn.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
            return json.loads(row[0]) if row else None
        finally:conn.close()

class Rc72FastBridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name)
        self.fake=FakeTransport();self.runtime=None
    def tearDown(self):
        if self.runtime:self.runtime.close()
        self.tmp.cleanup()
    def start(self,arm=False):
        self.runtime=Runtime(self.root,self.fake,arm);return self.runtime
    def wait_until(self,f,timeout=4):
        end=time.monotonic()+timeout
        while not f() and time.monotonic()<end:time.sleep(.02)
        self.assertTrue(f())
    def test_rc74_selection_reuses_one_real_owner_proof(self):
        r=self.start()
        r.warm(niu.DASH_LIST)
        # The list is served before its finalization: drain it without
        # manually manufacturing a selection proof.
        r.allow_refresh()
        self.assertEqual(self.fake.counts(),(1,0,0))
        r.warm(niu.DASH_PATH+'/'+A)
        r.allow_refresh()
        self.assertEqual(self.fake.counts(),(1,1,0))
        # Proof is single-use: another vehicle status requires owner read.
        r.warm(niu.DASH_PATH+'/'+B)
        r.allow_refresh()
        self.assertEqual(self.fake.counts(),(2,2,0))

    def test_rc74_backoff_preserves_cache_and_does_not_schedule(self):
        r=self.start();r.warm(niu.DASH_LIST);status=r.warm(niu.DASH_PATH+'/'+A)
        r.allow_refresh();before=self.fake.counts()
        r.bot.retry_after=time.monotonic()+3600
        with patch.object(niu,'DASH_CACHE_TTL_MS',0):
            code,v,_,retry=r.http(niu.DASH_PATH+'/'+A)
            self.assertEqual(code,200);self.assertEqual(v['cachedAt'],status['cachedAt'])
            self.assertEqual(v['refreshError'],'upstream_retry');self.assertFalse(v['refreshing'])
            self.assertGreater(int(retry),3500)
            self.assertEqual(r.http(niu.DASH_PATH+'/'+B)[0],429)
        self.assertEqual(self.fake.counts(),before)
        self.assertFalse(r.bridge.display.pending)

    def test_real_loopback_fast_cache_during_telegram_longpoll_and_upstream_timeout(self):
        r=self.start()
        self.assertTrue(self.fake.poll_entered.wait(2))
        listed=r.warm(niu.DASH_LIST);status=r.warm(niu.DASH_PATH+'/'+A)
        self.assertEqual(listed['vehicles'][0]['vehicle'],A)
        self.assertEqual(status['batteries']['A']['soc'],83)
        initial=self.fake.counts()
        for _ in range(5):
            code,cap,_,_=r.http('/motodash/v1/control/'+A+'/capabilities',CONTROL)
            self.assertEqual(code,200);self.assertTrue(cap['localAuthorization'])
            self.assertFalse(cap['ownerVerified']);self.assertTrue(cap['enabled'])
        self.assertEqual(self.fake.counts(),initial)
        # Trigger one refresh while keeping the dispatcher blocked on upstream
        # GET. All prior UI hits remain available during both blocking waits.
        self.fake.block_status=True;self.fake.fail_status=True
        r.allow_refresh()
        with patch.object(niu,'DASH_CACHE_TTL_MS',0):
            code,d,_,_=r.http(niu.DASH_PATH+'/'+A)
            self.assertEqual(code,200);self.assertTrue(d['cacheHit'])
            self.assertTrue(d['refreshing'])
            self.assertTrue(self.fake.status_entered.wait(3))
            before=self.fake.counts()
            samples={'vehicles':[],'status':[],'capabilities':[]}
            for _ in range(20):
                for name,path,token in [('vehicles',niu.DASH_LIST,READ),('status',niu.DASH_PATH+'/'+A,READ),
                    ('capabilities','/motodash/v1/control/'+A+'/capabilities',CONTROL)]:
                    code,payload,elapsed,_=r.http(path,token)
                    self.assertEqual(code,200);samples[name].append(elapsed)
                    if name=='status':
                        self.assertEqual(payload['queriedAt'],status['queriedAt'])
                        self.assertEqual(payload['reportedAt'],status['reportedAt'])
                        self.assertEqual(payload['cachedAt'],status['cachedAt'])
                        self.assertTrue(payload['refreshing'])
            self.assertEqual(self.fake.counts(),before) # no cloud per HTTP hit
            with r.bridge.display.cv:
                self.assertEqual(len([x for x in r.bridge.display.active if x==A]),1)
                self.assertNotIn(A,r.bridge.display.pending)
            for name,values in samples.items():
                p95=sorted(values)[math.ceil(.95*len(values))-1]*1000
                print('MOCK loopback '+name+' N=20 P95=%.2fms'%p95,flush=True)
                self.assertLessEqual(p95,100)
            self.fake.status_release.set()
            self.wait_until(lambda:not r.bridge.display.active)
            code,stale,_,_=r.http(niu.DASH_PATH+'/'+A)
            self.assertEqual(code,200);self.assertEqual(stale['cachedAt'],status['cachedAt'])
            self.assertIn(stale.get('refreshError'),('upstream_unavailable','upstream_retry'))
            self.assertFalse(stale['refreshing'])
        self.assertEqual(set(self.fake.poll_timeouts),{30})
        self.assertEqual(len(self.fake.main_thread_ids),1)
        self.assertTrue(self.fake.main_thread_ids.isdisjoint(self.fake.poll_ids))
        self.assertEqual(self.fake.counts()[2],0)

    def test_restart_load_exact_minimized_cache_and_confirmed_owner_loss(self):
        r=self.start()
        listed=r.warm(niu.DASH_LIST);status=r.warm(niu.DASH_PATH+'/'+A)
        stored=r.db_meta(niu.DASH_CACHE_KEY);raw=json.dumps(stored)
        for secret in (SN_A,SN_B,'private-niu-token',READ,CONTROL,'private-upstream','23.456','113.456'):
            self.assertNotIn(secret,raw)
        r.close();self.runtime=None
        self.fake=FakeTransport();r=self.start()
        code,reloaded,_,_=r.http(niu.DASH_PATH+'/'+A)
        self.assertEqual(code,200);self.assertTrue(reloaded['cacheHit'])
        self.assertEqual(reloaded['cachedAt'],status['cachedAt'])
        self.assertEqual(reloaded['queriedAt'],status['queriedAt'])
        self.assertEqual(self.fake.counts(),(0,0,0))
        # Authoritative ownership list no longer lists A as owner.
        with self.fake.lock:self.fake.items[0]['isMaster']=False
        r.allow_refresh()
        with patch.object(niu,'DASH_CACHE_TTL_MS',0):
            self.assertEqual(r.http(niu.DASH_LIST)[0],200)
            self.wait_until(lambda:A not in r.bridge.display.owners)
            code,body,_,_=r.http(niu.DASH_PATH+'/'+A)
            self.assertEqual(code,403);self.assertEqual(body['error'],'vehicle_changed')
        self.wait_until(lambda:A not in r.db_meta(niu.DASH_CACHE_KEY)['statuses'])
        stored=r.db_meta(niu.DASH_CACHE_KEY)
        self.assertNotIn(A,stored['statuses'])
        self.assertNotIn(A,[v['vehicle'] for v in stored['list']['payload']['vehicles']])
        self.assertEqual(self.fake.counts()[2],0)

    def test_auth_generation_change_never_serves_old_snapshot(self):
        r=self.start();r.warm(niu.DASH_LIST);r.warm(niu.DASH_PATH+'/'+A)
        # Confirmed 401 causes Niu to invalidate token; observer clears
        # in-memory + persistent display before any renewed authorization.
        self.fake.reject_auth=True;r.allow_refresh()
        with patch.object(niu,'DASH_CACHE_TTL_MS',0):
            r.http(niu.DASH_PATH+'/'+A)
            self.wait_until(lambda:r.bridge.display.generation is None)
            self.assertEqual(r.http(niu.DASH_PATH+'/'+A)[0],401)
        self.wait_until(lambda:r.db_meta(niu.DASH_CACHE_KEY) is None)
        r.close();self.runtime=None
        auth=niu.AuthCache(self.root/'auth-cache','config1')
        auth.save('different-private-token',time.time()+3600,0)
        self.fake=FakeTransport();r=self.start()
        self.assertIsNone(r.bridge.display.entry_locked(A))
        self.assertNotEqual(r.db_meta(niu.DASH_CACHE_KEY).get('statuses'),{'vehicle':A})
        self.assertEqual(self.fake.counts()[2],0)

    def test_telegram_default_reuses_same_vehicle_raw_ram_not_second_cloud_read(self):
        r=self.start();r.warm(niu.DASH_LIST);r.warm(niu.DASH_PATH+'/'+A)
        before=self.fake.counts()
        self.fake.update={'update_id':52,'message':{'from':{'id':42},'chat':{'id':42,'type':'private'},'text':'/status'}}
        self.fake.update_ready.set()
        self.wait_until(lambda:r.db_meta('offset')==53)
        self.assertEqual(self.fake.counts(),before)
        self.assertEqual(self.fake.counts()[2],0)

    def test_unknown_owner_list_shape_keeps_last_good_exact_projection(self):
        r=self.start();r.warm(niu.DASH_LIST);status=r.warm(niu.DASH_PATH+'/'+A)
        with self.fake.lock:self.fake.items[0]['isMaster']='unrecognized'
        r.allow_refresh()
        with patch.object(niu,'DASH_CACHE_TTL_MS',0):
            self.assertEqual(r.http(niu.DASH_LIST)[0],200)
            self.wait_until(lambda:niu.DASH_CACHE_LIST in r.bridge.display.errors)
            code,v,_,_=r.http(niu.DASH_PATH+'/'+A)
            self.assertEqual(code,200);self.assertEqual(v['cachedAt'],status['cachedAt'])
            self.assertIn(A,r.bridge.display.owners)
        self.assertEqual(self.fake.counts()[2],0)

    def test_auth_refresh_inflight_is_pending_not_false_definitive_rejection(self):
        # Same dispatcher thread owns Niu and SQLite; an HTTP request during
        # the mocked refresh network wait must not read the old generation
        # or classify the in-flight rotation as definitive auth failure.
        root=self.root;store=niu.Store(root/'manual.db')
        auth=niu.AuthCache(root/'manual-auth','config1')
        auth.save('old-private-token',time.time()+3600,0,refresh_token='private-refresh',refresh_expires_at=time.time()+86400,
                  expiry_source='expires_in',refresh_result='retained')
        bot=niu.Bot(C,store,auth)
        bridge=niu.DashReadBridge(READ,0);bridge.bind_dispatcher(bot);bridge.start()
        try:
            bridge.display.accept_owners(self.fake.items)
            now=dt.datetime.now(dt.timezone.utc)
            bridge.display.accept_status({'vehicle_key':niu.vehicle_digest(SN_A),'model':'FX 风速','queried_at':now.isoformat(),
                'data':{'infoTimestamp':now.isoformat(),'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':83}}}})
            self.assertIsNotNone(bridge.display.generation)
            reached=threading.Event();release=threading.Event();out=[]
            def wire(url,*args,**kw):
                self.assertIn('account.niu.com',url);reached.set();release.wait(3)
                raise niu.APIError('network_timeout')
            def reader():
                reached.wait(2)
                req=urllib.request.Request('http://127.0.0.1:'+str(bridge.server.server_address[1])+niu.DASH_PATH+'/'+A,
                        headers={'Authorization':'Bearer '+READ})
                try:urllib.request.urlopen(req,timeout=2)
                except urllib.error.HTTPError as ex:out.append((ex.code,json.loads(ex.read())))
                finally:release.set()
            t=threading.Thread(target=reader);t.start()
            bot.niu.allow_refresh=True
            with patch('niu.http',side_effect=wire):
                with self.assertRaises(niu.APIError):bot.niu.refresh_once()
            t.join(3)
            self.assertEqual(out,[(503,{'error':'refresh_pending'})])
            self.assertIsNone(bridge.display.generation)
            self.assertIsNone(store.get(niu.DASH_CACHE_KEY))
            code,body,_=bridge.display.read(niu.DASH_PATH+'/'+A)
            self.assertEqual((code,body),(401,{'error':'upstream_auth'}))
        finally:bridge.close();store.close()

    def test_concurrent_dash_execute_and_telegram_confirm_one_wire_receipt(self):
        r=self.start(arm=True)
        self.assertTrue(self.fake.poll_entered.wait(2))
        path='/motodash/v1/control/'+A
        rid=str(uuid.uuid4())
        code,p,_,_=r.http(path+'/prepare',CONTROL,{'request_id':rid,'action':'seat'})
        self.assertEqual(code,200,p)
        self.fake.update={'update_id':51,'callback_query':{'id':'qid','from':{'id':42},'message':{'chat':{'id':42,'type':'private'},'message_id':1},
                      'data':'ctl:confirm:'+'a'*24}}
        self.fake.duplicate=True;self.fake.update_ready.set()
        execute={'request_id':rid,'challenge':p['challenge'],'confirmed':True}
        results=[]
        workers=[threading.Thread(target=lambda:results.append(r.http(path+'/execute',CONTROL,execute))) for _ in range(2)]
        for w in workers:w.start()
        for w in workers:w.join(5);self.assertFalse(w.is_alive())
        self.wait_until(lambda:r.db_meta('offset')==52)
        self.wait_until(lambda:52 in self.fake.poll_offsets)
        self.assertEqual(self.fake.counts()[2],1)
        self.assertEqual(self.fake.writes[0],{'sn':SN_A,'type':'cushion_lock_on'})
        self.assertTrue(niu.unresolved_trial(type('RO',(),{'get':lambda _,key:r.db_meta(key)})()))
        self.assertEqual(len(self.fake.main_thread_ids),1)
        self.assertEqual(len(results),2)
        # Capability is updated at durable receipt commit without upstream.
        before=self.fake.counts();code,cap,_,_=r.http(path+'/capabilities',CONTROL)
        self.assertEqual(code,200);self.assertTrue(cap['blocked']);self.assertEqual(self.fake.counts(),before)

        # Actual command attempt schedules one deferred read, no second wire.
        self.assertIn(A,r.bridge.display.post_control)
        with r.bridge.display.cv:
            r.bridge.display.next_read=0
            r.bridge.display.selection_available=True
        r.bridge.wake.set()
        self.wait_until(lambda:not r.bridge.display.pending and not r.bridge.display.active)
        self.assertEqual(self.fake.counts()[1],before[1]+1)
        self.assertEqual(self.fake.counts()[2],1)
        self.assertNotIn(A,r.bridge.display.post_control)

    def test_explicit_ride_stats_confirmed_units_no_ordinary_mileage_request(self):
        r=self.start();r.warm(niu.DASH_LIST);status=r.warm(niu.DASH_PATH+'/'+A)
        self.assertIsNone(status['mileageTotalRaw'])
        self.assertEqual(self.fake.ride_reads,0)
        before=self.fake.counts()
        self.fake.update={'update_id':53,'message':{'from':{'id':42},'chat':{'id':42,'type':'private'},'text':'/ride_stats'}}
        self.fake.update_ready.set()
        self.wait_until(lambda:r.db_meta('offset')==54)
        code,payload,_,_=r.http(niu.DASH_PATH+'/'+A)
        self.assertEqual(code,200)
        self.assertEqual(self.fake.ride_reads,1)
        self.assertEqual(payload['mileageTotalRaw'],4687908)
        self.assertEqual(payload['mileageProvenance'],'ride_stats_raw')
        self.assertIsInstance(payload['mileageQueriedAt'],int)
        self.assertEqual(payload['mileageTotalKm'],4687.908)
        self.assertEqual(payload['lastRideDistanceM'],1516)
        self.assertEqual(payload['lastRideDurationSeconds'],264)
        for name in ('mileageTodayKm','mileageTodayRaw','mileageReportedAt'):
            self.assertIsNone(payload[name])
        self.assertEqual(payload['cachedAt'],status['cachedAt'])
        self.assertEqual(self.fake.counts()[1:],before[1:])
        r.close();self.runtime=None;self.fake=FakeTransport();r=self.start()
        self.assertEqual(r.http(niu.DASH_PATH+'/'+A)[1]['mileageTotalRaw'],4687908)
        self.assertEqual(self.fake.ride_reads,0)
        r.bot.retry_after=time.monotonic()+3600
        historical=r.bridge.display.historical_ride_stats()
        self.assertIn('历史缓存',historical)
        self.assertIn('累计里程：4687.91 km',historical)
        self.assertIn('最近骑行距离：1.52 km',historical)
        self.assertIn('最近骑行耗时：4分24秒',historical)
        self.assertNotIn('耗电',historical)
        self.assertEqual(self.fake.ride_reads,0)
        self.assertNotIn('private-niu-token',historical)
        self.assertNotIn('private-a',historical)
