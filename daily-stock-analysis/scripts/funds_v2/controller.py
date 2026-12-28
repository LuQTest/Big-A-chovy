from providers import REGISTRY, Manager
from providers.clock import phase,valid
from feeds import Feed
import time,threading,urllib.error,email.utils
from collections import deque

LIMITS=((1,2),(10,18),(60,60),(300,290))
def budget_delay(history, now):
    wait=max(0, history[-1]+.56-now) if history else 0
    for seconds,cap in LIMITS:
        if len(history)>=cap:
            wait=max(wait,history[-cap]+seconds-now)
    return wait

def interval(key, period=60):
    return period if key=='marketlist' else 90

class Controller:
    def __init__(self,root,guard,*,watch_path=None):
        self.manager=Manager(root)
        self.feed=Feed(watch_path if watch_path is not None else root/'isolated-watchlist.json')
        self.guard=guard
        self.net=threading.Lock()
        self.requests=deque(maxlen=400)
        self.stop=threading.Event()
        self.stats={}
        self.budget_wait=0.
    def view(self):
        obj=self.manager.view()
        now=time.time()
        times=self.requests.copy()
        obj['requests']=[sum(t>now-w for t in times) for w in (1,10,60)]
        obj['stopped']=self.stop.is_set()
        return obj
    def request(self,task):
        with self.net:
            mgr=self.manager
            if time.time()<mgr.until or self.stop.is_set():raise RuntimeError('暂停发送')
            self.budget_wait=0.
            while True:
                self.guard()
                now=time.time()
                if self.stop.is_set() or now<mgr.until:raise RuntimeError('暂停发送')
                delay=budget_delay(self.requests,now)
                if delay<=0:break
                gap=max(0,self.requests[-1]+.56-now) if self.requests else 0
                self.budget_wait+=max(0,min(.5,delay)-gap)
                time.sleep(min(.5,delay+.001))
            self.requests.append(now)
            try:return task()
            except urllib.error.HTTPError as e:
                if e.code in (429,403):
                    delay=300
                    raw=(e.headers or {}).get('Retry-After','')
                    try:delay=max(delay,int(raw) if raw.isdigit() else email.utils.parsedate_to_datetime(raw).timestamp()-time.time())
                    except (ValueError,TypeError,OverflowError):pass
                    mgr.cooldown(delay)
                raise
    def slow(self):
        due={}; previous={}
        while not self.stop.wait(.5):
            v=self.manager.view()
            for k in ('sectors','marketlist'):
                p=REGISTRY[k]
                opt=v['values'][p.ID]
                if previous.get(k)!=opt:
                    self.feed.reset(k);due[k]=0;previous[k]=opt
                # Focus ranking needs consecutive market snapshots even with no open tab.
                if not opt['enabled'] or (k=='sectors' and not self.feed.wanted(k)):
                    continue
                if time.time()<max(v['until'],due[k]):continue
                start=time.time()
                due[k]=start+interval(k,opt.get('period',60))
                def page(n):
                    if self.manager.view()['values'][p.ID]!=opt:raise RuntimeError('配置变更')
                    if time.time()-start>78:raise RuntimeError('整轮超时')
                    return self.request(lambda:p.page(n,opt))
                try:
                    rows=p.collect(page)
                    if self.manager.view()['values'][p.ID]!=opt:continue
                    self.feed.publish(k,rows,time.time())
                    self.manager.record(p,f'完整返回 {len(rows)} 条',round((time.time()-start)*1000),True)
                except Exception as e:
                    self.manager.record(p,'采集未完成 · '+str(e)[:65] if isinstance(e,(ValueError,RuntimeError)) else type(e).__name__)
