import json, time, re, math, urllib.request, urllib.parse
from .eastmoney import cfg,DirectOnly,FIELDS as common
from .clock import valid
from limit_price import upper_cents

class Lists:
    def __init__(self,industry):
        self.industry=industry
        self.ROLE=self.ID='sectors' if industry else 'marketlist'
        self.TITLE='行业板块资金' if industry else '全市场资金'
        self.NOTE=('东财行业 · 打开板块页时采集' if industry else '主板和创业板 · 盘中后台采集，重点跟踪与同业共享')
        self.FIELDS={**common,'enabled':dict(label='允许按需采集' if self.industry else '启用后台采集',default=True),
                     'path':dict(common['path'],default=cfg['endpoints']['clist']['path'])}
        if not industry:
            self.FIELDS['period']=dict(label='全市场目标周期（秒）',default=60,choices=[60,90])
    def page(self,n,opt):
        q=dict(pn=n,pz=100,po=1,np=1,fltt=2,invt=2,fid='f12',ut=opt['ut'],
               fs='m:90+t:2' if self.industry else 'm:1+t:2,m:0+t:6,m:0+t:80',
               fields='f12,f14,f3,f62,f66,f124' if self.industry else 'f12,f13,f14,f2,f3,f5,f6,f100,f124,f62,f66,f15,f16,f18')
        req=urllib.request.Request(opt['host']+opt['path']+'?'+urllib.parse.urlencode(q), headers=cfg['default_headers'])
        with urllib.request.build_opener(DirectOnly).open(req,timeout=opt['timeout']) as f:
            data=json.loads(f.read(500000))
        if str(data.get('rc'))!='0':raise ValueError('业务码异常')
        return data['data']['total'],data['data']['diff']
    def collect(self,request):
        result={}; page=1;total=None
        while total is None or len(result)<total:
            count,items=request(page)
            if type(count)!=int or not 0<count<=(2000 if self.industry else 6500) or (total!=None and total!=count):
                raise ValueError('总数异常')
            total=count
            if len(items)!=min(100,total-len(result)):raise ValueError('短页')
            for r in items:
                def number(key):return r.get(key) if valid(r.get(key)) else None
                code=r['f12']
                if not re.fullmatch(r'BK[0-9]+' if self.industry else r'[0-9]{6}',code):raise ValueError('代码异常')
                row=dict(code=code,name=str(r['f14']),at=number('f124'),main=number('f62'),change=number('f3'))
                key=code
                if self.industry:
                    row['large']=number('f66')
                else:
                    if str(r['f13']) not in ('0','1'):raise ValueError('市场号异常')
                    key=str(r['f13'])+'.'+code
                    vol,amt=number('f5'),number('f6')
                    row.update(limitCents=upper_cents(code,row['name'],number('f18')),key=key,sector=str(r.get('f100') or ''),price=number('f2'),large=number('f66'),high=number('f15'),low=number('f16'),
                               vwap=amt/(100*vol) if vol and amt and vol>0 and amt>0 else None)
                if key in result:raise ValueError('重复代码')
                result[key]=row
            page+=1
        return list(result.values())
