import time, json, re, urllib.request, urllib.parse
from pathlib import Path
from .clock import phase,valid

ID='eastmoney'
ROLE='funds'
TITLE='东方财富资金'
NOTE='批量核对主力与超大单净流入 · f62 / f66'
cfg=json.loads((Path(__file__).resolve().parents[1]/'endpoints.json').read_text())
ep=cfg['endpoints']['ulist']
FIELDS={
 'enabled':dict(label='启用资金确认',default=True),
 'host':dict(label='行情主机',choices=ep['hosts'],default=ep['hosts'][0]),
 'path':dict(label='接口路径',default=ep['path'],pattern=r'/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*(?:\.[a-zA-Z0-9_-]+)?/get'),
 'ut':dict(label='公共参数 ut',default=cfg['default_ut'],pattern='[0-9a-fA-F]{32}'),
 'timeout':dict(label='请求超时（秒）',choices=[2,3,4,5,6],default=4)
}

class DirectOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def extract(data,keys,now):
    if str(data.get('rc'))!='0': raise ValueError('东财业务码异常')
    lookup={('1' if k.startswith('sh') else '0',k[2:]):k for k in keys}
    out={}
    for r in data['data']['diff']:
        k=lookup.get((str(r.get('f13')),r.get('f12')))
        at=r.get('f124')
        if not k or not valid(at) or phase(at)!=phase(now) or not -2<=now-at<=30:continue
        if k in out: raise ValueError('东财代码重复')
        out[k]=[at]+[r.get(f) if valid(r.get(f)) else None for f in ('f62','f66')]
    return out

def fetch(keys,settings):
    if not 1<=len(keys)<=60 or len(set(keys))!=len(keys):raise ValueError('批量名单无效')
    params=dict(ep['fixed_params'],ut=settings['ut'],fields='f12,f13,f62,f66,f124',
                secids=','.join(('1.' if k.startswith('sh') else '0.')+k[2:] for k in keys))
    url=settings['host']+settings['path']+'?'+urllib.parse.urlencode(params)
    req=urllib.request.Request(url,headers=cfg['default_headers'])
    with urllib.request.build_opener(DirectOnly).open(req,timeout=settings['timeout']) as r:
        return extract(json.loads(r.read(100000)),keys,time.time())
