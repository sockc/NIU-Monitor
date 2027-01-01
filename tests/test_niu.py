import unittest
from unittest.mock import patch
import tempfile
from pathlib import Path
import niu

C={'account':'test','password':'test','telegram_token':'123:abc','owner_ids':[42],'vehicle_index':0}
class Test(unittest.TestCase):
    def test_owner_private_only(self):
        msg={'from':{'id':42},'chat':{'id':42,'type':'private'}}
        self.assertTrue(niu.allowed(msg,[42])); self.assertFalse(niu.allowed(msg,[99]))
        msg['chat']['type']='group';self.assertFalse(niu.allowed(msg,[42]))
    def test_config(self):
        self.assertEqual(niu.validate_config(C),C)
        with self.assertRaises(ValueError):niu.validate_config(dict(C,owner_ids=[]))
    @patch('niu.http')
    def test_read_only(self,http):
        a=niu.Niu(C,allow_login=True)
        with self.assertRaises(niu.APIError):a.query('/remote/control')
        http.assert_not_called()
        http.side_effect=[{'data':{'token':{'access_token':'x'}}},{'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}},{'status':0,'data':{'isConnected':True}}]
        s=a.snapshot();self.assertTrue(s['data']['isConnected']);self.assertEqual(http.call_count,3)
    @patch('niu.http')
    def test_reject_shared(self,http):
        http.side_effect=[{'data':{'token':{'access_token':'x'}}},{'status':0,'data':{'items':[{'sn_id':'x','isMaster':False}]}}]
        with self.assertRaisesRegex(niu.APIError,'owner_required'):niu.Niu(C,allow_login=True).snapshot()
    def test_store_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'db';s=niu.Store(p);s.set('offset',123);s.close();s=niu.Store(p);self.assertEqual(s.get('offset'),123);s.close()
    def test_missing_fields(self):
        out=niu.format_status({'data':{},'queried_at':'now'});self.assertIn('未知',out);self.assertNotIn('已设防',out)
    def test_fx_fields(self):
        s={'data':{'lockStatus':1,'isFortificationOn':'0','isConnected':True,'isAccOn':0,'isCharging':0,'infoTimestamp':1797671887624,'centreCtrlBattery':100,'front_wheel_pressure':0,'back_wheel_pressure':0,'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':73}}},'queried_at':'2026-12-19T09:19:36.995059+00:00'}
        out=niu.format_status(s)
        for expected in ('已锁定','0（待实车核对）','A仓 73%','中控电池：100%','前轮胎压：暂无有效数据','1 分 29 秒前','2026-12-19 17:19:36'):
            self.assertIn(expected,out)
    def test_battery_disconnected(self):
        self.assertIn('未获得',niu.battery_soc({'batteries':{'compartmentA':{'isConnected':False,'batteryCharging':0}}}))
        self.assertIn('未获得',niu.battery_soc({'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':101}}}))
        self.assertEqual(niu.battery_soc({'batteries':{'compartmentA':{'isConnected':'1','batteryCharging':'0'}}}),'A仓 0%')
    def test_timestamp_and_tire_invalid(self):
        self.assertEqual(niu.local_time(0),'未知');self.assertEqual(niu.local_time('garbage'),'未知')
        self.assertEqual(niu.pressure_raw(-1),'暂无有效数据');self.assertIn('单位待核实',niu.pressure_raw(250))
    @patch('niu.http')
    def test_no_unauthorized_requests(self,http):
        b=niu.Bot(C,type('S',(),{'get':lambda *_:None})());b.handle({'message':{'chat':{'id':99,'type':'private'},'from':{'id':99},'text':'/status'}});http.assert_not_called()

class ConfirmationTest(unittest.TestCase):
    @patch('builtins.input',return_value=' authorize ')
    def test_ascii_confirmation(self,inp):niu.confirm_keyword('AUTHORIZE')
    def test_rejects_wrong_confirmation(self):
        for value in ('','AUTHORIZE:','AUTHORIZE\u200b','ＡＵＴＨＯＲＩＺＥ','TRIAL','no'):
            with patch('builtins.input',return_value=value):
                with self.assertRaisesRegex(niu.APIError,'trial_cancelled'):niu.confirm_keyword('AUTHORIZE')

class AuthCacheTest(unittest.TestCase):
    @patch('niu.http')
    def test_reuse_across_process_objects(self,http):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'auth.json';cache=niu.AuthCache(path,'config1')
            http.side_effect=[{'data':{'token':{'access_token':'test-token','expires_in':3600}}},{'status':0,'data':{'items':[]}}, {'status':0,'data':{'items':[]}}]
            niu.Niu(C,cache,allow_login=True).query('/v5/scooter/list');niu.Niu(C,niu.AuthCache(path,'config1')).query('/v5/scooter/list')
            self.assertEqual(http.call_count,3);self.assertEqual(sum('oauth2/token' in call.args[0] for call in http.call_args_list),1)
            self.assertEqual(path.stat().st_mode & 0o777,0o600);self.assertIsNone(niu.Niu(C,niu.AuthCache(path,'config2')).token)
    @patch('niu.http')
    def test_login_failure_cooldown_persists(self,http):
        with tempfile.TemporaryDirectory() as d:
            cache=niu.AuthCache(Path(d)/'auth.json','config1');http.return_value={'code':123,'message':'操作频繁，请稍后重试，sensitive-test'}
            with self.assertRaisesRegex(niu.APIError,'login_rate_limited'):niu.Niu(C,cache,allow_login=True).login()
            with self.assertRaisesRegex(niu.APIError,'login_cooldown'):niu.Niu(C,cache,allow_login=True).login()
            self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_expired_cached_token_invalidated(self,http):
        with tempfile.TemporaryDirectory() as d:
            cache=niu.AuthCache(Path(d)/'auth.json','cfg');cache.save('old',niu.time.time()+100,0)
            http.side_effect=[niu.APIError('http_error',401),{'data':{'token':{'access_token':'new','expires_in':3600}}},{'status':0,'data':{}}]
            with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):niu.Niu(C,cache).query('/v5/scooter/list')
            self.assertIsNone(cache.load()['token']);self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_default_no_password_login(self,http):
        with tempfile.TemporaryDirectory() as d:
            cache=niu.AuthCache(Path(d)/'auth.json','cfg')
            with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):niu.Niu(C,cache).query('/v5/scooter/list')
            cache.save(None,0,niu.time.time()-1)
            with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):niu.Niu(C,cache).query('/v5/scooter/list')
            http.assert_not_called()
    def test_cache_permission(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'auth.json';p.write_text('{}');p.chmod(0o644)
            with self.assertRaisesRegex(niu.APIError,'unsafe_auth_cache_permissions'):niu.AuthCache(p,'cfg').load()
    def test_login_error_redacted(self):
        err=niu.login_error({'code':13,'message':'验证码 1234567 account hidden'});self.assertEqual(err.kind,'login_verification_required');self.assertEqual(err.status,13);self.assertNotIn('1234567',str(err))

class TelegramMenuTest(unittest.TestCase):
    def setUp(self):
        self.bot=niu.Bot(C,type('S',(),{'get':lambda *_:None})())
        self.snap={'model':'FX','expire_time':'2027-01-01','data':{'postion':{'lat':'23.13','lng':'113.28'},'gpsTimestamp':1797671887624,'infoTimestamp':1797671887624,'isConnected':True,'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':49}}},'queried_at':'2026-12-19T09:19:36.995059+00:00'}
    def msg(self,command='/start',sender=42,chat_type='private'):
        return {'message':{'chat':{'id':sender,'type':chat_type},'from':{'id':sender},'text':command}}
    def cb(self,action='status',sender=42,chat_type='private'):
        return {'callback_query':{'id':'abc','from':{'id':sender},'data':action,'message':{'chat':{'id':sender,'type':chat_type},'message_id':9,'text':'previous'}}}
    def test_start_panel(self):
        with patch.object(self.bot,'snapshot',return_value=self.snap),patch.object(self.bot,'api') as api:
            self.bot.handle(self.msg());method,params=api.call_args.args
            self.assertEqual(method,'sendMessage');self.assertEqual(params['chat_id'],42);self.assertEqual(params['reply_markup'],niu.MENU);self.assertIn('49%',params['text']);self.assertIn(niu.VERSION,params['text'])
    def test_callback_ack_and_edit(self):
        with patch.object(self.bot,'report_panel',return_value='电池详情') as report,patch.object(self.bot,'snapshot') as snap,patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('battery'));self.assertEqual([x.args[0] for x in api.call_args_list],['answerCallbackQuery','editMessageText']);self.assertIn('电池详情',api.call_args.args[1]['text'])
            report.assert_called_once_with('battery');snap.assert_not_called()
    def test_callback_rejects_nonowner_and_group_and_unknown_action(self):
        with patch.object(self.bot,'snapshot') as snap,patch.object(self.bot,'api') as api:
            for cb in (self.cb('location',99),self.cb('location',42,'group'),self.cb('unlock'),self.cb('location',43)):
                self.bot.handle(cb)
            snap.assert_not_called();api.assert_not_called()
    def test_location_pin_with_time(self):
        with patch.object(self.bot,'snapshot',return_value=self.snap),patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('location'));self.assertEqual([x.args[0] for x in api.call_args_list],['answerCallbackQuery','sendMessage','sendLocation']);pin=api.call_args.args[1];self.assertEqual(pin['chat_id'],42);self.assertAlmostEqual(pin['latitude'],23.13,places=1);self.assertNotEqual(pin['longitude'],113.28);self.assertIn('最后已知',api.call_args_list[1].args[1]['text'])
    def test_invalid_location_no_pin(self):
        snap=dict(self.snap,data={'postion':{'lat':0,'lng':0},'gpsTimestamp':0})
        with patch.object(self.bot,'snapshot',return_value=snap),patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('location'));self.assertEqual([x.args[0] for x in api.call_args_list],['answerCallbackQuery','editMessageText']);self.assertIn('未发送地图',api.call_args.args[1]['text'])
    def test_service_expiry(self):
        self.assertIn('2027-01-01',niu.format_service(self.snap));self.assertIn('时区未确认',niu.format_service(self.snap))
    def test_location_timestamp_required(self):
        for ts in (None,0,1799999999999):
            s=dict(self.snap,data=dict(self.snap['data'],gpsTimestamp=ts));self.assertIsNone(niu.location_info(s))
    def test_readonly_path_gate_unchanged(self):
        self.assertNotIn('unlock',niu.ACTIONS); self.assertNotIn('lock',niu.ACTIONS)

