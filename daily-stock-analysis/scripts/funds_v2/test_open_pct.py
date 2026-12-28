from unittest import TestCase
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from test_radar import t
from controller import Controller
from radar import Radar
from workspace_api import snapshot,opening_pct
def fixtures(path):
 c=Controller(path,lambda:None)
 codes=['600001','600002','600003','600004']
 r=Radar({'sh'+k:'模拟'+k for k in codes})
 for i in range(3):
  s=t-30+i*15
  keys=r.select({'sh'+k:(s,10.4,10000+200*i,i+1,10,10+i,0,op) for k,op in zip(codes,[9.9,10.2,10,None])},s)
 c.feed.capture_volume(r.history)
 c.feed.stamps['marketlist']=t
 c.feed.data['marketlist']=[dict(code=k,name='模拟',at=t,windows={},sector='') for k in codes]
 c.feed.focus=codes[:]
 c.feed.names=dict(zip(codes,codes))
 rows=r.display(keys,{},t)
 return c,dict(rows=rows,stamp=t,round=3,status='采集中')
class Opening(TestCase):
 def test_both(self):
  with TemporaryDirectory() as td,patch('time.time',return_value=t):
   c,state=fixtures(Path(td))
   for page in ('focus','radar'):
    a=snapshot(c,state,page,observe_only=True)
    self.assertEqual({s['code']:s['openPct'] for s in a['stocks']},{'600001':-1,'600002':2,'600003':0,'600004':None})
    self.assertIsNone(snapshot(c,state,page,etag='"'+a['revision']+'"',observe_only=True))
   self.assertFalse(c.requests)
 def test_missing(self):
  for p,o in [(0,10),(10,0),(None,9),(9,None),(9,float('nan'))]:
   self.assertIsNone(opening_pct([(t,0,0,0,p,0,0,o)],t))
  self.assertIsNone(opening_pct([(t,0,0,0,10,0,0,9)],t+31))
  self.assertIsNone(opening_pct([(t,0,0,0,10,0,0,9)],t+86400))
