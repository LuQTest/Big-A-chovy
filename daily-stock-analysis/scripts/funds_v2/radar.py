"""Local, session-bounded, non-commercial observation. Never imports the dashboard."""
import os, time, json, math, socket, threading, tempfile, urllib.request, urllib.parse, urllib.error
from pathlib import Path
from collections import deque
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parent
from controller import Controller
from volume_metrics import volume_windows
from providers import REGISTRY
from providers.clock import phase,valid,BJ
from providers.eastmoney import extract
from contextlib import ExitStack
import mimetypes
import itertools
import v2_static
import workspace_api
class SessionEnded(RuntimeError):pass

def guard():
    for port in (18769,8876):
        with socket.socket() as s:
            if s.connect_ex(('127.0.0.1',port))==0:
                raise RuntimeError('检测到其他看板，停止采集')
    current=phase(time.time())
    if not current or current!=getattr(globals().get('control'),'running_phase',current): raise SessionEnded('当前连续交易时段已结束')

def change(points, seconds, index):
    if not points or not valid(points[-1][index]): return None
    t = points[-1][0]
    choices = [(abs(t-r[0]-seconds),r) for r in points if valid(r[index]) and phase(t)==phase(r[0])]
    if not choices: return None
    error,ref = min(choices,key=lambda v:v[0])
    if error>6: return None
    return points[-1][index]-ref[index]

def pace_wait(previous,now,remaining):
    if previous is None:return 0
    delay=max(0,12.02-(now-previous))
    return delay if not delay or delay<=remaining else None

def check_inflow(previous, point, flow, now):
    """Track one double-inflow episode per radar member, using EM source times."""
    if not point or not 0 <= now-point[0] <= 30 or phase(point[0]) != phase(now) or not phase(now):
        return None
    at = point[0]
    if previous and (phase(previous['at']) != phase(at) or at-previous['at'] > 30):
        previous = None
    if previous and at <= previous['at']:
        return previous if at == previous['at'] else None
    if not all(valid(n) for n in flow[:2]):
        return None
    inflow = min(flow[:2]) > 0
    if not previous or previous.get('failedAt'):
        if inflow:
            return dict(startedAt=at, at=at)
        return dict(previous, at=at) if previous else None
    result = dict(startedAt=previous['startedAt'], at=at)
    if max(flow[:2]) < 0:
        if 'warningAt' in previous:
            result.update(warningAt=previous['warningAt'], failedAt=at, evidence=flow[:2])
        else:
            result['warningAt'] = at
    return result

