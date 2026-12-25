import unittest
from unittest.mock import patch,Mock
from datetime import datetime
from threading import Event
from types import SimpleNamespace
import radar as r
from providers.clock import BJ,phase

class Session(unittest.TestCase):
    def test_full_day(self):
        now=datetime(2026,12,28,9,29,59,tzinfo=BJ)
        clock=[now.timestamp()]
        ctl=SimpleNamespace(stop=Event(),feed=Mock(),slow=lambda:None)
        seen=[]
        def run():
            self.assertFalse(ctl.stop.is_set())
            seen.append(phase(clock[0])[1])
            h,m=(11,30) if len(seen)==1 else (14,57)
            clock[0]=now.replace(hour=h,minute=m,second=0).timestamp()
            raise r.SessionEnded()
        def sleep(delay):
            self.assertTrue(ctl.stop.is_set())
            clock[0]+=delay
        with patch.object(r,'control',ctl,create=True),patch.object(r,'guard'),patch.object(r,'run',run),patch.object(r,'state',{}),patch.object(r,'time',SimpleNamespace(time=lambda:clock[0],sleep=sleep)):
            r.collect()
        self.assertEqual(seen,['am','pm'])
        self.assertTrue(ctl.stop.is_set())
        self.assertEqual(ctl.feed.reset.call_count,6)
    def test_conflict_stops(self):
        ctl=SimpleNamespace(stop=Event())
        with patch.object(r,'control',ctl,create=True),patch.object(r,'state',{}),patch.object(r,'guard',side_effect=RuntimeError('冲突')),patch.object(r,'run') as run,patch.object(r,'time',SimpleNamespace(time=lambda:datetime(2026,12,28,10,tzinfo=BJ).timestamp())):
            r.collect()
            run.assert_not_called()
            self.assertTrue(ctl.stop.is_set())
            self.assertIsNone(ctl.session_day)

    def test_retry_bounds(self):
        self.assertEqual(r.recovery_plan(1,True,0,0),(2,False))
        self.assertEqual(r.recovery_plan(1,True,6,12),(9,False))
        self.assertEqual(r.recovery_plan(2,True,18,12),(5,True))
        self.assertEqual([r.recovery_plan(i,False,0,0)[0] for i in range(1,6)],[2,5,10,20,30])

    def test_start_during_lunch(self):
        now=datetime(2026,12,28,12,15,tzinfo=BJ)
        clock=[now.timestamp()]
        seen=[]
        ctl=SimpleNamespace(stop=Event(),feed=Mock(),slow=lambda:None)
        def run():
            seen.append(datetime.fromtimestamp(clock[0],BJ))
            clock[0]=now.replace(hour=14,minute=57).timestamp()
            raise r.SessionEnded()
        def sleep(n):
            self.assertTrue(ctl.stop.is_set())
            clock[0]+=n
        with patch.object(r,'control',ctl,create=True),patch.object(r,'guard'),patch.object(r,'run',run),patch.object(r,'state',{}),patch.object(r,'time',SimpleNamespace(time=lambda:clock[0],sleep=sleep)):
            r.collect()
        self.assertEqual(seen,[now.replace(hour=13,minute=0)])
