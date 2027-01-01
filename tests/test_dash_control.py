import unittest
from unittest.mock import Mock,patch
import datetime as dt
import json
import queue
import time
import threading
import urllib.request
import urllib.error
import uuid
import niu

READ='r'*43
CONTROL='c'*43
CONTROL_B='d'*43
SN1='private-one'
SN2='private-two'
A=niu.dash_vehicle_id(SN1,READ)
B=niu.dash_vehicle_id(SN2,READ)
ACTION='acc_on'

class DashControlTest(unittest.TestCase):
    def setUp(self):
        self.store=niu.Store(':memory:')
        self.bot=Mock()
        self.bot.store=self.store
        self.bot.auth_problem.return_value=None
        self.bot.retry_after=0
        self.bot.niu.auth_cache.binding='config-revision'
        self.bot.niu.token='fake-niu-token'
        self.bot.niu.expires=time.monotonic()+3600
        self.bot.niu.read_after=0
        self.items=[{'sn_id':SN1,'isMaster':True,'sku_name':'FX 风速 幻影紫'},{'sn_id':SN2,'isMaster':True,'sku_name':'FX 风速'}]
        self.bot.niu.query.side_effect=lambda path,**kwargs: {'items':self.items}
        self.bot.niu.snapshot_for.side_effect=lambda sn,v,**kwargs:self.snap(sn)
        self.bridge=niu.DashReadBridge(READ,0,{A:CONTROL,B:CONTROL_B})
        self.policy={'binding':'config-revision','read_key':niu.dash_token_digest(READ),
            'vehicles':{A:{'key':niu.dash_token_digest(CONTROL),'actions':list(niu.DASH_ACTIONS)},B:{'key':niu.dash_token_digest(CONTROL_B),'actions':['seat']}}}
        self.store.set('dash_control_policy',self.policy)
        self.rid=str(uuid.uuid4())
    def tearDown(self):
        self.bridge.close();self.store.close()
    def snap(self,sn=SN1,age=5,acc=False,**kw):
        now=dt.datetime.now(dt.timezone.utc)
        m={'infoTimestamp':(now-dt.timedelta(seconds=age)).isoformat(),'isConnected':True,'isAccOn':acc,
           'lockStatus':True,'isCharging':False,'nowSpeed':0}
        m.update(kw)
        return {'vehicle_key':niu.vehicle_digest(sn),'model':'FX 风速','queried_at':now.isoformat(),'data':m}
    def request(self,operation,payload=None,target=A,deadline=None):
        q=queue.Queue(1);self.bridge.pending.put((time.monotonic()+55 if deadline is None else deadline,q,
            '/motodash/v1/control/'+target+'/'+operation,payload))
        self.bridge.serve_one(self.bot)
        return q.get_nowait()
    def prepare(self,action=ACTION,target=A,rid=None):
        code,payload,_=self.request('prepare',{'request_id':rid or self.rid,'action':action},target)
        self.assertEqual(code,200,payload)
        self.assertEqual(payload['expires_in'],60)
        return {'request_id':payload['request_id'],'challenge':payload['challenge'],'confirmed':True}
    def test_default_disabled_and_separate_tokens(self):
        self.assertIsNone(niu.DashReadBridge(READ,0).control)
        self.assertIsNone(niu.DashReadBridge(READ,0,{A:READ}).control)
        self.assertEqual(self.request('capabilities')[1]['actions'],list(niu.DASH_ACTIONS))
        self.assertEqual(self.request('capabilities',target=B)[0],429)
        self.bridge.control.capability_next=0
        self.assertEqual(self.request('capabilities',target=B)[1]['actions'],['seat'])
        self.store.set('dash_control_policy',None)
        self.assertEqual(self.request('capabilities')[1],{'ok':True,'enabled':False,'actions':[],'stage':'capabilities'})
        self.assertEqual(self.request('prepare',{'request_id':self.rid,'action':ACTION})[0],403)
    def test_exact_vehicle_preflight_and_permission(self):
        self.assertEqual(self.request('prepare',{'request_id':self.rid,'action':ACTION},B)[0],403)
        self.assertEqual(self.request('prepare',{'request_id':self.rid,'action':'seat'},'a'*64)[0],403)
        p=self.prepare('seat',target=B)
        self.bot.niu.snapshot_for.assert_called_with(SN2,self.items[1],timeout=niu.DASH_MAX_READ_TIMEOUT)
        self.assertEqual(self.request('execute',p,target=A)[0],404)
        with patch('niu.http',return_value={'status':0}) as wire:
            code,resp,_=self.request('execute',p,target=B)
            self.assertEqual((code,resp['state']),(200,'unknown'))
            self.assertEqual(wire.call_args.args[2],{'sn':SN2,'type':'cushion_lock_on'})
            self.assertEqual(wire.call_count,1)
        self.assertTrue(niu.unresolved_trial(self.store))
        self.assertEqual(self.request('prepare',{'request_id':str(uuid.uuid4()),'action':ACTION})[1]['error'],'previous_trial_unresolved')
    def test_acc_success_requires_new_readback_and_no_replay(self):
        p=self.prepare()
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=10),self.snap(age=1,acc=True)]
        with patch('niu.http',return_value={'status':0}) as wire,patch('niu.time.sleep'):
            code,resp,_=self.request('execute',p)
            self.assertEqual((code,resp['state']),(200,'success'))
            self.assertEqual(wire.call_args.args[2],{'sn':SN1,'type':'acc_on'})
            self.assertEqual(self.request('execute',p)[1]['state'],'success')
            self.assertEqual(self.request('result/'+self.rid)[1]['state'],'success')
            self.assertEqual(wire.call_count,1)
        self.assertFalse(niu.unresolved_trial(self.store))
        record=json.dumps(self.store.get(niu.DASH_RECEIPT_PREFIX+self.rid))+json.dumps(self.store.get('last_trial'))
        for secret in (SN1,READ,CONTROL,p['challenge'],'fake-niu-token'):
            self.assertNotIn(secret,record)
    def test_acc_off_exact_command(self):
        self.bot.niu.snapshot_for.side_effect=lambda sn,v,**kwargs:self.snap(sn,acc=True)
        p=self.prepare('acc_off')
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=10,acc=True),self.snap(age=1,acc=False)]
        with patch('niu.http',return_value={'status':0}) as wire,patch('niu.time.sleep'):
            self.assertEqual(self.request('execute',p)[1]['state'],'success')
            self.assertEqual(wire.call_args.args[2],{'sn':SN1,'type':'acc_off'})
    def test_ack_without_fresh_readback_unknown(self):
        p=self.prepare()
        snap=self.snap()
        self.bot.niu.snapshot_for.side_effect=[snap,snap,snap,snap]
        with patch('niu.http',return_value={'status':0}) as wire,patch('niu.time.sleep'):
            self.assertEqual(self.request('execute',p)[1]['state'],'unknown')
            self.assertTrue(niu.unresolved_trial(self.store))
            self.assertEqual(wire.call_count,1)
    def test_timeout_unknown_and_duplicate_never_resends(self):
        p=self.prepare()
        with patch('niu.http',side_effect=niu.APIError('network_timeout')) as wire:
            self.assertEqual(self.request('execute',p)[1]['state'],'unknown')
            self.assertEqual(self.request('execute',p)[1]['state'],'unknown')
            self.assertEqual(wire.call_count,1)
        self.assertTrue(niu.unresolved_trial(self.store))
    def test_invalid_confirmation_refused_and_consumed_on_safety_failure(self):
        p=self.prepare()
        with patch('niu.http') as wire,patch('niu.time.sleep'):
            self.assertEqual(self.request('execute',dict(p,confirmed=False))[0],400)
            bad=self.request('execute',dict(p,challenge='z'*43))[1]
            self.assertNotIn('sent',bad);self.assertNotIn('request_id',bad)
            self.bot.niu.snapshot_for.side_effect=lambda sn,v,**kwargs:self.snap(sn,age=31)
            rejected=self.request('execute',p)[1]
            self.assertEqual(rejected['error'],'control_precondition_failed')
            self.assertFalse(rejected['sent']);self.assertEqual(rejected['request_id'],self.rid)
            self.assertEqual(rejected['reasons'],['telemetry_stale'])
            self.assertEqual(self.request('execute',p)[1]['state'],'failed')
            wire.assert_not_called()
    def test_all_action_freshness_and_motion_guards(self):
        for action in niu.DASH_ACTIONS:
            for bad in [self.snap(age=31,acc=action=='acc_off'),self.snap(age=-1,acc=action=='acc_off'),
                        self.snap(acc=action=='acc_off',nowSpeed=1),self.snap(acc=action=='acc_off',nowSpeed=None),
                        self.snap(acc=action=='acc_off',isCharging=True),self.snap(acc=action=='acc_off',isCharging=None),
                        self.snap(acc=action=='acc_off',isConnected=None)]:
                self.assertTrue(niu.dash_control_reasons(bad,action))
            good=self.snap(acc=action=='acc_off')
            self.assertFalse(niu.dash_control_reasons(good,action))
        for action in ('seat','acc_on'):
            self.assertTrue(niu.dash_control_reasons(self.snap(lockStatus=False),action))
    def test_owner_changes_before_send(self):
        p=self.prepare()
        self.items[0]['isMaster']=False
        with patch('niu.http') as wire:
            self.assertEqual(self.request('execute',p)[0],403)
            wire.assert_not_called()
        self.assertEqual(self.request('result/'+self.rid)[1]['state'],'failed')
    def test_owner_resolution_releases_unknown_without_claiming_success(self):
        p=self.prepare('seat')
        with patch('niu.http',return_value={'status':0}):
            self.assertEqual(self.request('execute',p)[1]['state'],'unknown')
        last=self.store.get('last_trial');last['result']='manually_resolved'
        self.store.set_many([('last_trial',last)]+niu.dash_resolved_pairs(self.store,last))
        self.assertFalse(niu.unresolved_trial(self.store))
        self.store.set('last_trial',{'result':'cloud_observed'})
        self.assertEqual(self.request('result/'+self.rid)[1],{'ok':True,'request_id':self.rid,'state':'unknown','resolved':True,'stage':'result','freshChecks':1})
    def test_policy_revoked_before_send(self):
        p=self.prepare();self.store.set('dash_control_policy',None)
        with patch('niu.http') as wire:
            self.assertEqual(self.request('execute',p)[0],403)
            wire.assert_not_called()
    def test_restart_prepared_and_accepted_record(self):
        p=self.prepare()
        self.bridge.control=niu.DashControlBridge(READ,{A:CONTROL,B:CONTROL_B})
        with patch('niu.http') as wire:
            self.assertEqual(self.request('execute',p)[1]['state'],'failed')
            r=self.store.get(niu.DASH_RECEIPT_PREFIX+self.rid)
            self.store.set_many([(niu.DASH_RECEIPT_PREFIX+self.rid,dict(r,state='accepted')),('last_trial',{'result':'pending'})])
            self.assertEqual(self.request('result/'+self.rid)[1]['state'],'unknown')
            self.assertEqual(self.request('execute',p)[1]['state'],'unknown')
            wire.assert_not_called()
        self.assertTrue(niu.unresolved_trial(self.store))
    def test_actual_send_rate_blocks_prepared_burst(self):
        p=self.prepare()
        self.store.set('dash_control_rate',time.time()-60)
        p2=self.prepare('seat',target=B,rid=str(uuid.uuid4()))
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=10),self.snap(age=1,acc=True),self.snap(SN2)]
        with patch('niu.http',return_value={'status':0}) as wire,patch('niu.time.sleep'):
            self.assertEqual(self.request('execute',p)[1]['state'],'success')
            self.assertEqual(self.request('execute',p2,target=B)[0],429)
            self.assertEqual(wire.call_count,1)
    def test_persistent_rate_and_unique_receipt(self):
        self.prepare()
        self.assertEqual(self.request('prepare',{'request_id':self.rid,'action':ACTION})[1]['error'],'request_already_used')
        self.bridge.control=niu.DashControlBridge(READ,{A:CONTROL,B:CONTROL_B})
        self.assertEqual(self.request('prepare',{'request_id':str(uuid.uuid4()),'action':'seat'},B)[1]['error'],'control_rate_limited')
    def test_loopback_https_proxy_backend_auth_and_paths(self):
        self.bridge.start()
        base='http://127.0.0.1:'+str(self.bridge.server.server_address[1])
        path='/motodash/v1/control/'+A
        def open_url(suffix,method,token,data=None):
            req=urllib.request.Request(base+suffix,method=method,headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},data=data)
            try:
                with urllib.request.urlopen(req,timeout=3) as r:return r.status,json.loads(r.read()),r.headers['Cache-Control']
            except urllib.error.HTTPError as e:return e.code,json.loads(e.read()),e.headers['Cache-Control']
        self.assertEqual(open_url(path+'/capabilities','GET',READ)[0],401)
        self.assertEqual(open_url(path+'/capabilities','GET',CONTROL_B)[0],401)
        self.assertEqual(open_url('/motodash/v1/control/'+B+'/capabilities','GET',CONTROL)[0],401)
        self.assertEqual(open_url(niu.DASH_LIST,'GET',CONTROL)[0],401)
        self.assertEqual(open_url(path+'/execute','GET',CONTROL)[0],405)
        self.assertEqual(open_url(path+'/execute','POST',CONTROL,b'{"a":1,"a":2}')[0],400)
        self.assertTrue(self.bridge.pending.empty())
        receipts=[]
        def task():receipts.append(open_url(path+'/prepare','POST',CONTROL,json.dumps({'request_id':self.rid,'action':'seat'}).encode()))
        t=threading.Thread(target=task);t.start()
        deadline=time.monotonic()+2
        while self.bridge.pending.empty() and time.monotonic()<deadline:time.sleep(.005)
        self.bridge.serve_one(self.bot);t.join()
        self.assertEqual(receipts[0][0],200);self.assertEqual(receipts[0][2],'no-store')
        self.assertEqual(receipts[0][1]['action'],'seat')
    def test_config_only_explicit_opt_in_and_private_per_vehicle_tokens(self):
        import tempfile,os,pathlib
        with tempfile.TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp)
            (root/'dash-read-token').write_text(READ);(root/'dash-read-token').chmod(0o600)
            tokens=root/'dash-control-tokens';tokens.mkdir(mode=0o700)
            p=tokens/(A+'.token');p.write_text(CONTROL);p.chmod(0o600)
            q=tokens/(B+'.token');q.write_text(CONTROL_B);q.chmod(0o600)
            with patch.object(niu,'CFG',root/'config.json'),patch.dict(os.environ,{'NIU_DASH_READ_PORT':'8787','NIU_DASH_CONTROL':'0'}):
                self.assertIsNone(niu.DashReadBridge.configured().control)
                os.environ['NIU_DASH_CONTROL']='1'
                self.assertEqual(niu.DashReadBridge.configured().control_tokens,{A:CONTROL,B:CONTROL_B})
                q.chmod(0o644)
                b=niu.DashReadBridge.configured()
                self.assertIsNone(b.control);self.assertEqual(b.token,READ)
    def test_portable_backup_excludes_control_authorization_but_keeps_receipts(self):
        import tempfile,pathlib,shutil,zipfile,sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp)
            c=root/'config';c.mkdir(mode=0o700);data=root/'data';data.mkdir(mode=0o700)
            cfg=c/'config.json';db=data/'niu.db'
            niu.atomic_write(cfg,json.dumps({'account':'fake','password':'fake','telegram_token':'123:test','owner_ids':[42],'vehicle_index':0}).encode())
            token_dir=c/'dash-control-tokens';token_dir.mkdir(mode=0o700)
            niu.atomic_write(token_dir/(A+'.token'),CONTROL.encode())
            s=niu.Store(db);s.set('dash_control_policy',self.policy);s.set(niu.DASH_PREPARE_AUDIT_KEY,[{'test':'private-local-audit'}])
            s.set(niu.DASH_RECEIPT_PREFIX+self.rid,{'state':'unknown','request_id':self.rid,'vehicle':A})
            s.set('last_trial',{'result':'uncertain','dash_request_id':self.rid});s.close()
            def fake_gpg(args,**kwargs):shutil.copyfile(args[-1],args[args.index('--output')+1])
            backup=root/'backup.gpg'
            with patch.object(niu,'CFG',cfg),patch.object(niu,'DATA',data),patch.object(niu,'DB',db),patch.object(niu.subprocess,'run',fake_gpg):
                niu.backup(backup)
            with zipfile.ZipFile(backup) as z:
                self.assertEqual(sorted(z.namelist()),['config.json','manifest.json','niu.db'])
                copied=root/'backup.db';copied.write_bytes(z.read('niu.db'))
            b=niu.Store(copied)
            try:
                self.assertIsNone(b.get('dash_control_policy'));self.assertIsNone(b.get(niu.DASH_PREPARE_AUDIT_KEY))
                self.assertEqual(b.get(niu.DASH_RECEIPT_PREFIX+self.rid)['state'],'unknown')
                self.assertTrue(niu.unresolved_trial(b))
            finally:b.close()
    def test_rc71_stale_only_rechecks_existing_get_and_prepares_when_fresh(self):
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=240),self.snap(age=2)]
        with patch('niu.http') as wire,patch('niu.time.sleep') as sleep:
            code,p,_=self.request('prepare',{'request_id':self.rid,'action':ACTION})
            self.assertEqual(code,200,p);self.assertEqual(p['stage'],'prepare')
            self.assertLessEqual(p['ageSeconds'],30);self.assertGreaterEqual(p['ageSeconds'],0)
            sleep.assert_called_once_with(3);wire.assert_not_called()
        self.assertEqual(self.bot.niu.query.call_count,1)
        self.assertEqual(self.bot.niu.snapshot_for.call_count,2)
        for call in self.bot.niu.snapshot_for.call_args_list:
            self.assertEqual(call.args[0],SN1);self.assertLessEqual(call.kwargs['timeout'],8)
        self.assertIsNone(self.store.get('last_trial'))

    def test_rc71_persistent_stale_bounded_exact_age_and_local_audit(self):
        sample=self.snap(age=240);sample['data']['secret']='never-log-this'
        self.bot.niu.snapshot_for.side_effect=[sample,sample,sample]
        with patch('niu.http') as wire,patch('niu.time.sleep') as sleep:
            code,p,_=self.request('prepare',{'request_id':self.rid,'action':ACTION})
            self.assertEqual(code,409,p);wire.assert_not_called()
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[3,5])
        self.assertEqual(p['stage'],'prepare');self.assertEqual(p['reasons'],['telemetry_stale'])
        self.assertGreaterEqual(p['ageSeconds'],240);self.assertGreaterEqual(p['retryAfter'],0)
        self.assertIs(p['sent'],False)
        self.assertEqual(self.bot.niu.snapshot_for.call_count,3)
        self.assertIsNone(self.store.get('last_trial'))
        self.assertIsNone(self.store.get(niu.DASH_RECEIPT_PREFIX+self.rid))
        audit=self.store.get(niu.DASH_PREPARE_AUDIT_KEY)
        self.assertEqual(len(audit),1);self.assertEqual(audit[0]['reasons'],['telemetry_stale'])
        self.assertEqual(audit[0]['ageSeconds'],p['ageSeconds']);self.assertEqual(audit[0]['stage'],'prepare')
        raw=json.dumps(audit)
        for secret in ('never-log-this',SN1,READ,CONTROL,self.rid):self.assertNotIn(secret,raw)

    def test_rc71_combined_stale_moving_never_rechecks_and_future_is_distinct(self):
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=240,nowSpeed=20)]
        with patch('niu.http') as wire,patch('niu.time.sleep') as sleep:
            _,p,_=self.request('prepare',{'request_id':self.rid,'action':ACTION})
            self.assertEqual(p['reasons'],['telemetry_stale','vehicle_moving'])
            sleep.assert_not_called();wire.assert_not_called()
        self.assertEqual(self.bot.niu.snapshot_for.call_count,1)
        self.assertEqual(niu.dash_control_evidence(self.snap(age=-10),ACTION)[0],['telemetry_time_future'])
        self.assertEqual(niu.dash_control_evidence(self.snap(infoTimestamp=None),ACTION)[0],['telemetry_time_unknown'])

    def test_rc71_short_deadline_skips_recheck_and_expired_queue_is_audited(self):
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=240)]
        with patch('niu.http') as wire,patch('niu.time.sleep') as sleep:
            code,p,_=self.request('prepare',{'request_id':self.rid,'action':ACTION},deadline=time.monotonic()+2)
            self.assertEqual(code,409);self.assertEqual(p['reasons'],['telemetry_stale'])
            sleep.assert_not_called();wire.assert_not_called()
        self.assertEqual(self.bot.niu.snapshot_for.call_count,1)
        code,p,_=self.request('prepare',{'request_id':str(uuid.uuid4()),'action':ACTION},deadline=time.monotonic()-1)
        self.assertEqual(code,409);self.assertEqual(p['reasons'],['preflight_deadline'])
        self.assertEqual(self.bot.niu.snapshot_for.call_count,1)

    def test_rc71_execute_final_stale_recheck_once_then_verified_acc(self):
        p=self.prepare()
        self.bot.niu.snapshot_for.side_effect=[self.snap(age=240),self.snap(age=10),self.snap(age=1,acc=True)]
        with patch('niu.http',return_value={'status':0}) as wire,patch('niu.time.sleep'):
            code,r,_=self.request('execute',p)
            self.assertEqual(code,200,r);self.assertEqual(r['state'],'success')
            self.assertEqual(wire.call_count,1)
        self.assertEqual(self.request('result/'+self.rid)[1]['stage'],'result')

    def test_rc71_revoked_policy_cannot_observe_old_failed_receipt(self):
        p=self.prepare()
        self.bot.niu.snapshot_for.side_effect=lambda sn,v,**kw:self.snap(sn,nowSpeed=3)
        self.assertIs(self.request('execute',p)[1]['sent'],False)
        self.store.set('dash_control_policy',None)
        code,r,_=self.request('execute',p)
        self.assertEqual(code,403);self.assertNotIn('sent',r);self.assertNotIn('request_id',r)

    def test_rc71_prepare_audit_is_bounded_and_rate_reason_is_specific(self):
        for _ in range(40):
            self.request('prepare',{'invalid':'raw private value'})
        self.assertEqual(len(self.store.get(niu.DASH_PREPARE_AUDIT_KEY)),32)
        self.assertNotIn('raw private value',json.dumps(self.store.get(niu.DASH_PREPARE_AUDIT_KEY)))
        self.bot.niu.query.assert_not_called()
        self.store.set('dash_control_rate:'+A,time.time()-2)
        code,p,_=self.request('prepare',{'request_id':self.rid,'action':ACTION})
        self.assertEqual(code,429);self.assertEqual(p['reasons'],['rate_limited'])
        self.assertGreater(p['retryAfter'],0);self.assertLessEqual(p['retryAfter'],28)
        self.bot.niu.query.assert_not_called()

    def test_rc71_control_decision_matches_rc7_strict_gate(self):
        import itertools
        for action in niu.DASH_ACTIONS:
            for speed,acc,charging,online,lock in itertools.product((None,0,1,-1),(None,True,False),(None,True,False),(None,True,False),(None,True,False)):
                s=self.snap(nowSpeed=speed,isAccOn=acc,isCharging=charging,isConnected=online,lockStatus=lock)
                old=bool(niu.control_reasons(s,niu.DASH_ACTIONS[action])) or (action in ('acc_on','seat') and niu.boolean(lock,'yes','no')!='yes')
                self.assertEqual(bool(niu.dash_control_reasons(s,action)),old)
        for action in niu.DASH_ACTIONS:self.assertIn('telemetry_stale',niu.dash_control_reasons(self.snap(age=31,acc=action=='acc_off'),action))

    def test_rc71_diagnostic_cli_is_read_only_and_redacted(self):
        import tempfile,pathlib,io,contextlib
        with tempfile.TemporaryDirectory() as tmp:
            db=pathlib.Path(tmp)/'state.db';store=niu.Store(db)
            store.set(niu.DASH_PREPARE_AUDIT_KEY,[{'at':niu.utc_now(),'stage':'prepare','action':'seat','error':'control_precondition_failed','reasons':['telemetry_stale'],'ageSeconds':123.5,'retryAfter':20,'vehicleRef':'hidden-vehicle','requestRef':'hidden-request'}])
            store.close();before=db.read_bytes();output=io.StringIO()
            with patch.object(niu,'DB',db),contextlib.redirect_stdout(output),patch('niu.http') as wire:
                niu.dash_control_diagnostics_cli();wire.assert_not_called()
            self.assertEqual(db.read_bytes(),before)
            obj=json.loads(output.getvalue());self.assertEqual(obj['reasons'],['telemetry_stale'])
            self.assertEqual(obj['ageSeconds'],123.5);self.assertNotIn('vehicleRef',obj);self.assertNotIn('requestRef',obj)

    def test_read_provenance_does_not_invent_battery_time(self):
        s=self.snap()
        s['data']['batteries']={'compartmentA':{'isConnected':True,'batteryCharging':77}}
        d=niu.dash_status(s,READ)
        self.assertIsNone(d['batteryReportedAt'])
        self.assertIsNone(d['batteries']['A']['reportedAt'])
        self.assertEqual(d['vehicleReportedAt'],d['reportedAt'])
        self.assertNotEqual(d['queriedAt'],d['reportedAt'])
