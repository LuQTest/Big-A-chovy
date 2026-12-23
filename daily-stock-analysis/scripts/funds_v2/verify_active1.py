"""Optional isolated probe. No imports from the dashboard, no calls during normal use."""
import os, socket, time
from providers.clock import phase

def compare(a,b,ticks):
    # latest page may run beyond b. Require an unambiguous match by volume,
    # ordered ticks and a stable boundary at both ends (snapshots bracket reads).
    if a.code!=b.code or a.market_id!=b.market_id or b.time_raw<=a.time_raw:
        raise ValueError('快照不匹配')
    lots=b.total_hand-a.total_hand
    if lots<=0 or b.active1<a.active1:
        raise ValueError('无有效成交或计数回退')
    rows=[x for x in ticks if x.is_trade and not x.is_after_hours_fixed_price]
    if any(x.volume<=0 or x.order_count<=0 for x in rows) or sum(x.volume for x in rows)!=lots:
        raise ValueError('明细与快照成交量不一致或笔数无效')
    return dict(active_delta=b.active1-a.active1,records=len(rows),
                reported_count=sum(x.order_count for x in rows),lots=lots)

def key(x):
    return x.time_minutes,x.price_milli,x.volume,x.order_count,x.status_raw

def interval(old,new):
    # Require chronological page order and a unique overlap of at least three rows.
    if any(any(a.time_minutes>b.time_minutes for a,b in zip(page,page[1:])) for page in (old,new)):
        raise ValueError('非时间升序')
    a,b=list(map(key,old)),list(map(key,new))
    matches=[n for n in range(3,min(len(a),len(b))+1) if a[-n:]==b[:n]]
    if len(matches)!=1:raise ValueError('无法唯一对齐分笔')
    return new[matches[0]:]

def guard(start):
    if not start or phase(time.time())!=start:raise RuntimeError('仅允许同一连续交易时段')
    for port in (8765,18769,8876):
        with socket.socket() as s:
            if s.connect_ex(('127.0.0.1',port))==0:
                raise RuntimeError('看板在运行，拒绝并跑')

def probe():
    start=phase(time.time())
    guard(start)
    from eltdx import TdxClient
    code='sz000001'
    with TdxClient(server_count=1,connections_per_server=1,heartbeat_interval=None,timeout=4) as client:
        def sample():
            guard(start)
            a=client.quotes.get_snapshots([code])[0]
            guard(start)
            page=client.trades.today(code,count=80)
            guard(start)
            b=client.quotes.get_snapshots([code])[0]
            if (a.total_hand,a.active1,a.amount)!=(b.total_hand,b.active1,b.amount) or page.code!=b.code or page.market_id!=b.market_id:
                raise ValueError('读取期间发生变化，丢弃样本')
            return b,page.ticks
        a,old=sample()
        time.sleep(30)
        b,new=sample()
        guard(start)
        print(compare(a,b,interval(old,new)))

if __name__=='__main__':
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        os.environ['ELTDX_DATA_DIR']=folder
        probe()
