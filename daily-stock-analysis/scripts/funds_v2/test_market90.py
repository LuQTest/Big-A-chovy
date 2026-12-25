"""Offline integration: drive real scheduler, page parser, rankings and API with a virtual clock."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from collections import Counter
import time, json, sys
from controller import Controller, REGISTRY
from workspace_api import snapshot
from test_radar import t

def covered(d):
    return sum(x['windows'].get(180) is not None for x in d['stocks'])

def run(mode='switch',duration=1800,counts=(4945,495),disabled=False,cool=0,period=60):
    with TemporaryDirectory() as temp, ExitStack() as ctx:
        c=Controller(Path(temp),lambda:None)
        f=c.feed
        c.manager.data['marketlist']['period']=period
        c.manager.data['marketlist']['enabled']=not disabled
        c.manager.until=t+cool
        now=0.
        next_poll=next_check=0
        next_fast=8
        calls=[]; checks=[]; starts=[]; sectors=[]; returns=[]; errors=[]
        f.codes={str(600000+i):'sh'+str(600000+i) for i in range(counts[0])}
        f.watch=['600000','600001']
        def sleep(dt):
            nonlocal now
            now+=dt
        def page(key,n):
            board=key=='sectors'
            total=counts[int(board)]
            if n==1:(sectors if board else starts).append(now)
            calls.append((now,key))
            num=len(starts)
            rows=[dict(f12='BK%04d'%i if board else str(600000+i),f13=1,f14='模拟',f2=10,f3=0,
                       f62=10000*num+(i if num%4<2 else -i),f66=num,f124=t+int(now),f100='模拟')
                  for i in range(100*(n-1),min(100*n,total))]
            sleep(.1)
            return total,rows
        def fast():
            calls.append((now,'fast'))
            keys=list(dict.fromkeys(f.priorities()+['sh600003']))[:60]
            sleep(.15)
            f.focus_update([dict(code=k,name='模拟',price=10,move=1,gap=0,today=[t+now,now*100,now],stamp=t+now) for k in keys],keys,t+now)
        def service():
            nonlocal next_fast,next_poll,next_check
            if now>=duration:return
            if now>=next_fast and now>=cool:
                next_fast+=15
                c.request(fast)
            if now>=next_poll:
                scope=mode
                if mode=='switch':
                    scope=next(k for end,k in [(300,'focus'),(600,'radar'),(900,'watchlist'),(1200,'hidden'),(1380,'sector'),(9999,'focus')] if now<end)
                next_poll=now+5
                if scope!='hidden':
                    d=snapshot(c,{},scope)
                    if mode=='switch' and 1380<=now and (not returns or returns[-1][1]<8):
                        returns.append((round(now,2),len(d['focus']),sum(x.get('price') is not None for x in d['stocks']),covered(d)))
            if now>=next_check:
                next_check=now+3
                d=snapshot(c,{},'focus',observe_only=True)
                checks.append((now,len(d['focus']),sum(x.get('price') is not None for x in d['stocks']),covered(d)))
        def wait(dt):
            sleep(dt)
            service()
            for k,h in c.manager.health.items():
                if not h['ok']:errors.append(h['message'])
            return now>=duration
        orig=c.request
        def send(task):
            result=orig(task)
            if task is not fast:service()
            return result
        ctx.enter_context(patch.object(c,'request',send))
        ctx.enter_context(patch.object(c.stop,'wait',wait))
        ctx.enter_context(patch('time.time',lambda:t+now))
        ctx.enter_context(patch('time.monotonic',lambda:now))
        ctx.enter_context(patch('time.sleep',sleep))
        ctx.enter_context(patch('socket.socket.connect',side_effect=AssertionError('network forbidden')))
        for key in ('marketlist','sectors'):
            ctx.enter_context(patch.object(REGISTRY[key],'page',lambda n,opt,k=key:page(k,n)))
        c.slow()
        assert not errors,errors[:1]
        def peak(window):
            left=best=0
            for i,(at,_) in enumerate(calls):
                while at-calls[left][0]>=window:left+=1
                best=max(best,i-left+1)
            return best
        warm=[x for x in checks if x[0]>=240]
        return dict(counts=Counter(k for _,k in calls),total=len(calls),peaks=[peak(w) for w in (1,10,60,300)],
            starts=[round(x,1) for x in starts],sector_starts=[round(x,1) for x in sectors],
            checks=len(warm),missing_focus=sum(n!=8 for _,n,_,_ in warm),missing_price=sum(n!=p for _,n,p,_ in warm),
            missing_180=sum(n!=w for _,n,p,w in warm),return_first=returns[:1],return_ready=returns[-1:] if returns and returns[-1][1]==8 else [])

class Background(TestCase):
    def test_switch_and_return(self):
        result=run(counts=(30,5))
        self.assertEqual(len(result['starts']),30)
        self.assertTrue(result["sector_starts"])
        self.assertTrue(all(1200<=s<1412 for s in result["sector_starts"]))
        self.assertEqual(result['missing_focus'],0)
        self.assertEqual(result['missing_price'],0)
        self.assertEqual(result['return_first'][0][1:],(8,8,8))
    def test_hidden_start(self):
        r=run('hidden',360,(30,5))
        self.assertEqual(len(r['starts']),6)
        self.assertFalse(r['sector_starts'])
        self.assertEqual(r['missing_focus'],0)
    def test_fallback(self):
        r=run('hidden',360,(30,5),period=90)
        self.assertEqual(len(r['starts']),4)
    def test_disabled_and_cooling(self):
        self.assertFalse(run('focus',200,(30,5),disabled=True)['starts'])
        self.assertGreaterEqual(run('hidden',200,(30,5),cool=100)['starts'][0],100)

if __name__=='__main__':
    for mode in sys.argv[1:]:print(mode,json.dumps(run(mode)),flush=True)
