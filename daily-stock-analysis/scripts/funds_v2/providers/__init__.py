"""Explicit local plugins only. No dynamic imports from user requests."""
import json, os, re, tempfile, threading, time
from pathlib import Path
from copy import deepcopy
from . import tdx, eastmoney

from .lists import Lists
REGISTRY={p.ROLE:p for p in (tdx,eastmoney,Lists(True),Lists(False))}
def defaults():
    return {p.ID:{k:f['default'] for k,f in p.FIELDS.items()} for p in REGISTRY.values()}

def validate(values):
    if type(values)!=dict or values.keys()!=defaults().keys():raise ValueError('插件清单不匹配')
    for p in REGISTRY.values():
        options=values[p.ID]
        if type(options)!=dict or options.keys()!=p.FIELDS.keys():raise ValueError(p.TITLE+' 配置不完整')
        for key,field in p.FIELDS.items():
            v=options[key]
            if (type(v)!=type(field['default']) or
                ('choices' in field and v not in field['choices']) or
                ('pattern' in field and (len(v)>180 or not re.fullmatch(field['pattern'],v)))):
                raise ValueError(field['label']+' 无效')
    return values

def write(path,obj):
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f:
            json.dump(obj,f,ensure_ascii=False,indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)

class Manager:
    def __init__(self,root):
        self.path=Path(root)/'sources.json'
        self.lock=threading.RLock()
        self.rev=0
        self.data=defaults()
        self.warning=''
        self.applied=None
        self.health={}
        self.until=0
        self.last=0
        if self.path.exists():
            try:
                obj=json.loads(self.path.read_text())
                self.rev=int(obj['revision'])
                self.until=float(obj['until'])
                self.last=float(obj.get('last',0))
                # Older saved profiles predate the market period field.
                values=obj['values']
                if isinstance(values,dict) and isinstance(values.get('marketlist'),dict):
                    values['marketlist'].setdefault('period',60)
                self.data=validate(values)
            except (ValueError,TypeError,KeyError,OverflowError):
                self.warning='配置损坏，已暂停。请重新核对并保存。'
                self.data=defaults()
                for v in self.data.values():v['enabled']=False
    def store(self,data,rev):
        write(self.path,dict(values=data,revision=rev,until=self.until,last=self.last))
    def save(self,data,revision):
        with self.lock:
            if type(revision)!=int or revision!=self.rev:raise ValueError('配置已更新，请重新载入')
            data=deepcopy(validate(data))
            if self.data!=data or self.warning:
                self.store(data,self.rev+1)
                self.data=data
                self.rev+=1
                self.warning=''
    def cooldown(self,seconds):
        with self.lock:
            self.until=max(self.until,time.time()+seconds)
            self.store(self.data,self.rev)
    def begin(self):
        with self.lock:
            self.applied=self.rev
            return deepcopy(self.data)
    def record(self,p,msg,ms=None,ok=False):
        with self.lock:
            self.health[p.ID]=dict(message=msg,ms=ms,ok=ok,at=time.time(),revision=self.applied)
    def view(self):
        with self.lock:
            return dict(revision=self.rev,applied=self.applied,warning=self.warning,until=self.until,
                        values=deepcopy(self.data),health=deepcopy(self.health),
                        plugins=[dict(id=p.ID,title=p.TITLE,role=p.ROLE,note=p.NOTE,fields=p.FIELDS)
                                 for p in REGISTRY.values()])