class Radar:
    def __init__(self,names):
        self.names=names
        self.history={}
        self.focus=deque(maxlen=5)
        self.flow={}
        self.checks={}
    def select(self,quotes,now):
        if quotes.keys()!=self.names.keys(): raise ValueError('快照不完整')
        candidates={}
        baselines=duplicates=resets=0
        for k,row in quotes.items():
            t,p,amt,raw,prev,vol=row[:6]
            if not all(valid(x) and x>0 for x in (t,p,amt,raw)) or now-t>15:
                self.history.pop(k,None)
                continue
            h=self.history.setdefault(k,deque(maxlen=16))
            if h:
                last=h[-1]
                same_session=phase(t)==phase(last[0])
                # A frozen quote must not acquire a fresh reception time after a gap.
                if same_session and raw==last[3] and (amt,p,vol)==(last[2],last[1],last[5]):
                    duplicates+=1
                    continue
                if not same_session or t-last[0]>23 or raw<=last[3] or amt<last[2]:
                    resets+=1
                    h.clear()
            h.append(row)
            if len(h)<2:continue
            base=min(h,key=lambda x:abs(t-x[0]-30))
            if abs(t-base[0]-30)<=5:
                baselines+=1
                if amt>base[2]:
                    candidates[k]=(amt-base[2])/(t-base[0])
        self.scan_stats=dict(baselines=baselines,duplicates=duplicates,resets=resets,
                             candidates=len(candidates))
        ranked=sorted(candidates,key=lambda k:(-candidates[k],k))
        self.leaders=ranked[:8]
        self.near=[]
        for k in ranked:
            _,p,amt,_,_,vol=quotes[k][:6]
            if valid(vol) and vol>0 and .99<=p*100*vol/amt<=1:
                self.near.append(k)
                if len(self.near)==4: break
        self.focus.append(list(dict.fromkeys(self.leaders+self.near)))
        keys=list(dict.fromkeys(k for group in reversed(self.focus) for k in group))
        self.checks={k:v for k,v in self.checks.items() if k in keys}
        self.flow={k:v for k,v in self.flow.items() if k in keys}
        return keys
    def empty_reason(self):
        stats=self.scan_stats
        if not self.history:
            return '没有有效的通达信行情'
        if stats['baselines']:
            return '本轮有 30 秒基准，但成交额未增加'
        if stats['duplicates']==len(self.history):
            return '通达信行情未更新，等待新快照'
        if stats['resets']>len(self.history)//2:
            return '多数行情基准已重置，请检查扫描间隔和行情时间'
        return '等待 30 秒有效基准（通常需 3 轮扫描）'

    def display(self,keys,em,now):
        rows=[]
        checks={}
        tracked=set().union(*self.focus)
        for k in keys:
            h=self.history.get(k)
            if not h or now-h[-1][0]>25:continue
            t,p,amt,raw,prev,vol=h[-1][:6]
            point=em.get(k)
            hist=self.flow.setdefault(k,deque(maxlen=16))
            if point and hist and point[0]<hist[-1][0]:
                point=None
            if point and (not hist or point[0]>hist[-1][0]):hist.append(point)
            if point:point=hist[-1]
            vwap=amt/(vol*100) if valid(vol) and vol>0 else None
            dp=change(h,30,1)
            flow=[change(hist,n,i) if point else None for n in (30,60) for i in (1,2)]
            check=None
            if k in tracked:
                check=check_inflow(self.checks.get(k),point,flow,now)
                if check:
                    checks[k]=check
            rows.append(dict(inflowCheck=check,code=k,name=self.names[k],top=k in self.leaders,near=k in self.near,price=p,stamp=t,
                move=(p/prev-1)*100 if valid(prev) and prev>0 else None,
                gap=(p/vwap-1)*100 if vwap else None,
                move30=dp/(p-dp)*100 if dp is not None else None,
                volume=volume_windows(h),amount=[change(h,n,2) for n in (30,60,180)],
                today=point or [None]*3,
                flow=flow,
                funds=[x[:] for x in hist] if point else [],series=[[x[0],x[1],x[2],x[2]/(100*x[5]) if valid(x[5]) and x[5]>0 else None] for x in h]))
        self.checks=checks
        return rows

state={'status':'正在读取沪深北代码表','rows':[]}
def recovery_plan(streak,connected,elapsed,issued):
    # A partial scan must not cause two full bursts within one 15 s period.
    backoff=(2,5,10,20,30)[min(streak,5)-1]
    return max(backoff,15-elapsed if issued else 0),not connected or streak>=2

