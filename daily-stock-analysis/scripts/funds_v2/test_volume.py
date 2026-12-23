from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace as NS
from pathlib import Path
from tempfile import TemporaryDirectory
from radar import Radar
from feeds import Feed
from providers import REGISTRY
from volume_metrics import volume_windows
from limit_price import upper_cents, at_limit
from verify_active1 import interval,compare
from workspace_api import radar_stock
from test_radar import t

def points(lots,times=None):
    return [(t+(times[i] if times else 15*i),10,1000000+i,i+1,10,v,300+i) for i,v in enumerate(lots)]

class Checks(TestCase):
    def test_windows(self):
        h=points([100,115,130,145,160,190,220])
        v=volume_windows(h)
        self.assertEqual((v['lots30'],v['lots60'],v['ratio']),(60,90,2))
        self.assertIsNone(volume_windows(h[:3])['lots60'])
        self.assertIsNone(volume_windows(h[:5])['ratio'])
        self.assertEqual(volume_windows(points([0,5,10,15,20,20,20]))['ratio'],0)
        self.assertIsNone(volume_windows(points([10]*5+[20,30]))['ratio'])
    def test_rate_and_bad_data(self):
        h=points([0,15,30,45,60,80,100],[0,15,30,45,60,76,92])
        self.assertAlmostEqual(volume_windows(h)['ratio'],1.25)
        for seq in ([100,1,101],[5,None,7],[1,2,0]):
            self.assertIsNone(volume_windows(points(seq))['lots30'])
        self.assertIsNone(volume_windows(points([2,3],[0,30]))['lots30'])
        self.assertIsNone(volume_windows(points([1,2,3],[0,15,10800]))['lots30'])
    def test_radar_and_fast_scopes(self):
        code='sh600000'
        r=Radar({code:'模拟'})
        for row in points([100,115,130,145,160,190,220]):
            keys=r.select({code:row},row[0])
        now=row[0]
        result=r.display(keys,{code:[now,200,100]},now)
        self.assertEqual(radar_stock(result[0],now,now)['volume']['ratio'],2)
        self.assertNotIn('active1',result[0])
        with TemporaryDirectory() as d,patch('time.time',return_value=now):
            f=Feed(Path(d)/'sample')
            f.watch=['600000']
            f.focus_update(result,keys,now)
            self.assertEqual(f.data['focus'][0]['volume']['lots30'],60)
    def test_limits(self):
        self.assertEqual(upper_cents('600000','样本',10.05),1106)
        self.assertEqual(upper_cents('301000','样本',10),1200)
        self.assertTrue(at_limit(11.06,1106))
        self.assertFalse(at_limit(11.05,1106))
        for name in ['N样本','C样本','退市样本','样本退']:
            self.assertIsNone(upper_cents('000001',name,10))
        self.assertIsNone(upper_cents('600000','样本',None))
    def test_refill_and_watchlist(self):
        with TemporaryDirectory() as d:
            f=Feed(Path(d)/'sample')
            f.watch=['600009']
            def publish(n,price):
                rows=[dict(f13=1,f12=str(600000+i),f14='模拟',f18=10,f2=price if i==9 else 10,
                           f124=t+90*n,f62=n*(1+i),f66=0) for i in range(10)]
                got=REGISTRY['marketlist'].collect(lambda i:(10,rows))
                f.publish('marketlist',got,t+90*n)
            for n in range(3):publish(n,11)
            self.assertEqual(f.focus,[str(600000+i) for i in range(8,0,-1)])
            self.assertEqual(len(f.data['marketlist']),10)
            f.focus_update([dict(code='sh600008',price=11,name='模拟',stamp=t+195,today=[t+195,100,100],move=10,gap=5)],['sh600008'],t+195)
            self.assertEqual(f.focus,[str(600000+i) for i in range(7,-1,-1)])
            self.assertEqual(f.watch,['600009'])
            publish(3,10.99)
            self.assertEqual(f.focus[0],'600009')
    def test_active_not_count(self):
        def q(n,v,a):return NS(code='000001',market_id=0,time_raw=n,total_hand=v,active1=a)
        def tick(i):return NS(time_minutes=601,volume=i,order_count=3,price_milli=10000,status_raw=0,is_trade=True,is_after_hours_fixed_price=False)
        delta=interval(list(map(tick,[1,2,3,4])),list(map(tick,[2,3,4,5,6])))
        self.assertEqual(compare(q(1,1,10),q(2,12,12),delta),dict(active_delta=2,records=2,reported_count=6,lots=11))
        self.assertRaises(ValueError,compare,q(1,1,10),q(2,13,12),delta)
        self.assertRaises(ValueError,interval,[tick(1)]*5,[tick(1)]*5)

    def test_same_fund_stamp_keeps_new_volume(self):
        with TemporaryDirectory() as d:
            f=Feed(Path(d)/'w')
            f.watch=['600000']
            for i in (0,15):
                stamp=t+i
                f.focus_update([dict(code='sh600000',name='样本',stamp=stamp,price=10,
                    move=0,gap=0,today=[t,100,0],volume={'lots30':100+i})],['sh600000'],stamp)
            self.assertEqual(f.data['focus'][0]['volume']['lots30'],115)
            self.assertEqual(len(f.history['focus']['600000']),1)

    def test_no_probe_when_dashboard_running(self):
        import verify_active1
        with patch('verify_active1.phase',return_value=('day','am')),patch('socket.socket') as sock:
            sock.return_value.__enter__.return_value.connect_ex.return_value=0
            with self.assertRaisesRegex(RuntimeError,'拒绝并跑'):
                verify_active1.probe()
