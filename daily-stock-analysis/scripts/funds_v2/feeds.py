import time, threading, json,re
from collections import deque
from fund_flow_windows import calculate_windows
from providers import write
from limit_price import at_limit
from volume_metrics import volume_windows
from providers.clock import phase,valid
from watch_signal import next_streak,focus_pair

from typing import Dict, Any
FAST_TRACK_VWAP_BAND_PCT=0.15
FOCUS_FUNDS_MAX_AGE=30
def describe_fund_position(row: Dict[str, Any]) -> Dict[str, Any]:
    """Describe the latest price and flow segment without judging trade eligibility."""
    price, vwap = row["price"], row["vwap"]
    position = ""
    if price is not None and vwap is not None and vwap > 0:
        distance = round((price / vwap - 1) * 100, 8)
        if abs(distance) <= FAST_TRACK_VWAP_BAND_PCT:
            position = "均价附近"
        else:
            position = "高于均价" if distance > 0 else "低于均价"
    history = row["history"]
    if len(history) < 2:
        return {"position": position}
    previous, latest = history[-2:]
    span, net = latest["span"], latest["net"]
    if span is None or not 0 < span <= FOCUS_FUNDS_MAX_AGE or net is None:
        return {"position": position}
    retreat = price is not None and previous["price"] is not None and price < previous["price"]
    flow = "净流入" if net > 0 else "净流出" if net < 0 else "资金持平"
    return {
        "position": position, "flow": flow, "span": span,
        "retreat": retreat, "net": net,
    }

def windows(history,t,short=False):
    return calculate_windows(((x['at'],x['main']) for x in history),as_of=t,
            max_age_seconds=30 if short else 90,tolerance_seconds=8 if short else 45,
            targets=(30,60,180,300) if short else (180,300,1800,3600))

