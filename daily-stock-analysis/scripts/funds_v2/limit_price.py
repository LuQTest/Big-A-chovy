"""Ordinary daily limits in cents for the current main board / ChiNext universe."""
from decimal import Decimal, ROUND_HALF_UP
from providers.clock import valid

def upper_cents(code, name, reference):
    if not valid(reference) or reference<=0 or not name or name.startswith(('N','C','退市')) or name.endswith('退'):
        return None
    if code.startswith(('300','301')):
        percent=120
    elif code.startswith(('600','601','603','605','000','001','002','003')):
        percent=110
    else:
        return None
    cents=Decimal(str(reference))*100
    if cents!=int(cents):
        return None
    return max(int(cents)+1,int((cents*percent/100).quantize(Decimal('1'),rounding=ROUND_HALF_UP)))

def at_limit(price, cents):
    return cents is not None and valid(price) and abs(price*100-cents)<0.0001
