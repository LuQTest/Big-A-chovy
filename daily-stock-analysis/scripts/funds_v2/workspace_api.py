"""Read-only projection over existing isolated snapshots. No upstream I/O."""
import hashlib
import time
from datetime import datetime
from providers.clock import phase,valid,BJ
from fund_flow_windows import calculate_windows
from watch_signal import qualifies

SCOPES={'market','sector','members','radar','watchlist','focus','status'}

def opening_pct(history, now):
    if not history or len(history[-1])<8:return None
    sample=history[-1]
    if not phase(now) or phase(sample[0])!=phase(now) or not 0<=now-sample[0]<=30:return None
    prev,opening=sample[4],sample[7]
    if not all(valid(x) and x>0 for x in (prev,opening)):return None
    return round((opening-prev)*100/prev,8)

def stock(r):
    p,v=r.get('price'),r.get('vwap')
    obs=r.get('observation',{})
    code=r['code']
    return dict(code=code,name=r.get('name') or code,market=r.get('exchange') or
                ('sh' if code.startswith('6') else 'bj' if code[0] in '489' else 'sz'),
                price=p,changePct=r.get('change'),sector=r.get('sector',''),vwap=v,
                gapPct=(p/v-1)*100 if valid(p) and valid(v) and v>0 else None,
                dayHigh=r.get('high'),dayLow=r.get('low'),mainYuan=r.get('main'),largeYuan=r.get('large'),
                volume=r.get("volume"),observation=r.get('notice') or ' · '.join(filter(None,[obs.get('position'),
                  ('回落时' if obs.get('retreat') else '')+obs.get('flow','')])) or '仅观察',
                sourceAt=r.get('at'),priceAt=r.get('priceAt'),receivedAt=r.get('received'),
                radarFlow=[None]*4,radarAmount=[None]*3,move30=None,windows=r.get('windows',{}),
                history=r.get('history',[]),dailyK=[])

def radar_stock(x,received,now):
    t,m,l=x['today']
    fresh=valid(t) and 0<=now-t<=30 and phase(t)==phase(now)
    fresh_points=x['funds'] if fresh else []
    points=[]
    previous=None
    # Price and VWAP use TDX reception times. Fund differences use EM times.
    for at,price,_,vwap in x['series']:
        points.append(dict(at=at,price=price,vwap=vwap,net=None,largeNet=None,span=None))
    for stamp,main,large in fresh_points:
        if previous and 0<stamp-previous[0]<=30 and points:
            near=min(points,key=lambda p:abs(p['at']-stamp))
            if abs(near['at']-stamp)<=8 and near['span'] is None:
                near.update(fundAt=stamp,span=stamp-previous[0],
                    net=main-previous[1] if valid(main) and valid(previous[1]) else None,
                    largeNet=large-previous[2] if valid(large) and valid(previous[2]) else None)
        previous=stamp,main,large
    row=stock(dict(code=x['code'][2:],exchange=x['code'][:2],name=x['name'],price=x['price'],
        change=x['move'],priceAt=x['stamp'],at=t if fresh else None,received=received,
        main=m if fresh else None,large=l if fresh else None,history=points,
        vwap=points[-1]['vwap'] if points else None))
    flow=x['flow'] if fresh else [None]*4
    row.update(inflowCheck=x.get("inflowCheck") if fresh else None,volume=x.get("volume"),radarTracked=True,radarTop=x['top'],radarNear=x['near'],move30=x['move30'],
       radarAmount=x['amount'],radarFlow=flow,observation='待东财确认' if not fresh else
       '短窗采集中' if None in flow[:2] else '双流入' if min(flow[:2])>0 else '双流出' if max(flow[:2])<0 else '仅观察',
       windows=calculate_windows([(s,n) for s,n,_ in fresh_points],as_of=now,max_age_seconds=30,
                                   tolerance_seconds=6,targets=(30,60,180)))
    return row

