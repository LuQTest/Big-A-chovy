import math
from datetime import datetime,timezone,timedelta
BJ = timezone(timedelta(hours=8))
def phase(t):
    dt = datetime.fromtimestamp(t,BJ)
    hm = dt.hour*100+dt.minute
    if dt.weekday()<5:
        if 930<=hm<1130: return (dt.date(),'am')
        if 1300<=hm<1457: return (dt.date(),'pm')

def valid(v):
    return type(v) in (int,float) and math.isfinite(v)

