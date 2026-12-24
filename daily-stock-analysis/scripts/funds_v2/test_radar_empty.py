"""Issue #36: a successful watchlist batch is not a radar result."""
import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import radar as r
from test_radar import t


class RadarEmpty(unittest.TestCase):
    def test_priority_only_and_recovery(self):
        code='sz000001'
        frames=[]
        clock=[t]
        class End(BaseException):
            pass

        def fetch(log):
            i=len(frames)
            if i==7:
                raise End()
            # Four scans with identical source data, then three fresh updates.
            tick=max(0,i-3)
            return {code:(clock[0],10,10000+tick*100,100+tick,10,10)}

        def sleep(delay):
            frames.append(r.state)
            clock[0]+=delay

        ctl=Mock()
        ctl.manager.begin.return_value={p.ID:{'enabled':True} for p in r.REGISTRY.values()}
        ctl.manager.until=0
        ctl.feed.priorities.return_value=[code]
        ctl.request.side_effect=lambda task:task()
        fake=SimpleNamespace(time=lambda:clock[0],monotonic=lambda:clock[0],perf_counter=lambda:clock[0],sleep=sleep)
        with patch.object(r,'control',ctl,create=True),patch.object(r,'time',fake), \
             patch.object(r,'guard'),patch.object(r,'state',{}),contextlib.redirect_stdout(io.StringIO()), \
             patch.object(r.REGISTRY['market'],'connect',return_value=contextlib.nullcontext(({code:'模拟'},fetch))), \
             patch.object(r.REGISTRY['funds'],'fetch',side_effect=lambda keys,opts:{code:[clock[0],0,0]}):
            with self.assertRaises(End):
                r.run()
        self.assertEqual(ctl.request.call_count,7)
        self.assertEqual(frames[0]['matched'],1)
        self.assertEqual(frames[0]['radarRequested'],0)
        self.assertIn('等待 30 秒',frames[0]['status'])
        for frame in frames[1:4]:
            self.assertIn('未更新',frame['status'])
            self.assertFalse(frame['rows'])
        self.assertEqual(frames[4]['resets'],1)
        self.assertEqual(frames[5]['baselines'],0)
        self.assertFalse(frames[5]['rows'])
        self.assertEqual(frames[6]['radarMatched'],1)
        self.assertEqual(frames[6]['baselines'],1)
        self.assertEqual(frames[6]['rows'][0]['code'],code)

    def test_zero_and_reset(self):
        radar=r.Radar({'x':'模拟'})
        for i in range(3):
            s=t+15*i
            radar.select({'x':(s,10,1000,i+1,10,1)},s)
        self.assertEqual(radar.scan_stats['baselines'],1)
        self.assertIn('未增加',radar.empty_reason())
        radar.select({'x':(s+15,10,500,1,10,1)},s+15)
        self.assertIn('重置',radar.empty_reason())
