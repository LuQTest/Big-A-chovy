import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

ID='eltdx'
ROLE='market'
TITLE='通达信行情'
NOTE='沪深北 A 股 · 现价、成交量、累计成交额'
FIELDS={
 'enabled':dict(label='启用行情扫描',default=True),
 'connections':dict(label='并行连接',choices=[1,2,3],default=3),
 'timeout':dict(label='连接超时（秒）',choices=[3,4,5,6,8],default=5)
}

@contextmanager
def connect(settings):
    from eltdx import TdxClient
    n=settings['connections']
    with TdxClient(timeout=settings['timeout'],heartbeat_interval=None,server_count=n,connections_per_server=1) as client, ThreadPoolExecutor(n) as pool:
        codes=[r for r in client.codes.all_markets() if r.category=='a_share']
        names={r.full_code:r.name for r in codes}
        if len(names)<5000 or len(names)!=len(codes):raise ValueError('代码表异常')
        yield names,lambda log:scan(client,pool,list(names),log,n)

def scan(client,pool,codes,log,connections):
    def grab(part):
        log.append(time.time())
        qs=client.quotes.get_snapshots(part)
        t=time.time()
        rows={q.full_code:(t,q.last_price,q.amount,q.time_raw,q.pre_close_price,q.total_hand,q.active1,getattr(q,'open_price',None)) for q in qs}
        if len(qs)!=len(part) or set(rows)!=set(part):raise ValueError('快照批次缺失或重复')
        return rows
    pending=set()
    rows={}
    for i in range(0,len(codes),200):
        if len(pending)==connections:
            done,pending=wait(pending,return_when=FIRST_COMPLETED)
            for f in done:rows.update(f.result())
        pending.add(pool.submit(grab,codes[i:i+200]))
        time.sleep(.19)
    for f in pending:rows.update(f.result())
    return rows

