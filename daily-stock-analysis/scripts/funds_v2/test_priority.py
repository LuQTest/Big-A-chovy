from test_open_pct import t,TestCase,TemporaryDirectory,patch,Controller,Path,Radar,snapshot
from watch_signal import qualifies,next_streak
def demo(path,only=False,n=4):
 c=Controller(path,lambda:None)
 codes=['600001','600002','600003','600004']
 r=Radar({'sh'+k:'模拟'+k for k in codes})
 f=c.feed
 f.stamps['marketlist']=t
 f.data['marketlist']=[dict(code=k,name='模拟',at=t,windows={},sector='') for k in codes]
 f.focus=codes[:];f.names=dict(zip(codes,codes))
 for i in range(-2,n):
  s=t+(i-n+1)*15
  r.select({'sh'+k:(s,9.95,10000+1000*i,i+3,10,10+i,0,op) for k,op in zip(codes,[9.9,10.2,10,None])},s)
  if i<0:continue
  f.capture_volume(r.history)
  keys=list(r.names)
  if only:r.flow.clear()
  rows=r.display(keys,{k:[s,50*i,15*i] for k in keys},s)
  for row in rows:row['focusOnly']=only
  f.focus_update(rows,keys,s)
 return c,dict(rows=[] if only else rows,stamp=t,round=n,status='采集中')
class Watch(TestCase):
 def test_edges(self):
  for op,gap,expected in [(-1,0,False),(1,-.1,False),(-.99,-1,True),(.99,0,True),(0,.001,False),(0,-1.01,False),(None,0,False),(0,None,False)]:
   self.assertEqual(qualifies((t,2),op,gap,t),expected)
  self.assertFalse(qualifies((t,1),0,0,t))
  self.assertFalse(qualifies((t,2),0,0,t+31))
 def test_reset(self):
  self.assertEqual(next_streak((t,1),t,[5,9],t+1),(t,1))
  self.assertEqual(next_streak((t,1),t+31,[5,9],t+31),(t+31,1))
  for pair in [[0,1],[1,-1],[None,1],[]]:
   self.assertIsNone(next_streak((t,2),t+15,pair,t+15))
 def test_pages(self):
  for only in (False,True):
   for n in (3,4,5):
    with TemporaryDirectory() as td,patch('time.time',return_value=t):
     c,state=demo(Path(td),only,n)
     for page in (['focus'] if only else ['focus','radar']):
      frame=snapshot(c,state,page,observe_only=True)
      self.assertEqual([s['code'] for s in frame['stocks'] if s['priorityWatch']],['600003'] if n>=4 else [])
     self.assertEqual(c.feed.focus,['600001','600002','600003','600004'])
     self.assertFalse(c.requests)
     c.feed.focus_update([],[],t,False)
     self.assertFalse(c.feed.watch_streaks)