class BatteryReportTest(unittest.TestCase):
    def setUp(self):
        self.report={'model':'FX','queried_at':'2026-12-23T00:00:00+00:00','data':{
            'batteryA':{'is_connected':True,'battery_charging':87,'battery_cycle':'0','battery_temperature':16,
                'bms_rated_vlt':'','bms_bat_to_cap':'','battery_total_mileage':4091695,'bmsId':'private-battery'},
            'battery_temperature_show':False,'battery_cycle_show':False,'slave_battery_charging':100,
            'dynamic_estimated_mileage':'76','standard_estimated_mileage':'56'}}
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.store=niu.Store(Path(self.temp.name)/'db');self.addCleanup(self.store.close)
        self.bot=niu.Bot(C,self.store);self.bot.niu.token='test';self.bot.niu.expires=niu.time.monotonic()+3600

    def test_extended_battery_real_shape(self):
        out=niu.format_battery_report(self.report)
        for s in ('电量：87%','温度：16°C','充电循环（云端值）：0 次','动态续航：76 km','标准续航：56 km','中控电量：100%','2026-12-23 08:00:00','电池里程原始值：4091695'):
            self.assertIn(s,out)
        self.assertNotIn('private-battery',out)
        self.assertNotIn('0 V',out)
        self.assertNotIn('0 Ah',out)

    def test_empty_and_disconnected_are_not_zero(self):
        report=dict(self.report,data={'batteryA':{'is_connected':True,'battery_charging':'','battery_temperature':None,'battery_cycle':False},'batteryB':{'is_connected':False,'battery_charging':50}})
        out=niu.format_battery_report(report)
        self.assertIn('电量：暂无数据',out);self.assertIn('温度：暂无数据',out)
        self.assertIn('充电循环（云端值）：暂无数据',out);self.assertIn('B仓：未连接',out)
        self.assertNotIn('50%',out)
        self.assertEqual(niu.report_num(10**500),'暂无数据')
        self.assertEqual(niu.report_num(0,'%',maximum=100),'0%')
        self.assertEqual(niu.report_num(101,'%',maximum=100),'暂无数据')

    def test_health_counts_not_no_fault_claim(self):
        report=dict(self.report,data={'batteries':{'compartmentA':{'isConnected':True,'gradeBattery':'100','faults':[],'healthRecords':[{'detail':'private'}]}}})
        out=niu.format_battery_health(report)
        self.assertIn('健康度（云端值）：100%',out);self.assertIn('故障记录：0 条',out)
        self.assertIn('健康记录：1 条',out);self.assertNotIn('private',out)
        self.assertIn('不代表',out)
        out=niu.format_battery_health(dict(report,data={'batteries':{'compartmentA':{'isConnected':True}}}))
        self.assertIn('故障记录：暂无数据',out);self.assertIn('健康度（云端值）：暂无数据',out)

    def test_stats_match_fields_only_no_unverified_units(self):
        report=dict(self.report,data={'items':[{'datas':{'passwd':'secret','nfc':2}}, {'datas':{'energy':0,'energy_use':12}},None,{'datas':{'mileage':2185,'mileage_total':4091695,'time':285}}]})
        out=niu.format_ride_stats(report)
        for s in ('骑行距离：2185','累计里程：4091695','骑行时长：285','耗电量：0','耗电统计：12','单位里程耗电：暂无数据','原始统计值'):
            self.assertIn(s,out)
        self.assertNotIn('secret',out);self.assertNotIn('nfc',out)
        report['data']['items'].append({'datas':{'mileage':99}})
        self.assertIn('骑行距离：暂无数据',niu.format_ride_stats(report))

    @patch('niu.http')
    def test_report_exact_get_owner_and_cache(self,http):
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'own','isMaster':True,'sku_name':'FX'}]}},{'status':0,'data':self.report['data']}]
        first=self.bot.report_panel('battery');self.assertEqual(first,self.bot.report_panel('battery'))
        self.assertEqual(http.call_count,2)
        self.assertEqual(http.call_args.args[0],'https://app-api.niu.com/v5/service/battery/get_battery_info?sn=own')
        self.assertNotIn('method',http.call_args.kwargs)
        self.assertIn('87%',first)
        self.assertIsNone(self.store.get('cloud_health'))
        self.bot.niu.expires=0
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):self.bot.report_panel('battery')
        self.assertEqual(http.call_count,2)

    @patch('niu.http')
    def test_all_report_routes_and_owner_denial(self,http):
        for action,path in niu.REPORT_ENDPOINTS.items():
            http.reset_mock()
            http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'own','isMaster':True}]}},{'status':0,'data':{}}]
            self.bot.niu.read_report(action)
            self.assertEqual(http.call_args.args[0],'https://app-api.niu.com'+path+'?sn=own')
        http.reset_mock();http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'other','isMaster':False}]}}]
        with self.assertRaisesRegex(niu.APIError,'owner_required'):self.bot.niu.read_report('battery')
        self.assertEqual(http.call_count,1)

    @patch('niu.http')
    def test_optional_failure_isolated_no_retry(self,http):
        owner={'status':0,'data':{'items':[{'sn_id':'own','isMaster':True}]}}
        http.side_effect=[owner,niu.APIError('http_error',500),owner,{'status':0,'data':{'isConnected':True}}]
        with self.assertRaisesRegex(niu.APIError,'http_error'):self.bot.report_panel('battery')
        with self.assertRaisesRegex(niu.APIError,'report_retry_wait'):self.bot.report_panel('battery')
        self.assertEqual(http.call_count,2);self.assertEqual(self.bot.retry_after,0)
        self.assertIsNone(self.store.get('cloud_health'))
        self.assertTrue(self.bot.snapshot()['data']['isConnected']);self.assertEqual(http.call_count,4)

    @patch('niu.http')
    def test_optional_auth_rejection_global(self,http):
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'own','isMaster':True}]}},niu.APIError('http_error',403)]
        with self.assertRaisesRegex(niu.APIError,'cloud_access_restricted'):self.bot.report_panel('battery')
        self.assertEqual(self.store.get('cloud_health')['state'],'cloud_access_restricted')
        self.assertEqual(len(self.bot.report_cache),0);self.assertIsNone(self.bot.niu.token)
        with self.assertRaises(niu.APIError):self.bot.snapshot()
        self.assertEqual(http.call_count,2)

    @patch('niu.http')
    def test_no_optional_poll_or_unauthorized_access(self,http):
        for cmd in ('/battery','/battery_health','/ride_stats'):
            self.bot.handle({'message':{'chat':{'id':99,'type':'private'},'from':{'id':99},'text':cmd}})
            self.bot.handle({'message':{'chat':{'id':42,'type':'group'},'from':{'id':42},'text':cmd}})
        self.bot.next_probe=niu.time.monotonic()+100
        self.bot.heartbeat()
        http.assert_not_called()

class TrialTest(unittest.TestCase):
    def setUp(self):
        import datetime as dt
        self.now=dt.datetime.now(dt.timezone.utc)
        self.base={'data':{'infoTimestamp':int((self.now.timestamp()-5)*1000),'nowSpeed':0,'isConnected':True,'isCharging':False,'isAccOn':False},'queried_at':self.now.isoformat()}
        self.api=__import__('unittest').mock.Mock();self.api.owner_vehicle.return_value=('vehicle0',{});self.api.snapshot_for.return_value=self.base;self.api.token='test';self.api.expires=niu.time.monotonic()+300
        self.store=__import__('unittest').mock.Mock();self.state={};self.store.get.side_effect=lambda k:self.state.get(k);self.store.set.side_effect=lambda k,v:self.state.update({k:dict(v)})
    def test_preflight(self):
        self.assertEqual(niu.control_reasons(self.base,'acc-on',self.now),[])
        self.assertTrue(niu.control_reasons(self.base,'acc-off',self.now))
        for field,value in [('infoTimestamp',0),('nowSpeed',20),('nowSpeed',None),('isConnected',False),('isCharging',True),('isAccOn',None)]:
            s=dict(self.base,data=dict(self.base['data'],**{field:value}));self.assertTrue(niu.control_reasons(s,'acc-on',self.now))
    @patch('niu.http')
    def test_wrong_identity_no_write(self,http):
        with self.assertRaisesRegex(niu.APIError,'vehicle_changed'):niu.local_trial(self.api,'acc-on','wrong',self.store)
        http.assert_not_called()
    @patch('niu.http')
    def test_pending_blocks_replay(self,http):
        self.state['last_trial']={'result':'pending'}
        with self.assertRaisesRegex(niu.APIError,'previous_trial_unresolved'):niu.local_trial(self.api,'acc-on','vehicle0',self.store)
        http.assert_not_called()
    @patch('niu.http')
    def test_speed_rejects_write(self,http):
        self.api.snapshot_for.return_value=dict(self.base,data=dict(self.base['data'],nowSpeed=1))
        with self.assertRaisesRegex(niu.APIError,'control_precondition_failed'):niu.local_trial(self.api,'acc-on','vehicle0',self.store)
        http.assert_not_called()
    @patch('niu.http')
    def test_timeout_once(self,http):
        http.side_effect=niu.APIError('network_or_json_error')
        self.assertEqual(niu.local_trial(self.api,'acc-on','vehicle0',self.store),'uncertain');self.assertEqual(http.call_count,1)
        with self.assertRaisesRegex(niu.APIError,'previous_trial_unresolved'):niu.local_trial(self.api,'acc-on','vehicle0',self.store)
        self.assertEqual(http.call_count,1)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_ack_requires_newer_observation(self,http,sleep):
        http.return_value={'status':0};self.assertEqual(niu.local_trial(self.api,'acc-on','vehicle0',self.store),'ack_unverified');self.assertEqual(http.call_count,1);self.assertEqual(sleep.call_count,3)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_cloud_observation(self,http,sleep):
        http.return_value={'status':0};post=dict(self.base,data=dict(self.base['data'],infoTimestamp=int((self.now.timestamp()-1)*1000),isAccOn=True));self.api.snapshot_for.side_effect=[self.base,post]
        self.assertEqual(niu.local_trial(self.api,'acc-on','vehicle0',self.store),'cloud_observed');self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_seat_ack_manual_only(self,http):
        http.return_value={'status':0,'data':{'cmd_id':'PRIVATE_ID','cmd_state':1}}
        self.assertEqual(niu.local_trial(self.api,'seat','vehicle0',self.store),'ack_unverified');self.assertEqual(http.call_count,1)
        self.assertEqual(self.state['last_trial']['command_diagnostic']['fields'][1]['value'],1)
        self.assertNotIn('PRIVATE_ID',str(self.state))
    @patch('niu.http')
    def test_default_cli_closed(self,http):
        with patch.dict(__import__('os').environ,{'NIU_ENABLE_LOCAL_TRIAL':'0'}):
            with self.assertRaisesRegex(niu.APIError,'local_interactive_trial_disabled'):niu.trial_cli('acc-on')
        http.assert_not_called()