def run():
    global state
    guard()
    mgr=control.manager
    feed=control.feed
    market,confirm=REGISTRY['market'],REGISTRY['funds']
    session=phase(time.time())
    with ExitStack() as stack:
        previous=None; failures=0; retry=0; slow=0; calls=[]
        streak=0; failed_at=None
        for i in itertools.count():
            guard()
            if phase(time.time())!=session:break
            start=time.monotonic()
            opts=mgr.begin()
            quote,flow=opts[market.ID],opts[confirm.ID]
            if not previous or quote!=previous[market.ID]:
                stack.close()
                feed.reset('focus')
                radar=None
            elif flow!=previous[confirm.ID] and radar:
                radar.flow.clear()
                radar.checks.clear()
                feed.reset('focus')
                failures=retry=0
            previous=opts
            if not quote['enabled']:
                state=dict(status='扫描已关闭',rows=[],stamp=time.time())
                time.sleep(15)
                continue
            log=[]
            try:
                if radar is None:
                    names,fetch=stack.enter_context(market.connect(quote))
                    feed.codes={k[2:]:k for k in names}
                    feed.names={k[2:]:v for k,v in names.items()}
                    radar=Radar(names)
                begun=time.monotonic()
                rows=fetch(log)
            except Exception as e:
                streak+=1
                if failed_at is None:failed_at=time.monotonic()
                delay,reconnect=recovery_plan(streak,radar is not None,time.monotonic()-start,len(log))
                limited=getattr(e,'code',None) in (403,429)
                abort=limited or streak>=6
                reason=type(e).__name__
                msg='通达信异常 · '+reason+(' · 停止扫描' if abort else f' · {delay:.1f} 秒后重试')
                mgr.record(market,msg)
                print(json.dumps(dict(event='tdx_failure',stamp=time.time(),round=i+1,
                    stage='connect' if radar is None else 'scan',error=reason,streak=streak,
                    reconnect=reconnect,wait=None if abort else delay,tdx=log)),flush=True)
                state=dict(status=msg,stamp=time.time(),rows=[])
                if abort:raise RuntimeError(msg) from e
                if reconnect:
                    stack.close()
                    radar=None
                time.sleep(delay)
                continue
            duration=time.monotonic()-begun
            mgr.record(market,f'{len(rows)} 只 · {len(log)} 批',round(duration*1000),duration<=15)
            guard()
            if duration>25:
                print('slow',i,duration,flush=True)
                state=dict(status='扫描超时，跳过旧数据 · 重新积累基准',rows=[],duration=round(duration,2),round=i+1)
                radar=Radar(names)
                log=[]
                slow+=1
                if slow>=3:raise RuntimeError('连续三轮超过 25 秒，采集停止')
                time.sleep(2)
                continue
            if streak:
                print(json.dumps(dict(event='tdx_recovered',stamp=time.time(),round=i+1,
                    elapsed=time.monotonic()-failed_at,failures=streak)),flush=True)
                streak=0; failed_at=None
            slow=0
            local_start=time.perf_counter()
            discovery=radar.select(rows,time.time())
            # Freeze only references to the latest samples. The slow thread can
            # re-rank while the next scan is mutating Radar.history.
            feed.capture_volume(radar.history)
            keys=list(dict.fromkeys(feed.priorities()+discovery))[:60]
            local_ms=round((time.perf_counter()-local_start)*1000,2)
            assert len(keys)<=60 and len(set(keys))==len(keys)
            em={}; status='扫描延迟' if duration>15 else '采集中'
            sent=False
            delay=pace_wait(calls[-1] if calls else None,time.time(),14.5-(time.monotonic()-start))
            if not flow['enabled']:
                status='仅行情 · 东财资金已关闭'
            elif time.time()<max(mgr.until,retry):
                status='东财冷却 · 仅显示行情'
            elif keys and delay is not None:
                if delay:
                    time.sleep(delay)
                    guard()
                sent=True
                calls.append(time.time())
                try:
                    before=time.monotonic()
                    em=control.request(lambda:confirm.fetch(keys,flow))
                    count=sum(all(valid(x) for x in v) for v in em.values())
                    mgr.record(confirm,f'双字段 {count} / {len(keys)}',round((time.monotonic()-before)*1000),count==len(keys))
                    failures=0 if em else failures+1
                    if len(em)!=len(keys):status='部分东财报价缺失或过期'
                except urllib.error.HTTPError as e:
                    status=f'资金 HTTP {e.code}'
                    mgr.record(confirm,status)
                    failures+=1
                except Exception as e:
                    failures+=1
                    status='东财数据不可用 · '+type(e).__name__
                    mgr.record(confirm,status)
                if failures>=3:
                    retry=time.time()+90
                    failures=0
                    mgr.record(confirm,'连续异常，暂停 90 秒')
            elif keys: status='本轮东财请求间隔不足，跳过'
            stamp=time.time()
            result=radar.display(keys,em,stamp)
            for row in result:
                row['focusOnly']=row['code'] not in discovery
            feed.focus_update(result,keys,stamp,sent)
            tracked=set(discovery)
            result=[r for r in result if r['code'] in tracked]
            radar_keys=tracked.intersection(keys) if sent else set()
            # Priorities can fill the EM batch even before the radar has a baseline.
            if not result:
                reason=radar.empty_reason() if not tracked else '雷达候选行情已过期，等待更新'
                status=reason if status=='采集中' else reason+' · '+status
            state=dict(status=status,stamp=stamp,round=i+1,count=len(rows),valid=len(radar.history),
                       **radar.scan_stats,tracked=len(tracked),displayed=len(result),
                       radarRequested=len(radar_keys),
                       radarMatched=sum(k in radar_keys and all(valid(x) for x in v) for k,v in em.items()),
                       select_ms=local_ms,duration=round(duration,2),calls=len(calls),matched=sum(all(valid(x) for x in v) for v in em.values()),
                       requested=len(keys) if sent else 0,planned=len(keys),rows=result)
            print(json.dumps({**{k:v for k,v in state.items() if k!='rows'},'tdx':log,'east':calls[-1:] if sent else []}),flush=True)
            log=[]
            time.sleep(max(.5,15-(time.monotonic()-start)))
