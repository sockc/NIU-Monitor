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
        a=niu.Niu(C)
        with self.assertRaises(niu.APIError):a.query('/remote/control')
        http.assert_not_called()
        http.side_effect=[{'data':{'token':{'access_token':'x'}}},{'status':0,'data':{'items':[{'sn_id':'x','isMaster':True}]}},{'status':0,'data':{'isConnected':True}}]
        s=a.snapshot();self.assertTrue(s['data']['isConnected']);self.assertEqual(http.call_count,3)
    @patch('niu.http')
    def test_reject_shared(self,http):
        http.side_effect=[{'data':{'token':{'access_token':'x'}}},{'status':0,'data':{'items':[{'sn_id':'x','isMaster':False}]}}]
        with self.assertRaisesRegex(niu.APIError,'owner_required'):niu.Niu(C).snapshot()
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
                niu.secure_dir(niu.CFG.parent);niu.secure_dir(niu.DATA);niu.atomic_write(niu.CFG,json.dumps(C).encode());s=niu.Store(niu.DB);s.set('offset',55);s.close()
                niu.backup(backup)
                self.assertEqual(backup.stat().st_mode & 0o777,0o600)
                if actual_gpg:self.assertNotIn(b'telegram_token',backup.read_bytes())
            with patch.object(niu,'CFG',new/'config/config.json'),patch.object(niu,'DATA',new/'data'),patch.object(niu,'DB',new/'data/niu.db'),patch.object(niu.subprocess,'run',gpg):
                niu.restore(backup);self.assertEqual(niu.read_config(),C);s=niu.Store(niu.DB);self.assertEqual(s.get('offset'),55);s.close()
                with self.assertRaises(ValueError):niu.restore(backup)

if __name__=="__main__":unittest.main()