def snapshot(control,state,scope,etag=None,*,observe_only=False):
    now=time.time()
    active=phase(now) is not None and not control.stop.is_set()
    feed=control.feed
    meta=control.manager.view()
    enabled={k:v['enabled'] for k,v in meta['values'].items()}
    fast=scope in ('focus','watchlist')
    board=scope in ('sector','members')
    radar=scope=='radar'
    note=''
    if not phase(now):
        hhmm=datetime.fromtimestamp(now,BJ).strftime('%H:%M')
        scheduled=getattr(control,'session_day',None)==datetime.fromtimestamp(now,BJ).date()
        if scheduled and hhmm<'09:30':note='盘前待机 · 北京时间 09:30 自动开始'
        elif scheduled and '11:30'<=hhmm<'13:00':note='午休 · 北京时间 13:00 自动恢复'
        else:note='非采集时段 · 下个交易日请重新启动本机服务'
    elif not active:note=state.get('status') or '本机采集已停止，请检查服务日志'
    elif meta['until']>now:note='东财冷却至 '+datetime.fromtimestamp(meta['until'],BJ).strftime('%H:%M:%S')
    elif radar:note=state.get('status','等待雷达')
    elif board and not enabled['sectors']:note='行业数据源已关闭'
    elif scope in ('market','focus','members') and not enabled['marketlist']:note='全市场数据源已关闭'
    elif fast and not (enabled['eltdx'] and enabled['eastmoney']):note='快轨依赖的数据源已关闭'
    with feed.lock:
        frame={}
        codes=list(feed.watch)
        limits=feed.limits
        focus_board=feed.focus_board
        requested=list(feed.requested) if active else []
        focus=list(feed.focus) if active and now-feed.stamps.get('marketlist',0)<135 else []
        if active and (fast or board or scope=='market'):
            info=feed.get(scope,observe_only=observe_only)
            frame=info['replay']['frames'][0]['data'] or {}
            focus=info['focus_codes']
            if not note and scope=='focus' and not focus:
                note='没有符合条件的股票' if info['focus_ready'] else '后台积累 3 分钟资金基准 · 可切换页面'
        volumes=feed.focus_volume(now) if scope=='focus' and active and enabled['eltdx'] else {}
        openings={}
        if active and enabled['eltdx'] and (radar or scope=='focus'):
            visible=[x['code'][2:] for x in state.get('rows',[])] if radar else focus
            openings={c:opening_pct(feed.volume_samples.get(c),now) for c in visible}
        streaks={c:v for c,v in feed.watch_streaks.items() if c in openings and enabled['eastmoney']
                 and now>=meta['until'] and 0<=now-v[0]<=30 and v[1]>=2}
        pending={}
        selection={}
        if scope=='focus' and focus and feed.joined and enabled['marketlist'] and enabled['eltdx'] and enabled['eastmoney']:
            for x in feed.data.get('marketlist',()):
                code=x['code']
                if (code in focus and code in feed.joined and 0<=now-feed.joined[code]<=30
                        and 0<=now-x['at']<=90 and phase(x['at'])==phase(now)):
                    # The rank snapshot is historical context, never a fast signal.
                    if x['windows'].get(180):
                        selection[code]=dict(x['windows'][180],asOf=x['at'])
                    if now-x['at']<=30:
                        pending[code]=x
        prices={k:v for k,v in feed.last_prices.items()
                if active and fast and phase(v['priceAt'])==phase(now) and v['priceAt']<=now}
        names=feed.names
        stamps=feed.stamps.copy()
    rows=frame.get('rows',[])
    sectors=frame.get('sectors',[])
    if fast:
        rows=[r for r in rows if 0<=now-r['at']<=30 and 0<=now-r.get('priceAt',r['at'])<=30
              and phase(r['at'])==phase(now)==phase(r.get('priceAt',r['at']))]
    if radar:
        rows=[r for r in state.get('rows',[]) if active and 0<=now-r['stamp']<=30 and phase(r['stamp'])==phase(now)]
        if not rows and state.get('rows') and note=='采集中':
            note='雷达行情已过期，等待下一轮扫描'
    if active and not note and (board or scope=='market'):
        if board and not sectors:note='等待完整行业分页'
        elif scope!='sector' and not rows:note='等待完整全市场分页 · 首次约需 30–60 秒'
    if active:
        for k in (['sectors','marketlist'] if scope=='members' else ['sectors'] if board else ['marketlist'] if scope in ('market','focus') else []):
            h=meta['health'].get(k)
            if h and not h['ok'] and h['at']>=stamps.get(k,0):
                note='本轮采集未完成 · '+h['message']
    market_period=meta['values']['marketlist'].get('period',60)
    rev=(scope,market_period,openings,streaks,focus_board,selection,volumes,[(r['code'],r['windows'].get(180)) for r in rows] if scope=='focus' else None,tuple(pending),active,len(rows),len(sectors),note,enabled,limits,codes,focus,stamps.get('sectors') if board else None,
         stamps.get('marketlist') if scope in ('market','members') or fast else None,
         (stamps.get('focus'),requested,[(r['code'],r['at']) for r in rows],prices) if fast else None,
         (state.get('round'),state.get('stamp'),[(r['code'],bool(r['today'][0] and now-r['today'][0]<=30)) for r in rows]) if radar else None)
    token=hashlib.sha256(repr(rev).encode()).hexdigest()
    if etag=='"'+token+'"':return None
    if radar:
        stocks=[radar_stock(r,state['stamp'],now) for r in rows]
    elif fast:
        bycode={r['code']:r for r in rows}
        stocks=[]
        for code in (codes if scope=='watchlist' else focus):
            row=bycode.get(code)
            if code in pending and not row and prices.get(code,{}).get('priceAt',0)<=pending[code]['at']:
                # Presentation only. Do not insert slow quotes into the fast history.
                provisional=stock(dict(pending[code],notice='慢轨 · 等快轨'))
                provisional['windows']={n:provisional['windows'].get(n) for n in (180,300)}
                provisional['quoteSource']='marketlist'
                stocks.append(provisional)
                continue
            if not row and code in prices:
                last=prices[code]
                item=stock(dict(last,notice='仅保留价格 · 资金待更新'))
                item.update(quoteSource='priceOnly',priceOrigin=last['priceOrigin'])
                stocks.append(item)
                continue
            stocks.append(stock(row or dict(code=code,name=names.get(code),notice='已入批 · 等待行情' if code in requested else '未进本轮快轨')))
        for item in stocks:
            if item['code'] in selection and not item['windows'].get(180):
                item['selection3m']=selection[item['code']]
            if item['code'] in volumes:
                item['volume']=volumes[item['code']]
    else:stocks=[stock(r) for r in rows if valid(r.get('price')) and r['price']>0]
    if radar or scope=='focus':
        for item in stocks:
            code=item['code']
            item['openPct']=openings.get(code)
            streak=streaks.get(code)
            item['priorityWatch']=bool(streak and not item.get('quoteSource')
                and item.get('sourceAt')==streak[0]
                and qualifies(streak,item['openPct'],item.get('gapPct'),now))
    return dict(scope=scope,kind='live',marketPeriod=market_period,focusBoard=focus_board,revision=token,enabled=enabled,active=active,note=note,
        stocks=stocks,sectors=sectors,watchlist=codes,focus=focus,requested=requested if fast else [],
        limits=limits,stats={k:state.get(k) for k in ('count','valid','duration','matched','requested','baselines','radarMatched','radarRequested')} if radar and active else {})
