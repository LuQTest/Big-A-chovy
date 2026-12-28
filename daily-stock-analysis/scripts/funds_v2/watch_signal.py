"""Read-only label derived from the current quote and existing fast observations."""
from providers.clock import valid,phase

def focus_pair(history,at):
    if not history or history[-1]['at']!=at:return None,None
    out=[]
    for field in ('main','large'):
        ref=min((r for r in history if valid(r[field]) and phase(r['at'])==phase(at)),
                key=lambda r:abs(at-r['at']-30),default=None)
        end=history[-1][field]
        out.append(end-ref[field] if valid(end) and ref and abs(at-ref['at']-30)<=6 else None)
    return out

def next_streak(prior,at,pair,now):
    if not valid(at) or not 0<=now-at<=30 or not phase(now) or phase(at)!=phase(now):return None
    if len(pair)!=2 or not all(valid(x) and x>0 for x in pair):return None
    if prior and phase(prior[0])==phase(at):
        elapsed=at-prior[0]
        if elapsed<0:return None
        if elapsed==0:return prior
        if elapsed<=30:return at,prior[1]+1
    return at,1

def qualifies(streak,opening,gap,now):
    return bool(streak and streak[1]>=2 and phase(now) and phase(streak[0])==phase(now)
        and 0<=now-streak[0]<=30 and valid(opening) and -1<round(opening,7)<1
        and valid(gap) and -1<=round(gap,7)<=0)
