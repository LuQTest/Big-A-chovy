from pathlib import Path
from unittest.mock import patch
from unittest import TestCase
import tempfile, time
from providers import Manager,defaults,validate,REGISTRY
from feeds import Feed
from controller import Controller
from urllib.error import HTTPError
from test_radar import t
class Case(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.dir=Path(tmp.name)
        self.m=Manager(self.dir)
    def test_validation(self):
        for name,value in [('host','http://localhost'),('path','//bad.host/a'),('path','/a/../get'),('ut','test'),('enabled','yes'),('timeout',True)]:
            v=defaults();v['eastmoney'][name]=value
            self.assertRaises(ValueError,self.m.save,v,0)
        self.assertFalse(self.m.path.exists())
    def test_save(self):
        v=defaults();v['sectors']['timeout']=6
        self.m.save(v,0)
        self.assertEqual(Manager(self.dir).begin(),v)
        self.assertRaises(ValueError,self.m.save,defaults(),0)
        self.m.save(defaults(),1)
        self.assertEqual(Manager(self.dir).begin(),defaults())
    def test_cooldown(self):
        c=Controller(self.dir,lambda:None)
        err=HTTPError('x',429,'bad',{'Retry-After':'600'},None)
        self.addCleanup(err.close)
        def bad():raise err
        self.assertRaises(HTTPError,c.request,bad)
        self.assertRaises(RuntimeError,c.request,lambda:None)
        self.assertGreater(Manager(self.dir).until,time.time()+590)
    def test_list(self):
        p=REGISTRY['sectors']
        row={'f12':'BK0010','f14':'测试','f62':0}
        self.assertEqual(p.collect(lambda i:(1,[row]))[0]['main'],0)
        self.assertRaises(ValueError,p.collect,lambda i:(2,[row,row]))
        self.assertRaises(ValueError,p.collect,lambda i:(2,[row]))
    def test_watch(self):
        f=Feed(self.dir/'w.json')
        f.codes={str(600000+i):'sh'+str(600000+i) for i in range(16)}
        for k in list(f.codes)[:15]: f.update(dict(code=k,selected=True))
        self.assertEqual(len(f.priorities()),15)
        self.assertRaises(ValueError,f.update,dict(code='600015',selected=True))
        self.assertEqual(f.update(dict(clear=True)),[])
    def test_rolling(self):
        f=Feed(self.dir/'w.json')
        for i in range(3):
            f.publish('sectors',[dict(code='BK001',main=i*100,at=t+90*i)],t+90*i)
        self.assertEqual(f.data['sectors'][0]['windows'][180]['net'],200)
        self.assertEqual(f.data['sectors'][0]['windows'][300],None)
    def test_not_market(self):
        f=Feed(self.dir/'w.json')
        f.get('sector')
        self.assertTrue(f.wanted('sectors'));self.assertFalse(f.wanted('marketlist'))
        f.get('watchlist');self.assertFalse(f.wanted('marketlist'))
    def test_fresh_endpoint(self):
        f=Feed(self.dir/'w.json')
        for i in range(5):
            ts=t+90*i
            f.publish('marketlist',[dict(code=str(600000+j),main=i*(j+1),price=12,at=ts,sector='测试') for j in range(10)],ts)
        self.assertEqual(f.focus,[str(600000+j) for j in range(9,1,-1)])
        for offset in (15,30):
            f.publish('focus',[dict(code='600009',at=ts+offset,main=40+offset,price=10,vwap=10)],ts+offset)
        with patch('feeds.time.time',return_value=ts+30):
            row=f.get('focus')['replay']['frames'][0]['data']['rows'][0]
        self.assertEqual(row['windows'][180],dict(net=50,span_seconds=210,baseline_source='slow'))
        self.assertEqual(row['windows'][300]['net'],60)
        self.assertEqual(row['observation']['flow'],'净流入')
        self.assertIsNone(f.data['focus'][0]['windows'][180])
    def test_local_http(self):
        import radar, threading, http.client,json
        from http.server import ThreadingHTTPServer
        c=Controller(self.dir,lambda:None)
        with patch.object(radar,'control',c,create=True),ThreadingHTTPServer(('127.0.0.1',0),radar.Handler) as server:
            bg=threading.Thread(target=server.serve_forever,daemon=True)
            bg.start()
            def post(path,body,origin=f'http://127.0.0.1:{server.server_port}'):
                conn=http.client.HTTPConnection(*server.server_address,timeout=2)
                try:
                    conn.request('POST',path,json.dumps(body),{'Host':f'127.0.0.1:{server.server_port}','Origin':origin,'Content-Type':'application/json'})
                    res=conn.getresponse();res.read()
                    return res.status
                finally:conn.close()
            try:
                settings=defaults()
                settings['marketlist']['timeout']=6
                body=dict(values=settings,revision=0)
                self.assertEqual(post('/api/validate',body),200)
                self.assertEqual(c.manager.rev,0)
                self.assertEqual(post('/api/sources',body,'http://example.org'),403)
                self.assertEqual(post('/api/sources',body),200)
                self.assertEqual(post('/api/sources',body),400)
                self.assertEqual(c.manager.begin(),settings)
                c.feed.codes={'600000':'sh600000'}
                self.assertEqual(post('/api/funds-watchlist',dict(code='600000',selected=True)),200)
                self.assertEqual(c.feed.priorities(),['sh600000'])
                self.assertEqual(post('/api/funds-watchlist',dict(clear=True)),200)
                self.assertEqual(c.feed.watch,[])
                self.assertFalse(c.requests)
            finally:server.shutdown();bg.join()
