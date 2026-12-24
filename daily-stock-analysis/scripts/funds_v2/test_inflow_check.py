import unittest
from radar import Radar, check_inflow
from workspace_api import radar_stock
from test_radar import t


def step(old, offset, main=-1, large=-2):
    at = t + offset
    return check_inflow(old, [at, 0, 0], [main, large], at)


class InflowCheck(unittest.TestCase):
    def test_episode(self):
        self.assertIsNone(step(None, 0))
        active = step(None, 0, 1, 1)
        warning = step(active, 15)
        self.assertEqual(warning['warningAt'], t+15)
        self.assertEqual(step(warning, 15), warning)
        for pair in [(0, -2), (1, -2), (-1, 0), (1, 1)]:
            cleared = step(warning, 30, *pair)
            self.assertNotIn('warningAt', cleared)
            self.assertNotIn('failedAt', step(cleared, 45))
        failed = step(warning, 30)
        self.assertEqual(step(failed, 45)['failedAt'], t+30)
        self.assertEqual(step(failed, 45, 1, 1), dict(startedAt=t+45, at=t+45))

    def test_interruptions(self):
        warning = step(step(None, 0, 1, 1), 15)
        self.assertIsNone(step(warning, 30, None))
        self.assertIsNone(step(warning, 46))
        self.assertIsNone(step(warning, 14))
        self.assertIsNone(step(warning, 10800))
        self.assertIsNone(check_inflow(warning, None, [-1, -1], t+30))
        self.assertIsNone(check_inflow(warning, [t+30, 1, 2], [-1, -1], t+61))

    def test_radar_to_api(self):
        code = 'sz000001'
        radar = Radar({code: '模拟'})
        rows = []
        for i, net in enumerate([0, 0, 0, 10, 20, 5, 4]):
            stamp = t + i*15
            keys = radar.select({code: (stamp, 10, 10000+i*200, i+1, 10, 10)}, stamp)
            rows.extend(radar.display(keys, {code: [stamp, net, 2*net]}, stamp))
        check = radar_stock(rows[-1], stamp, stamp)['inflowCheck']
        self.assertEqual(check, dict(startedAt=t+60, warningAt=t+75, failedAt=t+90,
                                     at=t+90, evidence=[-16, -32]))
        self.assertNotIn('failedAt', rows[-2]['inflowCheck'])
        self.assertIsNone(radar_stock(rows[-1], stamp, stamp+31)['inflowCheck'])
        radar.display(keys, {}, stamp)
        self.assertFalse(radar.checks)
