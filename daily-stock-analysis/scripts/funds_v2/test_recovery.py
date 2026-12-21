"""Network-free recovery tests."""
import io, unittest
from unittest.mock import patch,Mock
import contextlib
from types import SimpleNamespace
import urllib.error
import radar as r

class Recovery(unittest.TestCase):
    def simulate(self, errors, expected, issued=0, terminal=False):
        waits=[]; connections=[]
        now=[0.]
        def wait(sec):
            waits.append(sec)
            now[0]+=sec
        def read(log):
            log.extend([0]*issued)
            if errors:
                now[0]+=6
                raise errors.pop(0)
            raise End()
        @contextlib.contextmanager
        def connect(opts):
            connections.append(1)
            yield {},read
        c=Mock()
        c.manager.begin.return_value={p.ID:{'enabled':True} for p in r.REGISTRY.values()}
        clock=SimpleNamespace(time=lambda:1797833600+now[0],monotonic=lambda:now[0],sleep=wait)
        with patch.object(r,'control',c,create=True),patch.object(r,'guard'),patch.object(r,'time',clock),patch.object(r,'state',{}),patch.object(r.REGISTRY['market'],'connect',connect),contextlib.redirect_stdout(io.StringIO()):
            # Escape the loop after the simulated failure streak without starting a live scan.
            class End(BaseException): pass
            with self.assertRaises(RuntimeError if terminal else End):r.run()
        self.assertEqual(waits,expected)
        c.request.assert_not_called()
        c.feed.focus_update.assert_not_called()
        return len(connections)
    def test_once(self):
        self.assertEqual(self.simulate([TimeoutError()],[2]),1)
    def test_mid_batch(self):
        self.assertEqual(self.simulate([TimeoutError()],[9],6),1)
    def test_reconnect(self):
        self.assertEqual(self.simulate([OSError(),ConnectionError()],[2,5]),2)
    def test_stop_on_repeated_failure(self):
        self.simulate([OSError() for _ in range(6)],[2,5,10,20,30],terminal=True)
    def test_rate_limited_no_retry(self):
        for code in (403,429):
            with urllib.error.HTTPError('local',code,'',{},None) as error:
                self.simulate([error],[],terminal=True)
