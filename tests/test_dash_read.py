import unittest
from unittest.mock import Mock
import time, queue
import niu

class DashReadTest(unittest.TestCase):
    def test_allowlist_and_timestamps(self):
        s={'vehicle_key':'a'*64,'model':'FX','queried_at':'2026-12-31T00:00:00+00:00','data':{
            'infoTimestamp':'2026-12-30T23:00:00+00:00','isConnected':True,'isAccOn':False,
            'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':84},'compartmentB':{'isConnected':False,'batteryCharging':99}},
            'front_wheel_pressure':0,'back_wheel_pressure':2.5,'postion':{'lat':123},'secret':'no'}}
        v=niu.dash_status(s,'x'*32)
        self.assertEqual(v['batteries']['A']['soc'],84)
        self.assertIsNone(v['batteries']['B']['soc']);self.assertIsNone(v['frontPressureRaw'])
        self.assertEqual(v['queriedAt']-v['reportedAt'],3600000)
        self.assertNotIn('postion',v);self.assertNotIn('secret',v)
        self.assertNotEqual(v['vehicle'],s['vehicle_key'])
        self.assertNotEqual(v['vehicle'],niu.dash_status(s,'y'*32)['vehicle'])
    def test_queue_cache_and_auth(self):
        bridge=niu.DashReadBridge('x'*32,8787)
        b=Mock();b.auth_problem.return_value=None;b.retry_after=0;b.niu.read_after=0
        b.snapshot.return_value={'vehicle_key':'a'*64,'queried_at':'2026-12-31T00:00:00Z','data':{}}
        def call():
            q=queue.Queue(1);bridge.pending.put((time.monotonic()+5,q));bridge.serve_one(b);return q.get_nowait()
        self.assertEqual(call()[0],200);self.assertEqual(call()[0],200);self.assertEqual(b.snapshot.call_count,1)
        b.auth_problem.return_value='manual_authorization_required'
        self.assertEqual(call()[0],401);self.assertIsNone(bridge.last)
    def test_expired_job_no_query(self):
        b=Mock();bridge=niu.DashReadBridge('x'*32,8787)
        bridge.pending.put((time.monotonic()-1,queue.Queue(1)));bridge.serve_one(b);b.snapshot.assert_not_called()

    def test_http_only_authenticated_status(self):
        import urllib.request, urllib.error, threading
        bridge=niu.DashReadBridge('x'*32,0);bridge.start()
        b=Mock();b.auth_problem.return_value=None;b.retry_after=0;b.niu.read_after=0
        b.snapshot.return_value={'vehicle_key':'a'*64,'queried_at':'2026-12-31T00:00:00Z','data':{}}
        url='http://127.0.0.1:'+str(bridge.server.server_address[1])
        try:
            for path,method,token,code in [('/motodash/v1/status','GET','wrong',401),('/motodash/v1/control','GET','x'*32,404),('/motodash/v1/status','POST','x'*32,501)]:
                req=urllib.request.Request(url+path,method=method,headers={'Authorization':'Bearer '+token})
                with self.assertRaises(urllib.error.HTTPError) as exc:urllib.request.urlopen(req,timeout=2)
                self.assertEqual(exc.exception.code,code)
            self.assertTrue(bridge.pending.empty());b.snapshot.assert_not_called()
            def serve():
                end=time.monotonic()+2
                while bridge.pending.empty() and time.monotonic()<end:time.sleep(.005)
                bridge.serve_one(b)
            worker=threading.Thread(target=serve);worker.start()
            req=urllib.request.Request(url+niu.DASH_PATH,headers={'Authorization':'Bearer '+'x'*32})
            with urllib.request.urlopen(req,timeout=3) as reply:
                self.assertEqual(reply.status,200);self.assertEqual(reply.headers['Cache-Control'],'no-store')
                self.assertNotIn(b'aaaaaaaaaa',reply.read())
            worker.join();self.assertEqual(b.snapshot.call_count,1)
        finally:bridge.close()

    def test_same_account_vehicle_isolation(self):
        bridge=niu.DashReadBridge('x'*32,8787)
        b=Mock();b.auth_problem.return_value=None;b.retry_after=0;b.niu.read_after=0
        items=[{'sn_id':'first','isMaster':True,'sku_name':'FX'},{'sn_id':'second','isMaster':True,'sku_name':'N1'},{'sn_id':'not-owned','isMaster':False}]
        b.niu.query.return_value={'items':items}
        b.niu.snapshot_for.side_effect=lambda sn,v:{'vehicle_key':niu.vehicle_digest(sn),'queried_at':'2026-12-31T00:00:00Z','data':{'batteries':{'compartmentA':{'isConnected':True,'batteryCharging':80 if sn=='first' else 30}}}}
        def call(path):
            q=queue.Queue(1);bridge.pending.put((time.monotonic()+5,q,path));bridge.serve_one(b);return q.get_nowait()
        code,listed,_=call(niu.DASH_LIST);self.assertEqual(code,200)
        self.assertEqual(len(listed['vehicles']),2)
        a,z=[item['vehicle'] for item in listed['vehicles']]
        first=call(niu.DASH_PATH+'/'+a);self.assertEqual(first[1]['batteries']['A']['soc'],80)
        self.assertEqual(call(niu.DASH_PATH+'/'+z)[0],429)
        bridge.next_read=0
        second=call(niu.DASH_PATH+'/'+z);self.assertEqual(second[1]['batteries']['A']['soc'],30)
        self.assertEqual(call(niu.DASH_PATH+'/'+a)[1]['batteries']['A']['soc'],80)
        bridge.next_read=0
        self.assertEqual(call(niu.DASH_PATH+'/'+niu.dash_vehicle_id('not-owned','x'*32))[0],403)
        self.assertEqual(b.niu.snapshot_for.call_count,2)