class CommandDiagnosticTest(unittest.TestCase):
    def test_only_allowlisted_paths_and_redacted_values(self):
        response={'status':0,'cmdId':'SECRET_ID','cmdStatus':0,'token':'SECRET_TOKEN',
                  'data':{'cmd_id':123456789,'cmd_state':'pending','commandResult':'PRIVATE_STRING',
                          'cmdState':{'token':'NESTED_SECRET'},'other':{'cmd_status':2},'coordinates':[1,2]}}
        diag=niu.inspect_command_fields(response)
        fields={(f['path'],f['field']):f for f in diag['fields']}
        self.assertEqual(diag['data_type'],'object')
        self.assertEqual(fields[('root','cmdStatus')]['value'],0)
        self.assertEqual(fields[('data','cmd_state')]['value'],'pending')
        for key in [('root','cmdId'),('data','cmd_id'),('data','commandResult'),('data','cmdState')]:
            self.assertNotIn('value',fields[key])
        self.assertEqual(len(fields),6)
        result=str(diag)+niu.trial_command_report({'command_status':0,'command_diagnostic':diag})
        for secret in ('SECRET_ID','123456789','SECRET_TOKEN','PRIVATE_STRING','NESTED_SECRET','coordinates'):
            self.assertNotIn(secret,result)
    def test_empty_and_array_bounded(self):
        self.assertEqual(niu.inspect_command_fields({'status':0}),{'data_type':'absent','fields':[]})
        d=niu.inspect_command_fields({'data':[{'cmd_status':i} for i in range(20)]})
        self.assertEqual(d['data_type'],'array');self.assertEqual(len(d['fields']),3)
        self.assertEqual([x['value'] for x in d['fields']],[0,1,2])
    def test_unrecognized_values_never_interpreted(self):
        for v in ('1234567890','arbitrary-url',{},[],1234567890,None,1.5):
            d=niu.inspect_command_fields({'cmdState':v})
            self.assertNotIn('value',d['fields'][0])
    def test_output_bounded(self):
        obj={k:'pending' for k in niu.COMMAND_ID_FIELDS+niu.COMMAND_STATE_FIELDS}
        d=niu.inspect_command_fields(dict(obj,data=[obj,obj,obj]))
        self.assertEqual(len(d['fields']),48)
        msg=niu.trial_command_report({'command_status':0,'command_diagnostic':d})
        self.assertIn('其余 36 个',msg);self.assertLess(len(msg),2000)

class BackupTest(unittest.TestCase):
    def test_backup_restore_structure(self):
        self.roundtrip(False)

    @unittest.skipUnless(__import__("os").environ.get("NIU_TEST_GPG")=="1", "requires operational GPG agent; enable on VPS")
    def test_encrypted_restore(self):
        self.roundtrip(True)

    def roundtrip(self, actual_gpg):
        import os, subprocess, json
        from unittest.mock import patch
        real_run=subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); old=root/'old'; new=root/'new'; backup=root/'test.gpg'; home=root/'gpg';home.mkdir(mode=0o700)
            def gpg(args,**kw):
                if not actual_gpg:
                    __import__('shutil').copyfile(args[-1],args[args.index('--output')+1]);return
                return real_run([args[0],'--homedir',str(home),'--batch','--pinentry-mode','loopback','--passphrase-fd','0',*args[1:]],input=b'test-only-password\n',stdout=subprocess.DEVNULL,stderr=None,**kw)
            with patch.object(niu,'CFG',old/'config/config.json'),patch.object(niu,'DATA',old/'data'),patch.object(niu,'DB',old/'data/niu.db'),patch.object(niu.subprocess,'run',gpg):
                niu.secure_dir(niu.CFG.parent);niu.secure_dir(niu.DATA);niu.atomic_write(niu.CFG,json.dumps(C).encode());s=niu.Store(niu.DB);s.set('offset',55);s.set('auth_incident',{'kind':'manual_authorization_required','sent':[42]});s.set('cloud_last_success','2026-01-01');s.set('telegram_arm',{'nonce':'test-private'});s.set('telegram_control_policy',{'owner':42,'vehicle':'test-private'});s.close();niu.AuthCache(niu.DATA/'auth-cache.json','test').save('old-token',niu.time.time()+300,0,refresh_token='refresh-secret',refresh_expires_at=niu.time.time()+3600)
                niu.backup(backup)
                self.assertEqual(backup.stat().st_mode & 0o777,0o600)
                if actual_gpg:self.assertNotIn(b'telegram_token',backup.read_bytes())
            with patch.object(niu,'CFG',new/'config/config.json'),patch.object(niu,'DATA',new/'data'),patch.object(niu,'DB',new/'data/niu.db'),patch.object(niu.subprocess,'run',gpg):
                niu.restore(backup);self.assertEqual(niu.read_config(),C);s=niu.Store(niu.DB);self.assertEqual(s.get('offset'),55);self.assertIsNone(s.get('auth_incident'));self.assertIsNone(s.get('cloud_last_success'));self.assertIsNone(s.get('telegram_arm'));self.assertIsNone(s.get('telegram_control_policy'));s.close();self.assertFalse((niu.DATA/'auth-cache.json').exists())
                with self.assertRaises(ValueError):niu.restore(backup)


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=niu.Store(self.root/'db');self.addCleanup(self.store.close)
        self.auth=niu.AuthCache(self.root/'auth.json','cfg')
        self.auth.save('valid',niu.time.time()+3600,0)
        self.bot=niu.Bot(C,self.store,self.auth)
    @patch('niu.http')
    def test_health_no_cloud(self,http):
        with patch.object(self.bot,'api') as api:
            self.bot.handle({'message':{'chat':{'id':42,'type':'private'},'from':{'id':42},'text':'/health'}})
            self.assertIn('服务状态',api.call_args.args[1]['text'])
            self.assertIn('尚无本次有效验证',api.call_args.args[1]['text'])
        http.assert_not_called()
    @patch('niu.http')
    def test_probe_only_list_and_interval(self,http):
        http.return_value={'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}}
        self.bot.heartbeat();self.bot.heartbeat()
        self.assertEqual(http.call_count,1)
        self.assertTrue(http.call_args.args[0].endswith('/v5/scooter/list'))
        self.assertGreater(self.bot.next_probe-niu.time.monotonic(),1798)
        self.assertIn('最近云端验证成功',self.bot.health())
        self.assertNotIn('最近云端验证成功',niu.Bot(C,self.store,self.auth).health())
    @patch('niu.http')
    def test_expired_notifies_once_across_restart(self,http):
        self.bot.niu.expires=0
        with patch.object(self.bot,'api') as api:
            self.bot.heartbeat();self.bot.heartbeat()
            self.assertEqual(api.call_count,1)
            self.assertEqual(api.call_args.args[1]['chat_id'],42)
            self.assertIn('已暂停',api.call_args.args[1]['text'])
        self.auth.save(None,0,0)
        b=niu.Bot(C,self.store,self.auth)
        with patch.object(b,'api') as api:b.heartbeat();api.assert_not_called()
        http.assert_not_called()
    @patch('niu.http')
    def test_401_pauses_and_notifies_no_login(self,http):
        http.side_effect=niu.APIError('http_error',401)
        with patch.object(self.bot,'api') as api:self.bot.heartbeat();self.bot.heartbeat();self.assertEqual(api.call_count,1)
        self.assertEqual(http.call_count,1);self.assertIsNone(self.auth.load()['token'])
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):self.bot.snapshot()
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_429_pause_persists_and_no_query(self,http):
        http.side_effect=niu.APIError('http_error',429)
        with patch.object(self.bot,'api') as api:self.bot.heartbeat();self.assertEqual(api.call_count,1)
        self.assertEqual(http.call_count,1);self.assertEqual(self.auth.load()['token'],'valid')
        b=niu.Bot(C,self.store,self.auth)
        with self.assertRaisesRegex(niu.APIError,'cloud_read_paused'):b.snapshot()
        with patch.object(b,'api') as api:b.heartbeat();api.assert_not_called()
        self.assertEqual(http.call_count,1)
        self.assertGreater(b.niu.read_after-niu.time.monotonic(),1798)
    @patch('niu.http')
    def test_business_rate_limit(self,http):
        http.return_value={'status':'20021','message':'hidden'}
        with self.assertRaisesRegex(niu.APIError,'cloud_read_paused'):self.bot.niu.owner_vehicle()
        self.assertGreater(self.bot.niu.read_after,niu.time.monotonic())
    @patch('niu.http')
    def test_403_restricts(self,http):
        http.side_effect=niu.APIError('http_error',403)
        with patch.object(self.bot,'api') as api:self.bot.heartbeat();self.bot.heartbeat();self.assertEqual(api.call_count,1)
        self.assertEqual(http.call_count,1);self.assertIsNone(self.auth.load()['token'])
        self.assertEqual(self.bot.auth_problem(),'cloud_access_restricted')
    @patch('niu.http')
    def test_transient_failure_backoff(self,http):
        http.side_effect=niu.APIError('network_or_json_error')
        self.bot.heartbeat();self.bot.heartbeat()
        with self.assertRaisesRegex(niu.APIError,'cloud_retry_wait'):self.bot.snapshot()
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_notification_retry_and_multiple_owners(self,http):
        b=niu.Bot(dict(C,owner_ids=[42,43]),self.store,self.auth);b.niu.expires=0
        def send(method,params):
            if params['chat_id']==42:raise niu.APIError('http_error',403)
        with patch.object(b,'api',side_effect=send) as api:
            b.heartbeat();b.heartbeat();self.assertEqual(api.call_count,2)
            self.assertEqual(self.store.get('auth_incident')['sent'],[43])
            b.alert_retry[('auth_incident',42)]=0;api.side_effect=None;b.heartbeat()
            self.assertEqual(api.call_count,3)
            self.assertEqual(set(self.store.get('auth_incident')['sent']),{42,43})
        http.assert_not_called()
    @patch('niu.http')
    def test_reauthorize_then_new_incident(self,http):
        self.bot.niu.expires=0
        with patch.object(self.bot,'api'):self.bot.heartbeat()
        http.return_value={'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}}
        restarted=niu.Bot(C,self.store,self.auth)
        with patch.object(restarted,'api') as api:
            restarted.heartbeat();api.assert_not_called();self.assertIsNone(self.store.get('auth_incident'))
            restarted.niu.expires=0;restarted.heartbeat();self.assertEqual(api.call_count,1)
    @patch('niu.http')
    def test_cached_snapshot_not_served_after_expiry(self,http):
        self.bot.cache={'fake':'cached'};self.bot.last_query=niu.time.monotonic();self.bot.niu.expires=0
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):self.bot.snapshot()
        self.assertIsNone(self.bot.cache);http.assert_not_called()



class RefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.cache=niu.AuthCache(Path(self.tmp.name)/'auth.json','cfg')
        self.wall=niu.time.time()
    def saved(self,**kwargs):
        self.cache.save('access-old',self.wall+3600,0,**kwargs)
    def test_expiry_sources(self):
        for data,ttl,source in [
            ({},3540,'fallback'),
            ({'expires_in':3600},3540,'expires_in'),
            ({'expires_in':'7200'},7140,'expires_in'),
            ({'token_expires_in':int(self.wall)+86400},86340-int(self.wall%1>0),'token_expires_in'),
            ({'expires_in':0},0,'expires_in'),
            ({'token_expires_in':int(self.wall)-1},0,'token_expires_in'),
            ({'expires_in':3600,'token_expires_in':int(self.wall)+7200},3540,'both')]:
            value,kind=niu.access_ttl(data,self.wall);self.assertAlmostEqual(value,ttl,delta=1);self.assertEqual(kind,source)
    @patch('niu.http')
    def test_login_saves_credentials_and_fields(self,http):
        http.return_value={'status':0,'data':{'token':{'access_token':'a','refresh_token':'r','token_expires_in':int(self.wall)+86400,'refresh_token_expires_in':int(self.wall)+864000}}}
        a=niu.Niu(C,self.cache,allow_login=True);a.login()
        b=niu.Niu(C,self.cache)
        self.assertEqual(b.token,'a');self.assertEqual(b.refresh_token,'r')
        self.assertGreater(b.expires-niu.time.monotonic(),86000)
        self.assertEqual(b.expiry_source,'token_expires_in');self.assertTrue(b.refresh_available())
        self.assertEqual(self.cache.path.stat().st_mode & 0o777,0o600)
    @patch('niu.http')
    def test_manual_refresh_rotates_without_password(self,http):
        self.saved(refresh_token='old-refresh',refresh_expires_at=self.wall+86400)
        a=niu.Niu(C,self.cache,allow_refresh=True)
        def response(*args,**kw):
            self.assertIsNone(self.cache.load()['refresh_token'])
            self.assertIsNone(self.cache.load()['token'])
            self.assertEqual(self.cache.load()['refresh_result'],'failed_or_interrupted')
            self.assertEqual(args[2],{'app_id':'niu_ktdrr960','grant_type':'refresh_token','refresh_token':'old-refresh'})
            return {'status':0,'data':{'token':{'access_token':'new','refresh_token':'new-refresh','expires_in':7200}}}
        http.side_effect=response;a.refresh_once()
        self.assertEqual(self.cache.load()['token'],'new');self.assertEqual(self.cache.load()['refresh_token'],'new-refresh');self.assertEqual(a.refresh_result,'rotated')
        self.assertIsNone(a.refresh_expires_at)
        with self.assertRaisesRegex(niu.APIError,'manual_refresh_required'):a.refresh_once()
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_omitted_refresh_token_keeps_old_after_success(self,http):
        exp=int(self.wall)+86400
        self.saved(refresh_token='old-refresh',refresh_expires_at=exp)
        http.return_value={'data':{'token':{'access_token':'new','expires_in':3600}}}
        a=niu.Niu(C,self.cache,allow_refresh=True);a.refresh_once();self.assertEqual(a.refresh_token,'old-refresh');self.assertEqual(a.refresh_expires_at,exp);self.assertEqual(a.refresh_result,'retained')
    @patch('niu.http')
    def test_explicit_empty_refresh_not_retained(self,http):
        self.saved(refresh_token='old-refresh')
        http.return_value={'data':{'token':{'access_token':'new','refresh_token':'','expires_in':3600}}}
        a=niu.Niu(C,self.cache,allow_refresh=True);a.refresh_once();self.assertFalse(a.refresh_available());self.assertEqual(a.refresh_result,'missing')
    @patch('niu.http')
    def test_no_automatic_refresh_or_password_on_expiry(self,http):
        self.cache.save('old',self.wall-1,0,refresh_token='old-refresh')
        a=niu.Niu(C,self.cache);self.assertTrue(a.refresh_available())
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):a.query('/v5/scooter/list')
        with self.assertRaisesRegex(niu.APIError,'manual_refresh_required'):a.refresh_once()
        http.assert_not_called()
    @patch('niu.http')
    def test_expired_refresh_preflight(self,http):
        self.saved(refresh_token='old-refresh',refresh_expires_at=self.wall-1)
        with self.assertRaisesRegex(niu.APIError,'refresh_token_unavailable'):niu.Niu(C,self.cache,allow_refresh=True).refresh_once()
        http.assert_not_called()
    @patch('niu.http')
    def test_rate_limit_failure_does_not_replay(self,http):
        self.saved(refresh_token='old-refresh')
        http.return_value={'status':20021,'message':'sensitive text'}
        with self.assertRaisesRegex(niu.APIError,'login_rate_limited'):niu.Niu(C,self.cache,allow_refresh=True).refresh_once()
        a=niu.Niu(C,self.cache,allow_refresh=True)
        self.assertFalse(a.refresh_available());self.assertIsNone(a.token);self.assertGreater(a.read_after-niu.time.monotonic(),1798)
        with self.assertRaisesRegex(niu.APIError,'login_cooldown'):a.refresh_once()
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_timeout_and_interrupted_refresh_fail_closed(self,http):
        self.saved(refresh_token='old-refresh')
        http.side_effect=niu.APIError('network_or_json_error')
        with self.assertRaisesRegex(niu.APIError,'network_or_json_error'):niu.Niu(C,self.cache,allow_refresh=True).refresh_once()
        result=self.cache.load();self.assertIsNone(result['token']);self.assertIsNone(result['refresh_token']);self.assertEqual(result['refresh_result'],'failed_or_interrupted')
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_server_rejection_clears_refresh(self,http):
        self.saved(refresh_token='old-refresh')
        http.side_effect=niu.APIError('http_error',401)
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):niu.Niu(C,self.cache).query('/v5/scooter/list')
        self.assertIsNone(self.cache.load()['refresh_token']);self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_rc5_cache_still_valid_and_metadata_redacted(self,http):
        import io, contextlib, json
        self.cache.path.write_text(json.dumps({'binding':'cfg','token':'secret-access','expires_at':self.wall+100,'not_before':0,'read_after':0}));self.cache.path.chmod(0o600)
        a=niu.Niu(C,self.cache);self.assertEqual(a.token,'secret-access');self.assertEqual(a.expiry_source,'legacy')
        buf=io.StringIO()
        with contextlib.redirect_stdout(buf):niu.print_auth_meta(a)
        self.assertNotIn('secret-access',buf.getvalue());self.assertIn('来源未知',buf.getvalue())
        http.assert_not_called()



class AutoRefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);self.auth=niu.AuthCache(root/'auth.json','cfg')
        self.store=niu.Store(root/'db');self.addCleanup(self.store.close);self.wall=niu.time.time()
        self.owner={'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}}
        self.renewed={'status':0,'data':{'token':{'access_token':'new','refresh_token':'r2','token_expires_in':int(self.wall)+7*86400,'refresh_token_expires_in':int(self.wall)+30*86400}}}
    def bot(self,ttl=3600,refresh_ttl=30*86400,result='retained',source='token_expires_in',last=None,enabled=True,pause=0):
        self.auth.save('access',self.wall+ttl,0,self.wall+pause if pause else 0,refresh_token='r',refresh_expires_at=self.wall+refresh_ttl if refresh_ttl is not None else None,expiry_source=source,refresh_result=result,last_refresh_at=last)
        return niu.Bot(C,self.store,self.auth,auto_refresh=enabled)
    @patch('niu.http')
    def test_rc6_fresh_upgrade_no_immediate_refresh(self,http):
        b=self.bot(ttl=7*86400-60);http.return_value=self.owner;b.heartbeat()
        self.assertEqual(http.call_count,1);self.assertTrue(http.call_args.args[0].endswith('/scooter/list'))
        self.assertAlmostEqual(b.niu.auto_refresh_at()-niu.time.time(),6*86400-60,delta=2)
        self.assertIn('自动续期：已开启',b.health())
    @patch('niu.http')
    def test_due_preflight_refresh_verify_once_and_notice(self,http):
        b=self.bot();http.side_effect=[self.owner,self.renewed,self.owner]
        with patch.object(b,'api') as api:
            b.heartbeat();b.heartbeat()
            self.assertEqual(api.call_count,1);self.assertIn('自动续期成功',api.call_args.args[1]['text'])
            self.assertEqual(http.call_count,3)
        self.assertEqual(http.call_args_list[1].args[2],{'app_id':'niu_ktdrr960','grant_type':'refresh_token','refresh_token':'r'})
        self.assertTrue(b.verified);self.assertEqual(self.auth.load()['token'],'new')
        self.assertGreater(b.niu.auto_refresh_at()-niu.time.time(),5*86400)
        self.assertIsNotNone(self.auth.load()['last_refresh_at'])
        http.side_effect=None;http.return_value=self.owner
        restarted=niu.Bot(C,self.store,self.auth,auto_refresh=True)
        with patch.object(restarted,'api') as api:restarted.heartbeat();api.assert_not_called()
        self.assertEqual(http.call_count,4)
    @patch('niu.http')
    def test_never_renew_unverified_unknown_or_disabled(self,http):
        http.return_value=self.owner
        for opts in ({'enabled':False},{'result':'issued'},{'source':'fallback'},{'refresh_ttl':None},{'refresh_ttl':-1},{'result':'review_required'},{'last':self.wall},{'ttl':-1}):
            b=self.bot(**opts);http.reset_mock()
            with patch.object(b,'api'):b.heartbeat()
            self.assertFalse(any('oauth2/token' in c.args[0] for c in http.call_args_list))
    @patch('niu.http')
    def test_earlier_refresh_expiry_schedules(self,http):
        b=self.bot(ttl=7*86400,refresh_ttl=3600);self.assertLess(b.niu.auto_refresh_at(),niu.time.time())
        http.side_effect=[self.owner,self.renewed,self.owner]
        with patch.object(b,'api'):b.heartbeat()
        self.assertEqual(http.call_count,3)
    @patch('niu.http')
    def test_preflight_rejected_no_refresh(self,http):
        b=self.bot();http.side_effect=niu.APIError('http_error',401)
        with patch.object(b,'api'):b.heartbeat();b.heartbeat()
        self.assertEqual(http.call_count,1);self.assertIsNone(self.auth.load()['refresh_token'])
    @patch('niu.http')
    def test_rate_pause_prevents_automatic_renewal(self,http):
        b=self.bot(pause=1800)
        with patch.object(b,'api'):b.heartbeat()
        http.assert_not_called()
    @patch('niu.http')
    def test_refresh_failure_no_retry_even_restart(self,http):
        b=self.bot();http.side_effect=[self.owner,niu.APIError('network_or_json_error')]
        with patch.object(b,'api') as api:
            b.heartbeat();b.heartbeat();self.assertEqual(api.call_count,1);self.assertIn('续期失败',api.call_args.args[1]['text'])
        self.assertEqual(http.call_count,2);self.assertFalse(b.niu.refresh_available())
        restart=niu.Bot(C,self.store,self.auth,auto_refresh=True)
        with patch.object(restart,'api') as api:restart.heartbeat();api.assert_not_called()
        self.assertEqual(http.call_count,2)
    @patch('niu.http')
    def test_refresh_rate_limit_no_retry(self,http):
        b=self.bot();http.side_effect=[self.owner,{'status':20021}]
        with patch.object(b,'api') as api:b.heartbeat();self.assertIn('续期失败',api.call_args.args[1]['text'])
        self.assertGreater(b.niu.read_after-niu.time.monotonic(),1798)
        with self.assertRaisesRegex(niu.APIError,'refresh_failed'):b.snapshot()
        self.assertEqual(http.call_count,2)
    @patch('niu.http')
    def test_unusual_short_response_manual_review_no_loop(self,http):
        b=self.bot();http.side_effect=[self.owner,{'data':{'token':{'access_token':'short','expires_in':3600}}},self.owner]
        with patch.object(b,'api') as api:
            b.heartbeat();b.heartbeat();self.assertIn('人工核对',api.call_args.args[1]['text'])
        self.assertEqual(http.call_count,3);self.assertEqual(self.auth.load()['refresh_result'],'review_required')
        self.assertIsNone(b.niu.auto_refresh_at())
    @patch('niu.http')
    def test_verify_failure_no_success_notice_no_auth_retry(self,http):
        b=self.bot();http.side_effect=[self.owner,self.renewed,niu.APIError('network_or_json_error')]
        with patch.object(b,'api') as api:
            b.heartbeat();b.heartbeat();api.assert_not_called()
            self.assertEqual(http.call_count,3)
            b.next_probe=0;b.retry_after=0;http.side_effect=None;http.return_value=self.owner;b.heartbeat()
            self.assertEqual(http.call_count,4);self.assertIn('自动续期成功',api.call_args.args[1]['text'])
    @patch('niu.http')
    def test_interrupted_cache_never_replays(self,http):
        self.auth.save(None,0,0,refresh_result='failed_or_interrupted',last_refresh_at=self.wall)
        b=niu.Bot(C,self.store,self.auth,auto_refresh=True)
        with patch.object(b,'api') as api:b.heartbeat();self.assertIn('续期失败',api.call_args.args[1]['text'])
        http.assert_not_called()
    @patch('niu.http')
    def test_health_no_live_renewal(self,http):
        b=self.bot();self.assertIn('计划续期',b.health());http.assert_not_called()



class NetworkRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);self.auth=niu.AuthCache(root/'auth.json','cfg');self.store=niu.Store(root/'db');self.addCleanup(self.store.close)
        self.auth.save('t',niu.time.time()+3600,0)
        self.bot=niu.Bot(C,self.store,self.auth)
    @patch('niu.OPENER.open')
    def test_transport_classification(self,op):
        import ssl,socket,urllib.error,http.client
        for ex,expected in [(TimeoutError('secret'),'network_timeout'),(urllib.error.URLError(socket.gaierror('secret')),'network_dns_error'),(urllib.error.URLError(ssl.SSLError('secret')),'network_tls_error'),(ConnectionResetError('secret'),'network_connection_error'),(http.client.IncompleteRead(b'secret'),'network_connection_error')]:
            op.side_effect=ex
            with self.assertRaises(niu.APIError) as ctx:niu.http('https://example.invalid')
            self.assertEqual(ctx.exception.kind,expected);self.assertNotIn('secret',str(ctx.exception))
    @patch('niu.OPENER.open')
    def test_response_classification(self,op):
        from unittest.mock import MagicMock
        res=MagicMock();op.return_value=res;res.__enter__.return_value=res
        for body,expected in [(b'<html>secret</html>','response_json_error'),(b'[]','invalid_response'),(b'\xff','response_json_error')]:
            res.read.return_value=body
            with self.assertRaisesRegex(niu.APIError,expected):niu.http('https://example.invalid')
    def test_exponential_backoff_reset_and_recovery(self):
        b=self.bot
        for delay in (30,60,120,240,300,300):
            b.mark_failure('network_timeout')
            self.assertAlmostEqual(b.retry_after-niu.time.monotonic(),delay,delta=1)
        b.mark_success()
        self.assertEqual(b.retry_after,0);self.assertEqual(b.read_failure_streak,0)
        self.assertIn('网络请求超时',b.health())
        b.mark_failure('network_dns_error');self.assertAlmostEqual(b.retry_after-niu.time.monotonic(),30,delta=1)
    @patch('niu.http')
    def test_restart_keeps_active_read_backoff(self,http):
        self.bot.mark_failure('network_connection_error');self.bot.mark_failure('network_connection_error')
        new=niu.Bot(C,self.store,self.auth);self.assertEqual(new.read_failure_streak,2)
        self.assertAlmostEqual(new.retry_after-niu.time.monotonic(),60,delta=1)
        new.heartbeat()
        with self.assertRaisesRegex(niu.APIError,'cloud_retry_wait'):new.snapshot()
        http.assert_not_called()
    def test_http_503_is_transient_tls_and_business_keep_conservative(self):
        for kind,status,delay in [('http_error',503,30),('network_tls_error',None,300),('business_error',None,300),('cloud_read_paused',None,300)]:
            self.bot.mark_failure(kind,status);self.assertAlmostEqual(self.bot.retry_after-niu.time.monotonic(),delay,delta=1)
        self.assertNotIn('http_error',niu.TRANSIENT_READ_ERRORS)
    @patch('niu.http')
    def test_repeated_server_errors_backoff_and_preserve_restart(self,http):
        for delay in (30,60,120,240,300,600,1800,3600,3600):
            self.bot.mark_failure('http_error',500,'/v5/scooter/list')
            self.assertAlmostEqual(self.bot.retry_after-niu.time.monotonic(),delay,delta=1)
        restarted=niu.Bot(C,self.store,self.auth)
        self.assertEqual(restarted.read_failure_streak,8)
        self.assertAlmostEqual(restarted.retry_after-niu.time.monotonic(),3600,delta=1)
        self.assertIn('车辆列表',restarted.health())
        restarted.heartbeat();http.assert_not_called()
        restarted.mark_success();self.assertEqual(restarted.read_failure_streak,0)
    @patch('niu.http')
    def test_read_endpoint_diagnostic_distinguishes_vehicle_status(self,http):
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'vehicle0','isMaster':True}]}},niu.APIError('http_error',500)]
        with self.assertRaisesRegex(niu.APIError,'http_error'):self.bot.snapshot()
        self.assertEqual(self.store.get('cloud_last_failure')['endpoint'],'/v5/scooter/motor_data/index_info')
        self.assertIn('车辆状态',self.bot.health())
        self.assertEqual(http.call_count,2)
    @patch('niu.http')
    def test_read_503_health_redacted(self,http):
        http.side_effect=niu.APIError('http_error',503)
        self.bot.heartbeat()
        self.assertIn('HTTP 503',self.bot.health())
        self.assertAlmostEqual(self.bot.retry_after-niu.time.monotonic(),30,delta=1)
    @patch('niu.http')
    def test_rate_limited_renewal_still_no_retry(self,http):
        self.auth.save('old',niu.time.time()+100,0,refresh_token='r',refresh_expires_at=niu.time.time()+86400,expiry_source='token_expires_in',refresh_result='retained')
        a=niu.Bot(C,self.store,self.auth,auto_refresh=True)
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}},niu.APIError('network_timeout')]
        with patch.object(a,'api'):a.heartbeat();a.heartbeat()
        self.assertEqual(http.call_count,2);self.assertEqual(self.auth.load()['refresh_result'],'failed_or_interrupted');self.assertFalse(a.niu.refresh_available())

class ComposeIdentityTest(unittest.TestCase):
    def test_preserve_settings_and_idempotent(self):
        prior='# custom\nNIU_AUTO_REFRESH=0\nexport NIU_UID=1000 # old\nNIU_GID="1000"\nOTHER="hello world"'
        want='# custom\nNIU_AUTO_REFRESH=0\nOTHER="hello world"\nNIU_UID=1001\nNIU_GID=1002\n'
        self.assertEqual(niu.compose_env_text(prior,1001,1002),want)
        self.assertEqual(niu.compose_env_text(want,1001,1002),want)
    def test_complex_or_multiline_rejected(self):
        for text in ('NIU_UID=${OTHER}\n','NIU_GID=oops\n','OTHER=\'multiline\nNIU_UID=999\nend\'\n'):
            with self.assertRaises(ValueError):niu.compose_env_text(text,1001,1002)
    @patch('niu.http')
    def test_prepare_compose_keeps_secrets_and_mode(self,http):
        import os,json
        if os.getuid()==0:self.skipTest('requires non-root test user')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=root/'config/config.json';data=root/'data';db=data/'niu.db'
            with patch.multiple(niu,ROOT=root,CFG=cfg,DATA=data,DB=db):
                niu.secure_dir(cfg.parent);niu.secure_dir(data);niu.atomic_write(cfg,json.dumps(C).encode())
                niu.AuthCache(data/'auth-cache.json','cfg').save('secret',niu.time.time()+3600,0)
                before=(cfg.read_bytes(),(data/'auth-cache.json').read_bytes())
                (root/'.env').write_text('NIU_AUTO_REFRESH=0\nOTHER=keep\n')
                niu.prepare_compose();self.assertEqual(before,(cfg.read_bytes(),(data/'auth-cache.json').read_bytes()))
                self.assertIn(f'NIU_UID={os.getuid()}',(root/'.env').read_text());self.assertIn('NIU_AUTO_REFRESH=0',(root/'.env').read_text())
                self.assertEqual((root/'.env').stat().st_mode & 0o777,0o600)
                prior=(root/'.env').read_bytes();niu.prepare_compose();self.assertEqual(prior,(root/'.env').read_bytes())
            http.assert_not_called()



