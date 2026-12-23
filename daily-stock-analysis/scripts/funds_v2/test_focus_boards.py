from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from controller import Controller
from test_radar import t
from workspace_api import snapshot


class FocusBoards(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.control = Controller(Path(folder.name), lambda: None)
        self.feed = self.control.feed
        self.main = ['60000' + str(i) for i in range(9)]
        self.growth = ['30000' + str(i) for i in range(9)]
        codes = self.main + self.growth
        self.feed.codes = {k: ('sh' if k.startswith('6') else 'sz') + k for k in codes}
        self.feed.watch = [self.growth[0]]
        clock = patch('time.time', return_value=t + 180)
        clock.start()
        self.addCleanup(clock.stop)
        for step in range(3):
            stamp = t + step * 90
            self.feed.publish('marketlist', [
                dict(code=k, at=stamp, sector='行业', name=k, price=10, vwap=10,
                     main=step * (i + 1), large=0) for i, k in enumerate(codes)
            ], stamp)

    def test_filter_before_top_eight(self):
        f = self.feed
        self.assertEqual(f.focus, self.growth[:0:-1])
        before = snapshot(self.control, {}, 'status')
        f.set_focus_board('main')
        frame = snapshot(self.control, {}, 'status', '"' + before['revision'] + '"')
        self.assertEqual(frame['focusBoard'], 'main')
        self.assertEqual(frame['focus'], self.main[:0:-1])
        self.assertEqual(f.priorities(), ['sz300000'] + ['sh' + k for k in self.main[:0:-1]])
        self.assertEqual(f.watch, ['300000'])
        self.assertFalse(f.requested)
        self.assertFalse(f.demand)
        self.assertFalse(self.control.requests)
        f.set_range(0, 15)
        self.assertEqual(f.focus, self.main[:0:-1])
        f.set_focus_board('chinext')
        self.assertEqual(f.focus, self.growth[:0:-1])
        with self.assertRaises(ValueError):
            f.set_focus_board('star')
        f.set_focus_board('both')
        self.assertEqual(f.focus, self.growth[:0:-1])

    def test_missing_and_ineligible_never_fill(self):
        f = self.feed
        rows = f.data['marketlist']
        rows[8]['windows'][180] = None
        rows[7]['windows'][180]['net'] = 0
        rows[6]['price'] = 105
        rows[5]['at'] = t
        rows[4]['windows'][180]['net'] = -1
        rows[3]['windows'][180]['net'] = rows[2]['windows'][180]['net']
        f.set_focus_board('main')
        self.assertEqual(f.focus, [self.main[i] for i in (2,3,1,0)])
        f.rank(t + 300)
        self.assertFalse(f.focus)
