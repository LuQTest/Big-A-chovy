from providers import REGISTRY, Manager
from providers.clock import phase,valid
from feeds import Feed
import time,threading,urllib.error,email.utils
from collections import deque

class Controller:
    def __init__(self,root,guard,*,watch_path=None):
        self.manager=Manager(root)
        self.feed=Feed(watch_path if watch_path is not None else root/'isolated-watchlist.json')
        self.guard=guard
        self.net=threading.Lock()
        self.requests=deque(maxlen=400)
        self.stop=threading.Event()
        self.stats={}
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
            if self.requests:
                time.sleep(max(0,.56-(time.time()-self.requests[-1])))
            self.guard()
            if self.stop.is_set():raise RuntimeError('已停止')
            self.requests.append(time.time())
            try:return task()
            except urllib.error.HTTPError as e:
                if e.code in (429,403):
                    delay=300
                    raw=e.headers.get('Retry-After','')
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
                due[k]=start+90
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
