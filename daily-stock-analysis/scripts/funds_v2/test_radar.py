import unittest
from radar import Radar, change, extract, datetime, BJ, phase
t=datetime(2026,12,18,10,0,tzinfo=BJ).timestamp()
class Checks(unittest.TestCase):
    def test_capture(self):
        k='sz000001'
        a=Radar({k:'模拟'})
        for i in range(7):
            s=t+i*15
            keys=a.select({k:(s,10,10000+200*i,i+1,10,10)},s)
            self.assertEqual(bool(keys),i>=2)
            rows=a.display(keys,{k:[s,100*i,-50*i]},s)
        self.assertEqual(rows[0]['amount'],[400,800,None])
        self.assertEqual(rows[0]['flow'],[200,-100,400,-200])
        self.assertEqual(a.display(keys,{},s)[0]['flow'],[None]*4)
        self.assertEqual(a.display(keys,{k:[s-3,100,30]},s)[0]['today'],[None]*3)
        a.select({k:(s+15,10,500,2,10,10)},s+15)
        self.assertEqual(len(a.history[k]),1)
    def test_limits(self):
        a=Radar({str(j):'模拟' for j in range(60)})
        for i in range(15):
            s=t+i*15
            keys=a.select({str(j):(s,10,10000+i*(1+j),i+1,10,10) for j in range(60)},s)
            self.assertLessEqual(len(keys),60)
            self.assertEqual(len(set(keys)),len(keys))
        self.assertEqual(len(a.leaders),8)
        self.assertEqual(set(keys),set().union(*a.focus))
        self.assertRaises(ValueError,a.select,{},s)
    def test_missing(self):
        row=dict(f13=0,f12='000001',f62=0,f66='-',f124=t)
        data={'rc':0,'data':{'diff':[row]}}
        self.assertEqual(extract(data,['sz000001'],t),{'sz000001':[t,0,None]})
        self.assertFalse(extract(data,['sz000001'],t+45))
        self.assertFalse(extract(data,['sh000001'],t))
        self.assertIsNone(phase(t+7200))
        self.assertIsNone(change([[t,2],[t+45,3]],30,1))
    def test_rotation(self):
        r=Radar({str(j):'模拟' for j in range(64)})
        for i in range(10):
            s=t+i*15
            quotes={str(j):(s,10,1e6+i*500+max(0,min(1,i-j//8))*50000,i+1,10,1000) for j in range(64)}
            keys=r.select(quotes,s)
            self.assertLessEqual(len(keys),60)
            self.assertEqual(len(keys),len(set(keys)))
            self.assertEqual(len(r.leaders),8 if i>=2 else 0)
        self.assertTrue(len(keys)>8)
    def test_stale(self):
        r=Radar({'sh600000':'模拟'})
        for i in range(3):
            s=t+i*15
            keys=r.select({'sh600000':(s,10,10000+i*10,i+1,10,10)},s)
        self.assertTrue(keys)
        r.select({'sh600000':(s,10,10020,3,10,10)},s+16)
        self.assertEqual(r.display(keys,{},s+16),[])
    def test_independent_near(self):
        radar=Radar({str(i):'模拟' for i in range(30)})
        for i in range(3):
            q={str(n):(t+i*15,10,100000+i*(100-n),i+1,10,105 if n<8 else 100) for n in range(30)}
            keys=radar.select(q,t+i*15)
        self.assertEqual(radar.near,['8','9','10','11'])
        self.assertEqual(len(keys),12)
        self.assertEqual(len(radar.leaders),8)
    def test_missing_volume(self):
        r=Radar({'x':'模拟'})
        for j in range(3):
            s=t+j*15
            r.select({'x':(s,10,1000+j,j+1,10,0)},s)
        self.assertEqual(r.near,[])
    def test_pacing(self):
        from radar import pace_wait
        self.assertEqual(pace_wait(None,0,10),0)
        self.assertAlmostEqual(pace_wait(10,19,6),3.02)
        self.assertIsNone(pace_wait(10,19,2))
        self.assertEqual(pace_wait(10,25,-1),0)
