from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from controller import Controller
from test_radar import t
from workspace_api import snapshot,radar_stock

class Workspace(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c=Controller(Path(tmp.name),lambda:None)
        self.f=self.c.feed
        self.f.codes={str(600000+i):'sh'+str(600000+i) for i in range(30)}
        self.now=t+180
        clock=patch('time.time',side_effect=lambda:self.now)
        clock.start()
        self.addCleanup(clock.stop)
    def read(self,page,etag=None):return snapshot(self.c,{},page,etag)
    def load(self):
        for step in range(3):
            stamp=t+step*90
            rows=[dict(code=k,at=stamp,sector='行业',price=10+i,name=k,vwap=11,main=step*(1+i),large=0) for i,k in enumerate(self.f.codes)]
            self.f.publish('marketlist',rows,stamp)
    def test_range_before_ranking(self):
        self.load()
        self.f.set_range(10,20)
        self.assertEqual(self.f.focus,[str(i) for i in range(600010,600002,-1)])
        self.assertRaises(ValueError,self.f.set_range,40,12)
        self.assertRaises(ValueError,self.f.set_range,0,float('nan'))
        for k in list(self.f.codes)[-15:]:self.f.update({'code':k,'selected':True})
        self.assertEqual(len(set(self.f.priorities())),23)
        self.f.set_range(0,None)
        self.assertEqual(len(set(self.f.priorities())),15)
        self.assertEqual(len(self.f.watch),15)
        self.assertFalse(self.c.requests)
    def test_same_timestamp(self):
        self.load()
        self.f.update(dict(code='600000',selected=True))
        a=self.read('watchlist')
        self.assertIsNone(a['stocks'][0]['price'])
        self.assertIsNone(self.read('watchlist','"'+a['revision']+'"'))
        self.f.focus_update([dict(code='sh600000',name='股票',price=10,move=1,gap=0,today=[self.now,50,0],stamp=self.now)],['sh600000'],self.now)
        b=self.read('watchlist','"'+a['revision']+'"')
        self.assertEqual(b['stocks'][0]['largeYuan'],0)
        self.assertEqual(b['stocks'][0]['windows'][180]['net'],50)
        self.assertEqual(b['stocks'][0]['windows'][180]['baseline_source'],'slow')
        self.now+=31
        cached=self.read('watchlist')['stocks'][0]
        self.assertEqual(cached['price'],10)
        self.assertEqual(cached['priceAt'],self.now-31)
        self.assertIsNone(cached['mainYuan'])
        self.assertFalse(cached['windows'])
    def test_demand(self):
        self.read('watchlist');self.read('radar')
        self.assertFalse(self.f.demand)
        self.read('sector')
        self.assertEqual(set(self.f.demand),{'sectors'})
        self.read('members')
        self.assertTrue(self.f.wanted('marketlist'))
        self.assertFalse(self.c.requests)
    def test_closed(self):
        self.load()
        self.c.stop.set()
        self.assertEqual(self.read('market')['stocks'],[])
        self.assertFalse(self.read('focus')['focus'])
        self.assertFalse(self.f.demand)
    def test_no_fabrication(self):
        raw=dict(code='sz000001',name='A',price=8,stamp=t,move=None,move30=None,today=[t,0,None],
                 top=True,near=False,amount=[4,None,None],flow=[None]*4,funds=[[t,0,None]],series=[[t,8,100,None]])
        r=radar_stock(raw,t,t)
        self.assertIsNone(r['vwap'])
        self.assertEqual(r['mainYuan'],0)
        self.assertIsNone(r['history'][0]['net'])
        self.assertIsNone(radar_stock(raw,t,t+31)['mainYuan'])

    def test_members_expire_while_sector_remains_fresh(self):
        self.load()
        self.now+=80
        self.f.publish('sectors',[dict(code='BK0001',name='行业',at=self.now,main=23)],self.now)
        before=self.read('members')
        self.assertEqual(len(before['stocks']),30)
        self.now+=56
        after=self.read('members','"'+before['revision']+'"')
        self.assertEqual(after['stocks'],[])
        self.assertEqual(len(after['sectors']),1)
    def test_rotation_during_inflight_batch(self):
        self.load()
        old=self.f.focus.copy()
        def tick(codes):
            self.f.focus_update([dict(code='sh'+k,name=k,price=15,move=1,gap=0,today=[self.now,0,0],stamp=self.now) for k in codes],['sh'+k for k in codes],self.now)
        tick(old)
        self.f.set_range(0,20)
        tick(old)
        first=self.read('focus')
        self.assertEqual(len(first['stocks']),8)
        for x in first['stocks']:
            self.assertEqual(x['quoteSource'],'marketlist')
            self.assertEqual(x['sourceAt'],self.now)
            self.assertIsNotNone(x['price'])
            self.assertNotIn(30,x['windows'])
            self.assertTrue(x['windows'][180])
        self.now+=15
        tick(self.f.focus)
        fresh=self.read('focus','"'+first['revision']+'"')
        self.assertTrue(all(x['price']==15 and x['mainYuan']==0 and not x.get('quoteSource') for x in fresh['stocks']))
        self.assertFalse(self.f.joined)
        self.assertFalse(self.c.requests)
    def test_pending_expires_even_when_reranked(self):
        self.load()
        first=self.read('focus')
        self.now+=31
        self.f.rank()
        stale=self.read('focus','"'+first['revision']+'"')
        self.assertTrue(all(x['price'] and x['quoteSource']=='priceOnly' and not x['windows'] for x in stale['stocks']))
        self.now+=61
        self.f.set_range(0,20)
        self.assertEqual(self.read('focus')['stocks'],[])
    def test_slow_rerank_mixes_new_members_and_incumbents(self):
        self.load()
        old=self.f.focus.copy()
        self.now+=90
        # Outgoing request was assembled before the slow list changed.
        keys=self.f.priorities()
        self.f.publish('marketlist',[
            dict(code=k,name=k,at=self.now,price=12,sector='行业',vwap=11,
                 main=10000 if i<3 else 3*(i+1),large=0)
            for i,k in enumerate(self.f.codes)],self.now)
        self.f.focus_update([dict(code=k,name=k,price=13,move=1,gap=0,today=[self.now,1,0],stamp=self.now)
                             for k in keys],keys,self.now)
        rows=self.read('focus')['stocks']
        self.assertEqual(len(rows),8)
        self.assertEqual(sum(x['price']==12 for x in rows),3)
        for x in rows:
            self.assertEqual(x['price'],13 if x['code'] in old else 12)
            self.assertEqual(x.get('quoteSource')=='marketlist',x['code'] not in old)
        self.assertEqual(self.f.requested,old)
        self.assertFalse(self.c.requests)
    def test_display_only_price_during_delay(self):
        self.load()
        code=self.f.focus[0]
        self.f.update(dict(code=code,selected=True))
        def send(price,at,main):
            key='sh'+code
            self.f.focus_update([dict(code=key,name='样本',price=price,stamp=at,move=0,gap=0,
                today=[self.now if main is not None else None,main,main])],[key],self.now)
        send(45,self.now,10)
        self.now+=15
        send(46,self.now,20)
        fresh=self.read('focus')
        self.now+=31
        stale=self.read('focus','"'+fresh['revision']+'"')
        for page in (stale,self.read('watchlist')):
            row=page['stocks'][0]
            self.assertEqual((row['price'],row['priceAt'],row['quoteSource']),(46,self.now-31,'priceOnly'))
            self.assertFalse(row['history'] or row['windows'] or any(row['radarFlow']))
            self.assertIsNone(row['sourceAt'])
            self.assertIsNone(row['mainYuan'])
            self.assertIsNone(row['largeYuan'])
            self.assertNotIn('流入',row['observation'])
        send(47,self.now,None)
        send(40,self.now-2,None)
        send(0,self.now,None)
        self.assertEqual(self.read('watchlist')['stocks'][0]['price'],47)
        self.now+=15
        send(48,self.now,0)
        row=self.read('focus')['stocks'][0]
        self.assertEqual((row['price'],row['mainYuan'],row['largeYuan']),(48,0,0))
        self.assertNotIn('quoteSource',row)
        self.assertFalse(self.c.requests)
    def test_price_not_carried_over_lunch_or_day(self):
        self.f.update(dict(code='600000',selected=True))
        self.f.remember_price('600000','样本',12,self.now,'eltdx',self.now)
        for off in (3*3600,86400*3):
            self.now=t+off
            self.assertIsNone(self.read('watchlist')['stocks'][0]['price'])
    def test_observer_does_not_enable_collection(self):
        snapshot(self.c,{},'focus',observe_only=True)
        self.assertFalse(self.f.demand)
    def test_tied_price_prefers_fast_and_ignores_older(self):
        self.load()
        code=self.f.focus[0]
        self.f.remember_price(code,'样本',12,self.now,'eltdx',self.now)
        self.f.remember_price(code,'样本',11,self.now,'marketlist',self.now)
        self.f.remember_price(code,'样本',10,self.now-1,'eltdx',self.now)
        self.now+=31
        row=self.read('focus')['stocks'][0]
        self.assertEqual((row['price'],row['priceOrigin']),(12,'eltdx'))

class RotationReuse(TestCase):
    def test_rotated_before_next_request(self):
        with TemporaryDirectory() as temp,patch('time.time',return_value=t+180) as now:
            c=Controller(Path(temp),lambda:None)
            f=c.feed
            from test_volume import points
            history=points([100,115,130,145,160,190,220],[90,105,120,135,150,165,180])
            f.capture_volume({'sh600000':history})
            history.clear()
            for i in range(3):
                f.publish('marketlist',[dict(code='600000',name='模拟',at=t+i*90,main=i,large=0,sector='',price=10)],t+i*90)
            a=snapshot(c,{},'focus')
            row=a['stocks'][0]
            self.assertEqual(row['volume']['ratio'],2)
            self.assertEqual(row['windows'][180]['net'],2)
            self.assertFalse(f.requested or f.history['focus'] or c.requests)
            now.return_value+=31
            expired=snapshot(c,{},'focus','"'+a['revision']+'"')['stocks'][0]
            self.assertFalse(expired['volume'] or expired['windows'])
    def test_mixed_origin_and_expiry(self):
        with TemporaryDirectory() as temp:
            f=Controller(Path(temp),lambda:None).feed
            f.baselines['600000']=((t,100),(t+100,101))
            f.history['focus']['600000']=[dict(at=t+220,main=104),dict(at=t+230,main=106)]
            def value(now):
                row=dict(code='600000',at=t+230,windows={})
                f.fill_three_minutes(row,now)
                return row['windows'].get(180)
            self.assertEqual(value(t+235),dict(net=4,span_seconds=220,baseline_source='slow',asOf=t+220))
            self.assertIsNone(value(t+251))
            f.history['focus']['600000'].insert(0,dict(at=t+70,main=106))
            self.assertEqual(value(t+251),dict(net=0,span_seconds=160,baseline_source='fast'))
    def test_delayed_first_batch_is_context_only(self):
        with TemporaryDirectory() as temp,patch('time.time',return_value=t+211) as now:
            c=Controller(Path(temp),lambda:None)
            f=c.feed
            for i in range(3):
                f.publish('marketlist',[dict(code='600000',name='模拟',at=t+i*90,main=i,large=0,sector='',price=10)],t+i*90+31)
            d=snapshot(c,{},'focus')
            x=d['stocks'][0]
            self.assertFalse(x['windows'])
            self.assertEqual(x['selection3m'],dict(net=2,span_seconds=180,asOf=t+180))
            self.assertFalse(f.history['focus'] or c.requests)
            now.return_value+=31
            x=snapshot(c,{},'focus','"'+d['revision']+'"')['stocks'][0]
            self.assertNotIn('selection3m',x)
            self.assertFalse(x['windows'])
