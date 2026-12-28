import unittest,tempfile,urllib.error,time
from unittest.mock import patch
from pathlib import Path
from controller import Controller,LIMITS,interval
class Limits(unittest.TestCase):
 def test_rate(self):
  self.assertEqual((interval('marketlist'),interval('sectors')),(60,90))
  with tempfile.TemporaryDirectory() as d:
   c=Controller(Path(d),lambda:None); times=[];clock=[1000.]
   with patch('time.time',lambda:clock[0]),patch('time.sleep',lambda n:clock.__setitem__(0,clock[0]+n)):
    for _ in range(850):c.request(lambda:times.append(time.time()))
   for seconds,n in LIMITS:
    self.assertTrue(all(y-x>=seconds-1e-7 for x,y in zip(times,times[n:])))
 def test_limits(self):
  for code,header in [(429,'900'),(403,'invalid')]:
   with tempfile.TemporaryDirectory() as d:
    c=Controller(Path(d),lambda:None)
    def error():raise urllib.error.HTTPError('',code,'',{'Retry-After':header},None)
    start=time.time()
    with self.assertRaises(urllib.error.HTTPError):c.request(error)
    self.assertGreaterEqual(Controller(Path(d),lambda:None).manager.until-start,900 if code==429 else 300)
    with self.assertRaises(RuntimeError):c.request(lambda:self.fail())
    def test_profile_upgrade(self):
        import json
        from providers import Manager,defaults
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)
            values=defaults()
            values['marketlist'].pop('period')
            values['sectors']['enabled']=False
            (path/'sources.json').write_text(json.dumps(dict(revision=3,values=values,until=123)))
            manager=Manager(path)
            self.assertFalse(manager.warning)
            self.assertEqual(manager.until,123)
            data=manager.begin()
            self.assertFalse(data['sectors']['enabled'])
            self.assertEqual(data['marketlist']['period'],60)
            data['marketlist']['period']=30
            self.assertRaises(ValueError,manager.save,data,3)
            data['marketlist']['period']=90
            manager.save(data,3)
            self.assertEqual(Manager(path).begin()['marketlist']['period'],90)