def schedule(day):
    global state
    while True:
        now=time.time()
        local=datetime.fromtimestamp(now,BJ)
        if local.date()!=day or local.weekday()>=5 or (local.hour,local.minute)>=(14,57):
            return
        if not phase(now):
            target=local.replace(hour=9,minute=30,second=0,microsecond=0)
            if local.hour>=11:
                target=target.replace(hour=13,minute=0)
            time.sleep(max(.1,min(15,target.timestamp()-now)))
            continue
        control.running_phase=phase(now)
        guard()
        for key in ('marketlist','focus','sectors'):
            control.feed.reset(key)
        state={'status':'正在读取沪深北代码表','rows':[]}
        control.stop.clear()
        worker=threading.Thread(target=control.slow,daemon=True)
        worker.start()
        try:
            run()
        except SessionEnded:
            pass
        finally:
            control.stop.set()
            worker.join()
            del control.running_phase
            state={'status':'暂未采集','rows':[],'stopped':True}

def collect():
    global state
    control.stop.set()
    control.session_day=datetime.fromtimestamp(time.time(),BJ).date()
    try:
        schedule(control.session_day)
        msg='当日采集结束'
    except Exception as e:
        msg=str(e)[:120] if isinstance(e,(RuntimeError,ValueError)) else type(e).__name__
    finally:
        control.stop.set()
        control.session_day=None
    print(msg,flush=True)
    state={'status':msg,'rows':[],'stopped':True}

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def safe(self):
        return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}') and self.headers.get('Sec-Fetch-Site','same-origin') in ('same-origin','none')
    def reply(self,data,code=200):
        body=json.dumps(data,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(body)
    def do_POST(self):
        if not self.safe() or self.headers.get('Origin')!='http://'+self.headers.get('Host','') or self.headers.get_content_type()!='application/json':
            return self.send_error(403)
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<=8192:raise ValueError('配置长度异常')
            body=json.loads(self.rfile.read(n))
            if not isinstance(body,dict):raise ValueError('需要配置对象')
            # A board change replaces a scheduled workspace read. It never starts a scan.
            if self.path=='/api/workspace':
                scope=body['scope']
                if not isinstance(scope,str) or scope not in workspace_api.SCOPES:
                    raise ValueError('未知模块')
                control.feed.set_focus_board(body['focusBoard'])
                return self.reply(workspace_api.snapshot(control,state,scope))
            if self.path=='/api/focus-range':
                return self.reply(dict(limits=control.feed.set_range(body['low'],body['high'])))
            if self.path=='/api/funds-watchlist':
                return self.reply(dict(codes=control.feed.update(body)))
            if self.path not in ('/api/sources','/api/validate'):return self.send_error(404)
            from providers import validate
            validate(body.get('values'))
            if self.path=='/api/sources':control.manager.save(body['values'],body.get('revision'))
            return self.reply(control.view())
        except (ValueError,TypeError,KeyError) as e:return self.reply(dict(error=str(e)[:90]),400)
        except OSError:return self.reply(dict(error='保存失败，原配置未变'),500)
    def do_GET(self):
        path=self.path.split('?')[0]
        if path in ('/','/index.html','/funds','/funds/','/radar','/sources','/sources/'):
            self.send_response(302)
            self.send_header('Location','/v2/sources' if path.startswith('/sources') else '/v2/funds' if path.startswith('/funds') else '/v2/')
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            return
        if v2_static.serve(self,ROOT,path):return
        if path.startswith(('/api','/funds/api')) and not self.safe():return self.send_error(403)
        if path=='/api/workspace':
            scope=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('scope',['radar'])[0]
            if scope not in workspace_api.SCOPES:return self.reply({'error':'未知模块'},400)
            result=workspace_api.snapshot(control,state,scope,self.headers.get('If-None-Match'))
            if result is None:
                self.send_response(304);self.end_headers();return
            return self.reply(result)
        if path=='/api/sources':return self.reply(control.view())
        if path=='/api/funds-watchlist':return self.reply(dict(codes=control.feed.watch))
        if path in ('/funds/api/focus','/funds/api/funds'):
            scope=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('scope',['market'])[0]
            if scope not in ('sector','members','focus','watchlist','market'):return self.send_error(400)
            data=control.feed.get(scope)
            if self.headers.get('If-None-Match')=='"'+data['revision']+'"':
                self.send_response(304);self.end_headers();return
            return self.reply(data)
        if path=='/api':return self.reply(state)
        self.send_error(404)