class TelemetryWatchTest(unittest.TestCase):
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_watch_read_only_bounded(self,http,sleep):
        import io,contextlib
        now=niu.time.time()
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'secret-sn','isMaster':True}]}}]+[{'status':0,'data':{'infoTimestamp':int((now-100 if i<2 else now-2)*1000),'isConnected':True,'isAccOn':False}} for i in range(5)]
        a=niu.Niu(C);a.token='secret-token';a.expires=niu.time.monotonic()+300
        output=io.StringIO()
        with contextlib.redirect_stdout(output):niu.watch_telemetry(a)
        self.assertEqual(http.call_count,6);self.assertEqual(sleep.call_count,4)
        self.assertTrue(all('oauth2/token' not in call.args[0] and '/cmd/' not in call.args[0] for call in http.call_args_list))
        self.assertIn('上报时间推进 1 次',output.getvalue());self.assertNotIn('secret',output.getvalue())
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_stops_on_error_no_repeat(self,http,sleep):
        import contextlib,io
        http.side_effect=[{'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}},niu.APIError('network_timeout')]
        a=niu.Niu(C);a.token='test';a.expires=niu.time.monotonic()+300
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(niu.APIError,'network_timeout'):niu.watch_telemetry(a)
        self.assertEqual(http.call_count,2);sleep.assert_not_called()
    @patch('niu.http')
    def test_expired_no_password_or_refresh(self,http):
        with self.assertRaisesRegex(niu.APIError,'manual_authorization_required'):niu.watch_telemetry(niu.Niu(C))
        http.assert_not_called()
    def test_future_and_missing_timestamps_not_fresh(self):
        import io,contextlib,datetime as dt
        from unittest.mock import Mock
        api=Mock();api.owner_vehicle.return_value=('x',{})
        now=dt.datetime.now(dt.timezone.utc)
        api.snapshot_for.return_value={'data':{'infoTimestamp':int((now.timestamp()+60)*1000)},'queried_at':now.isoformat()}
        out=io.StringIO()
        with contextlib.redirect_stdout(out):niu.watch_telemetry(api,1)
        self.assertIn('有效样本 0/1',out.getvalue());self.assertIn('30秒内样本 0 次',out.getvalue())



class StaleSeatTrialTest(unittest.TestCase):
    def setUp(self):
        import datetime as dt
        from unittest.mock import Mock
        self.now=dt.datetime.now(dt.timezone.utc)
        self.snap={'model':'FX 风速 幻影紫','data':{'infoTimestamp':int((self.now.timestamp()-180)*1000),'nowSpeed':0,'isConnected':True,'isCharging':False,'isAccOn':False,'lockStatus':1}}
        self.api=Mock();self.api.owner_vehicle.return_value=('vehicle0',{});self.api.snapshot_for.return_value=self.snap;self.api.token='token';self.api.expires=niu.time.monotonic()+300;self.api.read_after=0
        self.store=Mock();self.state={};self.store.get.side_effect=lambda k:self.state.get(k);self.store.set.side_effect=lambda k,v:self.state.update({k:dict(v)})
    def test_strict_normal_control_age_unchanged(self):
        for action in ('seat','acc-on','acc-off'):self.assertTrue(niu.control_reasons(self.snap,action,self.now))
        self.assertEqual(niu.stale_seat_reasons(self.snap,self.now)[0],[])
    @patch('niu.http')
    def test_exact_seat_single_send_pending_and_ack(self,http):
        def response(*args,**kw):
            self.assertEqual(self.state['last_trial']['result'],'pending')
            self.assertEqual(args[2],{'sn':'vehicle0','type':'cushion_lock_on'})
            self.assertEqual(kw['timeout'],15)
            return {'status':0}
        http.side_effect=response
        rec=niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        self.assertEqual(rec['result'],'ack_unverified');self.assertGreater(rec['data_age_seconds'],30);self.assertEqual(http.call_count,1)
        with self.assertRaisesRegex(niu.APIError,'previous_trial_unresolved'):niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_fresh_old_future_unknown_and_unsafe_never_send(self,http):
        import contextlib,io
        for changes in [{'infoTimestamp':int(self.now.timestamp()*1000)},{'infoTimestamp':int((self.now.timestamp()-1300)*1000)},{'infoTimestamp':int((self.now.timestamp()+100)*1000)},{'infoTimestamp':0},{'nowSpeed':1},{'nowSpeed':None},{'isConnected':False},{'isCharging':True},{'isAccOn':True},{'lockStatus':0},{'lockStatus':None}]:
            self.api.snapshot_for.return_value=dict(self.snap,data=dict(self.snap['data'],**changes))
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(niu.APIError,'stale_seat_precondition_failed'):niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        http.assert_not_called();self.assertEqual(self.state,{})
    @patch('niu.http')
    def test_identity_deadline_and_auth_rechecked(self,http):
        with self.assertRaisesRegex(niu.APIError,'vehicle_changed'):niu.stale_seat_once(self.api,'different',self.store,niu.time.monotonic()+30)
        with self.assertRaisesRegex(niu.APIError,'trial_confirmation_expired'):niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()-1)
        self.api.read_after=niu.time.monotonic()+300
        with self.assertRaisesRegex(niu.APIError,'control_auth_not_ready'):niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        http.assert_not_called()
    @patch('niu.http')
    def test_timeout_unresolved(self,http):
        http.side_effect=niu.APIError('network_timeout')
        r=niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        self.assertEqual(r['result'],'uncertain');self.assertEqual(http.call_count,1)
        with self.assertRaisesRegex(niu.APIError,'previous_trial_unresolved'):niu.stale_seat_once(self.api,'vehicle0',self.store,niu.time.monotonic()+30)
        self.assertEqual(http.call_count,1)
    @patch('niu.http')
    def test_no_default_or_telegram_access(self,http):
        with patch.dict(__import__('os').environ,{'NIU_ENABLE_STALE_SEAT_TRIAL':'0'}):
            with self.assertRaisesRegex(niu.APIError,'local_interactive_trial_disabled'):niu.stale_seat_cli()
        self.assertNotIn('stale-seat-trial',niu.ACTIONS);self.assertNotIn('seat',niu.ACTIONS);http.assert_not_called()



class TelegramControlTest(unittest.TestCase):
    def setUp(self):
        import datetime as dt
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);self.auth=niu.AuthCache(root/'auth.json','cfg');self.store=niu.Store(root/'db');self.addCleanup(self.store.close)
        self.auth.save('token',niu.time.time()+3600,0)
        self.bot=niu.Bot(C,self.store,self.auth)
        self.v={'sn_id':'vehicle0','isMaster':True,'sku_name':'FX 风速 幻影紫'}
        self.owner={'status':0,'data':{'items':[self.v]}}
    def snap(self,age=5,acc=0,**changes):
        now=niu.time.time()
        return {'model':self.v['sku_name'],'data':dict({'infoTimestamp':int((now-age)*1000),'isConnected':True,'isCharging':False,'isAccOn':acc,'nowSpeed':0,'lockStatus':1},**changes)}
    def arm(self,action='seat',**changes):
        now=niu.time.time()
        a=dict({'owner':42,'action':action,'vehicle':niu.vehicle_digest('vehicle0'),'binding':'cfg','created_at':now,'expires_at':now+300,'phase':'armed','nonce':'a'*24},**changes)
        self.store.set('telegram_arm',a);return a
    def cb(self,phase,nonce,owner=42,chat_type='private'):
        return {'callback_query':{'id':'callback','from':{'id':owner},'message':{'chat':{'id':owner,'type':chat_type},'message_id':1},'data':f'ctl:{phase}:{nonce}'}}
    @patch('niu.http')
    def test_no_arm_or_unauthorized_no_vehicle_calls(self,http):
        with patch.object(self.bot,'api') as api:
            self.bot.control_panel(42);self.assertIn('默认关闭',api.call_args.args[1]['text'])
            self.arm();api.reset_mock()
            self.bot.handle(self.cb('select','a'*24,99))
            self.bot.handle(self.cb('select','a'*24,42,'group'))
            api.assert_not_called()
        http.assert_not_called()
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_seat_stale_recheck_then_fresh_two_confirmations(self,http,sleep):
        self.arm()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(140)['data']},{'status':0,'data':self.snap(5)['data']},self.owner,{'status':0,'data':self.snap(4)['data']},{'status':0}]
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('select','a'*24))
            self.assertEqual(http.call_count,3);a=self.store.get('telegram_arm')
            self.assertEqual(a['phase'],'confirm');self.assertNotEqual(a['nonce'],'a'*24)
            self.bot.handle(self.cb('confirm',a['nonce']))
            self.assertEqual(http.call_count,6);self.assertIn('云端已应答',api.call_args.args[1]['text'])
            self.assertEqual(http.call_args.args[2],{'sn':'vehicle0','type':'cushion_lock_on'})
            self.assertEqual(self.store.get('last_trial')['result'],'ack_unverified')
            self.bot.handle(self.cb('confirm',a['nonce']));self.bot.handle(self.cb('select','a'*24))
            self.assertEqual(http.call_count,6)
        sleep.assert_called_once_with(3)
    @patch('niu.http')
    def test_expired_wrong_binding_wrong_nonce_no_control(self,http):
        now=niu.time.time()
        cases=[{'created_at':now-301,'expires_at':now-1},{'binding':'wrong'},{'owner':43},{'nonce':'b'*24},{'phase':'confirm','confirmed_until':now-1}]
        with patch.object(self.bot,'api'):
            for case in cases:
                self.arm(**case);self.bot.handle(self.cb('select','a'*24))
        http.assert_not_called()
    @patch('niu.http')
    def test_cancel_consumes_without_lookup(self,http):
        self.arm()
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('cancel','a'*24));self.bot.handle(self.cb('select','a'*24))
        self.assertIsNone(self.store.get('telegram_arm'));http.assert_not_called()
    @patch('niu.http')
    def test_pending_trial_prevents_any_new_control(self,http):
        self.arm();self.store.set('last_trial',{'result':'uncertain'})
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('select','a'*24))
        self.assertIsNone(self.store.get('telegram_arm'));http.assert_not_called()
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_shutdown_wait_and_recheck(self,http,sleep):
        self.arm('acc-off')
        http.side_effect=[self.owner,{'status':0,'data':self.snap(120,1)['data']},{'status':0,'data':self.snap(5,1)['data']},self.owner,{'status':0,'data':self.snap(5,1)['data']},{'status':0},{'status':0,'data':self.snap(1,0)['data']}]
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('select','a'*24));a=self.store.get('telegram_arm')
            self.assertEqual(a['phase'],'confirm');self.assertEqual(http.call_count,3)
            self.bot.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,7);self.assertEqual(http.call_args_list[5].args[2],{'sn':'vehicle0','type':'acc_off'});self.assertEqual(self.store.get('last_trial')['result'],'cloud_observed');self.assertEqual(sleep.call_count,2)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_start_stale_recheck_then_fresh_single_send(self,http,sleep):
        self.arm('acc-on')
        http.side_effect=[self.owner,{'status':0,'data':self.snap(140)['data']},{'status':0,'data':self.snap(5)['data']},
                          self.owner,{'status':0,'data':self.snap(145)['data']},{'status':0,'data':self.snap(4)['data']},
                          {'status':0},{'status':0,'data':self.snap(1,1)['data']}]
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('select','a'*24));a=self.store.get('telegram_arm')
            self.assertEqual(a['phase'],'confirm');self.assertEqual(http.call_count,3)
            self.assertIn('真实只读 2 次',api.call_args.args[1]['text'])
            self.assertIn('不触碰油门',api.call_args.args[1]['text'])
            self.bot.handle(self.cb('confirm',a['nonce']))
            self.bot.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,8)
        self.assertEqual(http.call_args_list[6].args[2],{'sn':'vehicle0','type':'acc_on'})
        self.assertEqual(self.store.get('last_trial')['result'],'cloud_observed')
        self.assertEqual([c.args[0] for c in sleep.call_args_list],[3,3,5])
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_all_normal_actions_persistent_old_report_never_sends(self,http,sleep):
        for action in ('acc-on','acc-off','seat'):
            for phase in ('select','confirm'):
                self.arm(action,**({'phase':'confirm','confirmed_until':niu.time.time()+25} if phase=='confirm' else {}))
                sample=self.snap(433.6,1 if action=='acc-off' else 0)
                http.reset_mock();http.side_effect=[self.owner]+[{'status':0,'data':sample['data']}]*3
                with patch.object(self.bot,'api') as api:
                    self.bot.handle(self.cb(phase,'a'*24))
                    self.assertIn('未取得新鲜车辆上报',api.call_args.args[1]['text'])
                    self.assertIn('真实只读 3 次',api.call_args.args[1]['text'])
                self.assertEqual(http.call_count,4);self.assertEqual(sum('/cmd/creat' in c.args[0] for c in http.call_args_list),0)
                self.assertIsNone(self.store.get('last_trial'));self.assertIsNone(self.store.get('telegram_arm'))
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_start_reject_invalid_telemetry_at_both_stages(self,http,sleep):
        bads=[self.snap(-60),self.snap(5,infoTimestamp=None),
              self.snap(140,nowSpeed=1),self.snap(140,nowSpeed=None),
              self.snap(140,isCharging=True),self.snap(140,isCharging=None),
              self.snap(140,isConnected=False),self.snap(140,isConnected=None),
              self.snap(140,acc=1),self.snap(140,acc=None),
              self.snap(140,lockStatus=0),self.snap(140,lockStatus=None),
              self.snap(5,lockStatus=None)]
        for phase in ('select','confirm'):
            for bad in bads:
                with self.subTest(phase=phase,data=bad['data']):
                    extra={'phase':'confirm','confirmed_until':niu.time.time()+25} if phase=='confirm' else {}
                    self.arm('acc-on',**extra)
                    http.reset_mock();http.side_effect=[self.owner,{'status':0,'data':bad['data']}]
                    with patch.object(self.bot,'api'):self.bot.handle(self.cb(phase,'a'*24))
                    self.assertEqual(http.call_count,2);self.assertIsNone(self.store.get('telegram_arm'));self.assertIsNone(self.store.get('last_trial'))
        sleep.assert_not_called()
    @patch('niu.http')
    def test_start_timeout_no_replay(self,http):
        arm=self.arm('acc-on',phase='confirm',confirmed_until=niu.time.time()+25)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},niu.APIError('network_timeout')]
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('confirm',arm['nonce']));self.bot.handle(self.cb('confirm',arm['nonce']))
        self.assertEqual(http.call_count,3);self.assertEqual(self.store.get('last_trial')['result'],'uncertain')
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_final_stale_or_moving_power_no_send(self,http,sleep):
        for bad,count in [(self.snap(80,1),4),(self.snap(5,1,nowSpeed=1),2)]:
            arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+25)
            http.reset_mock();http.side_effect=[self.owner]+[{'status':0,'data':bad['data']}]*(count-1)
            with patch.object(self.bot,'api'):self.bot.handle(self.cb('confirm',arm['nonce']))
            self.assertEqual(http.call_count,count);self.assertIsNone(self.store.get('telegram_arm'))
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_shutdown_stale_never_sends_after_wait_timeout(self,http,sleep):
        self.arm('acc-off');http.side_effect=[self.owner]+[{'status':0,'data':self.snap(180,1)['data']}]*3
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('select','a'*24))
        self.assertEqual(http.call_count,4);self.assertIsNone(self.store.get('telegram_arm'));self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_seat_timeout_and_replay_no_second_write(self,http):
        arm=self.arm('seat',phase='confirm',confirmed_until=niu.time.time()+25)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},niu.APIError('network_timeout')]
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('confirm',arm['nonce']));self.bot.handle(self.cb('confirm',arm['nonce']))
        self.assertEqual(http.call_count,3);self.assertEqual(self.store.get('last_trial')['result'],'uncertain')
    @patch('niu.http')
    def test_changed_vehicle_final_no_write(self,http):
        a=self.arm('seat',phase='confirm',confirmed_until=niu.time.time()+25)
        http.return_value={'status':0,'data':{'items':[dict(self.v,sn_id='other')]}}
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,1);self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_confirm_replay_after_restart_no_write(self,http):
        self.arm('seat',phase='confirm',confirmed_until=niu.time.time()+25)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},{'status':0}]
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('confirm','a'*24))
        restarted=niu.Bot(C,self.store,self.auth)
        with patch.object(restarted,'api'):restarted.handle(self.cb('confirm','a'*24))
        self.assertEqual(http.call_count,3)



    @patch('niu.http')
    def test_confirmation_window_starts_after_delivery(self,http):
        arm=self.arm('acc-on')
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']}]
        wall=[niu.time.time()]
        def send(method,params):
            if method=='sendMessage' and params['text'].startswith('确认开机'):
                self.assertIsNone(self.store.get('telegram_arm'))
                wall[0]+=35
        with patch('niu.time.time',side_effect=lambda:wall[0]),patch.object(self.bot,'api',side_effect=send):
            self.bot.handle(self.cb('select',arm['nonce']))
            a=self.store.get('telegram_arm')
            self.assertEqual(a['confirmed_until'],wall[0]+60)
            self.assertEqual(a['expires_at'],arm['expires_at'])
        self.assertEqual(http.call_count,2)
    @patch('niu.http')
    def test_confirmation_near_expiry_separate_execution_budget(self,http):
        arm=self.arm('seat',phase='confirm',confirmed_until=niu.time.time()+1)
        wall=[niu.time.time()];mono=[niu.time.monotonic()];snap=self.snap(5)
        def request(url,*args,**kwargs):
            if '/scooter/list' in url:return self.owner
            if '/index_info' in url:
                wall[0]+=5;mono[0]+=5
                return {'status':0,'data':snap['data']}
            self.assertIn('/cmd/creat',url)
            return {'status':0}
        http.side_effect=request
        with patch('niu.time.time',side_effect=lambda:wall[0]),patch('niu.time.monotonic',side_effect=lambda:mono[0]),patch.object(self.bot,'api'):
            self.bot.handle(self.cb('confirm',arm['nonce']))
        self.assertEqual(http.call_count,3)
        self.assertEqual(self.store.get('last_trial')['result'],'ack_unverified')
    @patch('niu.http')
    def test_final_execution_timeout_reopens_selection_without_send(self,http):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        mono=[niu.time.monotonic()];snap=self.snap(5,1)
        def request(url,*args,**kwargs):
            if '/scooter/list' in url:return self.owner
            self.assertIn('/index_info',url);mono[0]+=31
            return {'status':0,'data':snap['data']}
        http.side_effect=request
        with patch('niu.time.monotonic',side_effect=lambda:mono[0]),patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('confirm',arm['nonce']))
            self.assertIn('最终车况核验超时',api.call_args.args[1]['text'])
            self.assertIn('未发送车辆指令',api.call_args.args[1]['text'])
            self.bot.handle(self.cb('confirm',arm['nonce']))
        a=self.store.get('telegram_arm')
        self.assertEqual(a['phase'],'armed');self.assertNotEqual(a['nonce'],arm['nonce'])
        self.assertEqual(a['expires_at'],arm['expires_at'])
        self.assertEqual(http.call_count,2);self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_confirmation_delivery_failure_no_send_reopen_selection(self,http):
        self.arm('acc-on')
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']}]
        delivered=[]
        def send(method,params):
            if method=='sendMessage' and params['text'].startswith('确认开机'):
                delivered.append(params['reply_markup']['inline_keyboard'][0][0]['callback_data'].split(':')[-1])
                raise niu.APIError('network_timeout')
        with patch.object(self.bot,'api',side_effect=send):
            with self.assertRaises(niu.APIError) as err:self.bot.handle(self.cb('select','a'*24))
            self.assertEqual(err.exception.kind,'control_telegram_delivery_failed')
            self.bot.handle(self.cb('confirm',delivered[0]))
        self.assertEqual(http.call_count,2);self.assertEqual(self.store.get('telegram_arm')['phase'],'armed')
        self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_result_delivery_failure_never_rearms(self,http):
        arm=self.arm('seat',phase='confirm',confirmed_until=niu.time.time()+50)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},{'status':0}]
        def send(method,params):
            if method=='sendMessage':raise niu.APIError('network_timeout')
        with patch.object(self.bot,'api',side_effect=send):
            with self.assertRaises(niu.APIError):self.bot.handle(self.cb('confirm',arm['nonce']))
        with patch.object(self.bot,'api') as api:
            self.bot.control_panel(42);self.assertIn('结果待现场核对',api.call_args.args[1]['text'])
            self.bot.handle(self.cb('confirm',arm['nonce']))
        self.assertEqual(http.call_count,3);self.assertIsNone(self.store.get('telegram_arm'))
        self.assertEqual(self.store.get('last_trial')['result'],'ack_unverified')
    @patch('niu.http')
    def test_expired_confirmation_panel_rotates_nonce_preserves_permit(self,http):
        arm=self.arm('acc-on',phase='confirm',created_at=niu.time.time()-90,expires_at=niu.time.time()+200,confirmed_until=niu.time.time()-1)
        with patch.object(self.bot,'api'):
            self.bot.control_panel(42)
            self.bot.handle(self.cb('confirm',arm['nonce']))
        a=self.store.get('telegram_arm')
        self.assertEqual(a['phase'],'armed');self.assertNotEqual(a['nonce'],arm['nonce'])
        self.assertEqual(a['expires_at'],arm['expires_at']);http.assert_not_called()
    @patch('niu.http')
    def test_control_callback_ack_failure_no_vehicle_requests(self,http):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        with patch.object(self.bot,'api',side_effect=niu.APIError('network_timeout')):
            self.bot.handle(self.cb('confirm',arm['nonce']))
        http.assert_not_called();self.assertIsNone(self.store.get('last_trial'))

    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_shutdown_fresh_opposite_acc_diagnostic_one_send(self,http,sleep):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5,1)['data']},{'status':0,'data':{'secret':'never record raw response'}}]+[{'status':0,'data':self.snap(1,1)['data']}]*3
        with patch.object(self.bot,'api') as api:self.bot.handle(self.cb('confirm',arm['nonce']))
        r=self.store.get('last_trial');self.assertEqual(r['result'],'ack_unverified');self.assertEqual(r['command_status'],0)
        self.assertEqual(len(r['readback']),3)
        self.assertTrue(all(x['acc']=='yes' and x['timestamp_relation']=='newer' for x in r['readback']))
        self.assertIn('第3次：已通电',api.call_args.args[1]['text'])
        self.assertNotIn('secret',str(r));self.assertEqual(http.call_count,6)
        self.assertEqual(sum('/cmd/creat' in x.args[0] for x in http.call_args_list),1)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_shutdown_readback_error_recorded_no_retry(self,http,sleep):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5,1)['data']},{'status':0},niu.APIError('network_timeout')]
        with patch.object(self.bot,'api') as api:self.bot.handle(self.cb('confirm',arm['nonce']))
        r=self.store.get('last_trial');self.assertEqual(r['result'],'ack_unverified');self.assertEqual(r['readback'][0]['error'],'network_timeout')
        self.assertIn('读取失败',api.call_args.args[1]['text']);self.assertEqual(http.call_count,4)
        sleep.assert_called_once_with(5)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_shutdown_target_with_same_timestamp_not_success(self,http,sleep):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        pre=self.snap(5,1)['data'];post=dict(pre,isAccOn=0)
        http.side_effect=[self.owner,{'status':0,'data':pre},{'status':0}]+[{'status':0,'data':post}]*3
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('confirm',arm['nonce']))
        r=self.store.get('last_trial');self.assertEqual(r['result'],'ack_unverified')
        self.assertTrue(all(x['acc']=='no' and x['timestamp_relation']=='same' for x in r['readback']))
        self.assertEqual(sum('/cmd/creat' in x.args[0] for x in http.call_args_list),1)
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_command_state_field_does_not_replace_acc_observation(self,http,sleep):
        arm=self.arm('acc-off',phase='confirm',confirmed_until=niu.time.time()+50)
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5,1)['data']},
                          {'status':0,'data':{'cmdId':'PRIVATE_ID','cmdStatus':'success'}}]+[{'status':0,'data':self.snap(1,1)['data']}]*3
        with patch.object(self.bot,'api') as api:self.bot.handle(self.cb('confirm',arm['nonce']))
        r=self.store.get('last_trial')
        self.assertEqual(r['result'],'ack_unverified');self.assertEqual(r['command_diagnostic']['fields'][1]['value'],'success')
        self.assertIn('data.cmdStatus',api.call_args.args[1]['text'])
        self.assertNotIn('PRIVATE_ID',str(r)+api.call_args.args[1]['text'])
        self.assertEqual(sum('/cmd/creat' in x.args[0] for x in http.call_args_list),1)
    def enable_menu(self,**changes):
        p=dict({'owner':42,'binding':'cfg','vehicle':niu.vehicle_digest('vehicle0')},**changes)
        self.store.set('telegram_control_policy',p);return p
    @patch('niu.http')
    def test_menu_default_off_and_groups_rejected(self,http):
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('begin','seat'))
            self.enable_menu()
            self.bot.handle(self.cb('begin','seat',99))
            self.bot.handle(self.cb('begin','seat',42,'group'))
        http.assert_not_called();self.assertIsNone(self.store.get('telegram_arm'))
    @patch('niu.http')
    def test_menu_selection_only_reads_and_restart_cancels_confirmation(self,http):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']}]
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('begin','seat'))
        a=self.store.get('telegram_arm')
        self.assertEqual(a['source'],'menu');self.assertEqual(a['phase'],'confirm');self.assertEqual(http.call_count,2)
        restarted=niu.Bot(C,self.store,self.auth)
        with patch.object(restarted,'api'):restarted.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,2);self.assertIsNone(self.store.get('last_trial'))
        self.assertIn('开机',str(restarted.menu_for(42)))
    @patch('niu.http')
    def test_menu_seat_one_send_and_on_site_resolution_no_vps(self,http):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},self.owner,{'status':0,'data':self.snap(5)['data']},{'status':0}]
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('begin','seat'));a=self.store.get('telegram_arm')
            self.bot.handle(self.cb('confirm',a['nonce']))
            self.assertIn('解除未决记录',api.call_args.args[1]['text'])
            self.bot.handle(self.cb('confirm',a['nonce']))
            self.bot.handle(self.cb('begin','acc-on')) # unresolved blocks all actions
            nonce=self.bot.resolve_prompt[1]
            self.bot.handle(self.cb('resolve',nonce))
            self.bot.handle(self.cb('resolve',nonce))
        self.assertEqual(http.call_count,5)
        self.assertEqual(self.store.get('last_trial')['result'],'manually_resolved')
        self.assertIsNotNone(self.store.get('telegram_control_policy'))
    @patch('niu.http')
    def test_menu_changed_vehicle_or_binding_no_send(self,http):
        self.enable_menu(vehicle=niu.vehicle_digest('other'))
        http.return_value=self.owner
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('begin','acc-on'))
        self.assertEqual(http.call_count,1);self.assertIsNone(self.store.get('last_trial'))
        http.reset_mock();self.enable_menu(binding='other')
        with patch.object(self.bot,'api'):self.bot.handle(self.cb('begin','acc-on'))
        http.assert_not_called()
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_menu_shutdown_stale_at_final_stops(self,http,sleep):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5,1)['data']},self.owner]+[{'status':0,'data':self.snap(80,1)['data']}]*3
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('begin','acc-off'));a=self.store.get('telegram_arm')
            self.bot.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,6);self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_menu_disabled_between_selection_and_confirmation(self,http):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']}]
        with patch.object(self.bot,'api'):
            self.bot.handle(self.cb('begin','seat'));a=self.store.get('telegram_arm')
            self.store.set('telegram_control_policy',None)
            self.bot.handle(self.cb('confirm',a['nonce']))
        self.assertEqual(http.call_count,2);self.assertIsNone(self.store.get('last_trial'))
    @patch('niu.http')
    def test_menu_resolution_bound_to_specific_record(self,http):
        p=self.enable_menu()
        record={'action':'seat','result':'ack_unverified','control_source':'menu','control_owner':42,'vehicle_binding':p['vehicle'],'config_binding':p['binding'],'time':'old'}
        self.store.set('last_trial',record)
        with patch.object(self.bot,'api'):
            self.bot.control_panel(42);nonce=self.bot.resolve_prompt[1]
            self.store.set('last_trial',dict(record,time='new'))
            self.bot.handle(self.cb('resolve',nonce))
        self.assertEqual(self.store.get('last_trial')['result'],'ack_unverified');http.assert_not_called()
    @patch('niu.http')
    def test_control_enable_and_disable_no_command(self,http):
        import io,contextlib
        http.return_value=self.owner
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);data=root/'data';niu.secure_dir(data)
            with patch.multiple(niu,DATA=data,DB=data/'niu.db'),patch.object(niu,'read_config',return_value=C),patch.object(niu,'local_auth_cache',return_value=self.auth),patch('sys.stdin.isatty',return_value=True),patch('builtins.input',return_value='ENABLE'):
                with contextlib.redirect_stdout(io.StringIO()) as out,patch.object(out,'isatty',return_value=True):
                    niu.control_enable_cli();store=niu.Store();p=store.get('telegram_control_policy');store.close()
                    self.assertEqual(p['owner'],42);self.assertEqual(p['vehicle'],niu.vehicle_digest('vehicle0'))
                    niu.control_disable_cli();store=niu.Store();self.assertIsNone(store.get('telegram_control_policy'));store.close()
        self.assertEqual(http.call_count,1)
    def test_dynamic_menu_fresh_old_and_unresolved(self):
        self.enable_menu()
        def names():return {b['callback_data'] for row in self.bot.menu_for(42)['inline_keyboard'] for b in row}
        self.bot.cache=self.snap(1,0);self.assertIn('ctl:begin:acc-on',names());self.assertNotIn('ctl:begin:acc-off',names())
        self.bot.cache=self.snap(1,1);self.assertIn('ctl:begin:acc-off',names());self.assertNotIn('ctl:begin:seat',names())
        self.bot.cache=self.snap(120,1);self.assertIn('ctl:begin:acc-on',names());self.assertIn('ctl:begin:acc-off',names())
        self.store.set('last_trial',{'result':'uncertain'});self.assertFalse(any(x.startswith('ctl:begin:') for x in names()))
        self.assertIn('trial',names());self.assertIn('control',names())
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_menu_success_reuses_observed_snapshot_no_extra_query(self,http,sleep):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5)['data']},self.owner,{'status':0,'data':self.snap(4)['data']},{'status':0,'data':{'cmdStatus':'success'}},{'status':0,'data':self.snap(1,1)['data']}]
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('begin','acc-on'));a=self.store.get('telegram_arm')
            self.bot.handle(self.cb('confirm',a['nonce']))
            msg=api.call_args.args[1]
            self.assertIn('已通电',msg['text']);self.assertIn('NIU Monitor',msg['text']);self.assertNotIn('cmdStatus',msg['text'])
            self.assertIn('ctl:begin:acc-off',str(msg['reply_markup']));self.assertNotIn('ctl:begin:acc-on',str(msg['reply_markup']))
            self.bot.action('trial',42)
            self.assertIn('data.cmdStatus',api.call_args.args[1]['text'])
            self.assertIn('第1次：已通电',api.call_args.args[1]['text'])
        self.assertEqual(http.call_count,6)
        self.assertEqual(self.store.get('last_trial')['result'],'cloud_observed')
        self.assertEqual(self.bot.cache['data']['isAccOn'],1)
        self.assertNotIn('data',self.store.get('last_trial'))
    @patch('niu.time.sleep')
    @patch('niu.http')
    def test_menu_failed_shutdown_compact_diagnostic_recoverable(self,http,sleep):
        self.enable_menu()
        http.side_effect=[self.owner,{'status':0,'data':self.snap(5,1)['data']},self.owner,{'status':0,'data':self.snap(5,1)['data']},{'status':0}]+[{'status':0,'data':self.snap(1,1)['data']}]*3
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('begin','acc-off'));a=self.store.get('telegram_arm')
            self.bot.handle(self.cb('confirm',a['nonce']))
            msg=api.call_args.args[1]
            self.assertIn('现场确认',msg['text']);self.assertNotIn('第3次',msg['text'])
            self.assertNotIn('ctl:begin:',str(msg['reply_markup']))
            self.bot.action('trial',42);self.assertIn('第3次：已通电',api.call_args.args[1]['text'])
        self.assertEqual(self.store.get('last_trial')['result'],'ack_unverified')
        self.assertEqual(sum('/cmd/creat' in x.args[0] for x in http.call_args_list),1)
    @patch('niu.http')
    def test_trial_diagnostic_no_cloud_and_no_credential_fields(self,http):
        self.store.set('last_trial',{'action':'seat','result':'ack_unverified','time':'2026-12-19T13:00:00+00:00','private':'SECRET','control_owner':42,'vehicle_binding':'PRIVATE_HASH'})
        with patch.object(self.bot,'api') as api:
            self.bot.handle({'message':{'chat':{'id':42,'type':'private'},'from':{'id':42},'text':'/trial'}})
            self.assertIn('打开座桶',api.call_args.args[1]['text'])
            self.assertNotIn('SECRET',api.call_args.args[1]['text']);self.assertNotIn('PRIVATE_HASH',api.call_args.args[1]['text'])
        http.assert_not_called()
    @patch('niu.http')
    def test_panel_edit_rejected_fallback_and_transient_no_replay(self,http):
        with patch.object(self.bot,'api',side_effect=[niu.APIError('http_error',400),None]) as api:
            self.bot.reply_panel(42,'新面板',{'message_id':9})
            self.assertEqual([x.args[0] for x in api.call_args_list],['editMessageText','sendMessage'])
        with patch.object(self.bot,'api',side_effect=niu.APIError('network_timeout')) as api:
            with self.assertRaisesRegex(niu.APIError,'telegram_panel_delivery_failed'):self.bot.reply_panel(42,'新面板',{'message_id':9})
            self.assertEqual(api.call_count,1)
        http.assert_not_called()
    @patch('niu.http')
    def test_control_read_backoff_reports_real_error_no_write(self,http):
        self.enable_menu()
        self.bot.mark_failure('http_error',500,'/v5/scooter/list')
        with patch.object(self.bot,'api') as api:
            self.bot.handle(self.cb('begin','acc-on'))
            msg=api.call_args.args[1]['text']
            self.assertIn('云端读取退避期间',msg);self.assertIn('HTTP 500',msg);self.assertIn('剩余',msg)
        self.assertIsNone(self.store.get('last_trial'));http.assert_not_called()
    @patch('niu.http')
    def test_local_arm_creates_only_selected_action_no_write(self,http):
        import io,contextlib
        http.return_value=self.owner
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);data=root/'data';niu.secure_dir(data)
            with patch.multiple(niu,DATA=data,DB=data/'niu.db'),patch.object(niu,'read_config',return_value=C),patch.object(niu,'local_auth_cache',return_value=self.auth),patch('sys.stdin.isatty',return_value=True),patch('sys.stdout.isatty',return_value=True),patch('builtins.input',return_value='ARM'):
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    # redirect_stdout itself is not a TTY, patch the actual redirected stream.
                    with patch.object(out,'isatty',return_value=True):niu.telegram_arm_cli('seat')
                store=niu.Store();a=store.get('telegram_arm');store.close()
                self.assertEqual(a['action'],'seat');self.assertEqual(a['owner'],42);self.assertEqual(a['vehicle'],niu.vehicle_digest('vehicle0'))
        self.assertEqual(http.call_count,1);self.assertIn('/scooter/list',http.call_args.args[0])

if __name__=="__main__":unittest.main()