class Feed:
    def __init__(self,path):
        self.lock=threading.RLock()
        self.path=path
        self.watch=json.loads(path.read_text()) if path.exists() else []
        self.codes={}; self.baselines={}
        self.limits=(0,100)
        self.focus_board=None  # Before the first preference, keep the two-board universe.
        self.names={}; self.last_prices={}
        self.demand={}
        self.limits_by_code={}
        self.blocked=set()
        self.volume_samples={}
        self.watch_streaks={}
        self.history={x:{} for x in ('sectors','marketlist','focus')}
        self.data={}; self.stamps={}; self.focus=[]; self.requested=[]; self.joined={}
    def capture_volume(self, history):
        samples={key[2:]:tuple(h)[-8:] for key,h in history.items() if h}
        with self.lock:
            self.volume_samples=samples

    def focus_volume(self, now):
        result={}
        for code in self.focus:
            h=self.volume_samples.get(code)
            if h and 0<=now-h[-1][0]<=30 and phase(now)==phase(h[-1][0]):
                result[code]=dict(volume_windows(h),receivedAt=h[-1][0])
        return result

    def fill_three_minutes(self, row, now):
        # Display only. Prefer the current endpoint, then a still fresh pair.
        # Never append a slow point to the live fast history.
        code=row['code']
        slow=dict(self.baselines.get(code,()))
        fast={r['at']:r['main'] for r in self.history['focus'].get(code,()) if valid(r['main'])}
        points=sorted((at,v) for at,v in (slow | fast).items() if at<=row['at'] and valid(v))
        for i in range(len(points)-1,0,-1):
            end=points[i][0]
            if not 0<=now-end<=30 or phase(end)!=phase(now):break
            w=calculate_windows(points[:i+1],as_of=end,max_age_seconds=0,
                                tolerance_seconds=45,targets=(180,))[180]
            if w:
                w['baseline_source']='fast' if end-w['span_seconds'] in fast else 'slow'
                if end!=row['at']:w['asOf']=end
                row['windows'][180]=w
                break

    def set_focus_board(self, board):
        if board not in ('main','chinext','both'):
            raise ValueError('交易板范围无效')
        with self.lock:
            if board != self.focus_board:
                self.focus_board=board
                self.rank()

    def board_matches(self, code):
        if self.focus_board == 'main':
            return code.startswith(('600','601','603','605','000','001','002','003'))
        if self.focus_board == 'chinext':
            return code.startswith(('300','301'))
        return True  # marketlist already requests only main and ChiNext

    def set_range(self,low,high):
        if not valid(low) or low<0 or (high is not None and (not valid(high) or high<low)):
            raise ValueError('价格范围无效')
        with self.lock:
            self.limits=(low,high)
            self.rank()
            return self.limits
    def remember_price(self,code,name,price,at,source,now):
        # Only display data. Never put prices back into the fund histories.
        if not (valid(price) and price>0 and valid(at) and phase(at)==phase(now)
                and 0<=now-at<=(30 if source=='eltdx' else 90)):return
        prev=self.last_prices.get(code)
        if not prev or at>prev['priceAt'] or (at==prev['priceAt'] and source=='eltdx' and prev['priceOrigin']=='marketlist'):
            self.last_prices[code]=dict(code=code,name=name,price=price,priceAt=at,priceOrigin=source)
    def prune_prices(self):
        keep=set(self.focus+self.watch)
        self.last_prices={k:v for k,v in self.last_prices.items() if k in keep}
    def rank(self,now=None):
        low,high=self.limits
        scores=[]
        if now is None:now=time.time()
        for row in self.data.get('marketlist',[]):
            if not self.board_matches(row['code']):continue
            if phase(now) is None or phase(now)!=phase(row['at']) or not 0<=now-row['at']<=90:continue
            price=row.get('price')
            if row['code'] in self.blocked or at_limit(price,row.get('limitCents')):continue
            w=row['windows'][180]
            if valid(price) and price>0 and low<=price and (high is None or price<=high) and w and w['net']>0:
                scores.append((-w['net'],row['code']))
        chosen=[k for _,k in sorted(scores)[:8]]
        # Keep the original join time across re-ranking. Never extend a pending quote.
        self.joined={k:self.joined[k] if k in self.joined else now for k in chosen
                     if k not in self.focus or k in self.joined}
        self.focus=chosen
        self.prune_prices()
        for x in self.data.get('marketlist',()):
            if x['code'] in chosen:
                self.remember_price(x['code'],x.get('name'),x['price'],x['at'],'marketlist',now)
    def update(self,obj):
        with self.lock:
            new=self.watch.copy()
            if obj=={'clear':True}:new=[]
            else:
                code=obj.get('code')
                if type(code)!=str or not re.fullmatch('[0-9]{6}',code) or type(obj.get('selected'))!=bool:raise ValueError('请输入六位有效代码')
                if obj['selected'] and code not in new:
                    if not self.codes:raise ValueError('等待代码表更新')
                    if code not in self.codes:raise ValueError('代码不在当前 A 股名单内')
                    if len(new)>=15:raise ValueError('自选上限 15 只')
                    new.append(code)
                elif not obj['selected'] and code in new:new.remove(code)
            write(self.path,new)
            self.watch=new
            self.prune_prices()
            return new
    def want(self,key):
        with self.lock:self.demand[key]=time.monotonic()+32
    def wanted(self,key):
        return time.monotonic()<self.demand.get(key,0)
    def reset(self,key):
        with self.lock:
            self.history[key]={}
            self.data.pop(key,None);self.stamps.pop(key,None)
            if key=='marketlist':self.focus=[]; self.baselines={}; self.joined={}; self.limits_by_code={}; self.blocked.clear()
            if key=='focus':self.requested=[]; self.volume_samples={}; self.watch_streaks={}
    def priorities(self):
        with self.lock:
            live=self.focus if time.time()-self.stamps.get('marketlist',0)<135 else []
            return [self.codes[c] for c in self.watch+live if c in self.codes]
    def publish(self,key,rows,stamp):
        short=key=='focus'
        h=self.history[key]
        out=[]
        for r in rows:
            if not r['at'] or not 0<=stamp-r['at']<=(30 if short else 90) or phase(r['at'])!=phase(stamp):continue
            seq=h.setdefault(r['code'],deque(maxlen=44))
            if seq and phase(seq[-1]['at'])!=phase(stamp):seq.clear()
            if seq and seq[-1]['at']>r['at']:continue
            if not seq or seq[-1]['at']<r['at']:
                span=r['at']-seq[-1]['at'] if seq else None
                delta=r['main']-seq[-1]['main'] if seq and None not in (r['main'],seq[-1]['main']) else None
                large_net=r['large']-seq[-1]['large'] if seq and valid(r.get('large')) and valid(seq[-1].get('large')) else None
                if span and span>(30 if short else 135):delta=large_net=None
                seq.append(dict(r,span=span,net=delta,largeNet=large_net))
            item=dict(seq[-1],windows=windows(seq,stamp,short))
            if short and r.get('priceAt',0)>item.get('priceAt',0):
                for k in ('priceAt','price','vwap','change','volume'):
                    item[k]=r.get(k)
            item['received']=stamp
            if key=='sectors':
                item['points']=[[x['at'],x['main']] for x in list(seq)[-6:]]
            else:
                item['history']=[{k:x.get(k) for k in ('at','net','span','price','vwap','largeNet')} for x in seq if stamp-x['at']<=600]
            if short:item["observation"]=describe_fund_position(item)
            out.append(item)
        if not out and rows and not short:raise ValueError('行情过期')
        with self.lock:
            self.data[key]=out
            self.stamps[key]=stamp
            if short:
                for row in out:
                    if valid(row.get('price')) and row['price']>0:
                        self.joined.pop(row['code'],None)
            if key=='marketlist':
                self.limits_by_code={r['code']:(r.get('limitCents'),r['at']) for r in out}
                self.blocked.clear()
                self.baselines={r['code']:tuple((x['at'],x['main']) for x in list(h[r['code']])[-7:]) for r in out}
                self.rank(stamp)
    def focus_update(self,rows,keys,stamp,sent=True):
        with self.lock:self._focus_update(rows,keys,stamp,sent)
    def _focus_update(self,rows,keys,stamp,sent):
        self.requested=[x[2:] for x in keys] if sent else []
        self.history['focus']={k:v for k,v in self.history['focus'].items() if k in self.requested}
        quotes=[]
        # Refill only from eligible slow rows; never change the user's watchlist.
        before=len(self.blocked)
        for x in rows:
            code=x['code'][2:]
            cap,asof=self.limits_by_code.get(code,(None,0))
            if asof<=x['stamp']<=stamp and stamp-x['stamp']<=30 and at_limit(x['price'],cap):
                self.blocked.add(code)
        if len(self.blocked)>before and self.blocked.intersection(self.focus):
            self.rank(stamp)
        for x in rows:
            code=x['code'][2:]
            if code not in self.watch+self.focus:continue
            self.remember_price(code,x['name'],x['price'],x['stamp'],'eltdx',stamp)
            at,m,large=x['today']
            if at and valid(x['price']) and x['price']>0 and 0<=stamp-x['stamp']<=30:
                quotes.append(dict(code=x['code'][2:],key=x['code'][2:],at=at,main=m,large=large,volume=x.get('volume'),priceAt=x['stamp'],price=x['price'],name=x['name'],
                   sector='',change=x['move'],vwap=x['price']/(1+x['gap']/100) if x['gap']!=None else None))
        self.publish('focus',quotes,stamp)
        current={}
        for x in rows if sent else ():
            code=x['code'][2:]
            if code not in self.requested:continue
            at=x['today'][0]
            pair=x.get('flow',[])[:2]
            if x.get('focusOnly'):
                if code not in self.focus:continue
                pair=focus_pair(self.history['focus'].get(code),at)
            streak=next_streak(self.watch_streaks.get(code),at,pair,stamp)
            if streak:current[code]=streak
        self.watch_streaks=current
    def get(self,scope,*,observe_only=False):
        with self.lock:
            fast=scope in ('focus','watchlist')
            board=scope in ('sector','members')
            if not observe_only and scope in ('market','members','focus'):self.want('marketlist')
            if board and not observe_only:self.want('sectors')
            now=time.time()
            def recent(k):return self.data.get(k,[]) if now-self.stamps.get(k,0)<(32 if k=='focus' else 135) and phase(now)==phase(self.stamps.get(k,0)) else []
            stocks=recent('marketlist')
            focus=self.focus if stocks else []
            rows=recent('focus') if fast else ([] if scope=='sector' else stocks)
            if fast and stocks:
                bycode={r['code']:r for r in stocks}
                merged=[]
                for x in rows:
                    slow=bycode.get(x['code'])
                    if slow and abs(x['at']-slow['at'])<=100:
                        x=dict(x,sector=slow['sector'],high=slow.get('high'),low=slow.get('low'),windows=x['windows'].copy())
                        samples=[p for p in self.baselines.get(x['code'],()) if p[0]<x['at']]
                        samples.append((x['at'],x['main']))
                        extra=calculate_windows(samples,as_of=x['at'],max_age_seconds=0,tolerance_seconds=45,targets=(180,300))
                        for n,value in extra.items():
                            if value and not x['windows'].get(n):x['windows'][n]=dict(value,baseline_source='slow')
                    if (scope=='focus' and slow and valid(x['main'])
                            and not x['windows'].get(180) and 0<=now-x['at']<=30):
                        x=dict(x,windows=x['windows'].copy())
                        self.fill_three_minutes(x,now)
                    merged.append(x)
                rows=merged
            sectors=recent('sectors') if board else []
            primary=sectors if board else rows
            stamp=max((x['at'] for x in primary),default=None)
            frame=dict(state='complete' if primary else 'waiting',receivedAt=self.stamps.get('focus' if fast else 'sectors' if board else 'marketlist'),
                    data=dict(asOf=stamp,coverage=len(rows),rows=rows,sectors=sectors) if primary else None)
            return dict(focus_ready=any(x['windows'].get(180) for x in stocks),revision=str((scope,self.stamps.get('focus' if fast else 'sectors' if board else 'marketlist'),stamp,self.stamps.get('marketlist') if scope=='members' else None,bool(rows),bool(sectors))),interval_seconds=15,watchlist_limit=15,
                focus_codes=focus,requested_codes=self.requested,replay=dict(sample=fast,frames=[frame]))
