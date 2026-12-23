"""Snapshot-based lots. Never infer transaction counts from lots or active1."""
from providers.clock import valid, phase

def volume_windows(history):
    """Nearest TDX reception times, same session, contiguous monotonic totals."""
    latest = history[-1]
    end = latest[0]
    ref = {}
    previous = None
    for row in reversed(history):
        at, lots = row[0], row[5]
        if not valid(lots) or lots < 0 or phase(at) != phase(end) or not phase(end):
            break
        if previous and (not 0 < previous[0]-at <= 23 or previous[3] <= row[3] or previous[5] < lots):
            break
        previous = row
        span = end-at
        for target in (30,60,90):
            err = abs(span-target)
            if err <= 6 and (target not in ref or err < ref[target][0]):
                ref[target] = (err, span, latest[5]-lots)
        if span >= 96:
            break
    result = dict(lots30=None,lots60=None,span30=None,span60=None,ratio=None,baseSpan=None)
    for n in (30,60):
        if n in ref:
            _, result[f'span{n}'], result[f'lots{n}'] = ref[n]
    if 30 in ref and 90 in ref:
        _, recent, lots = ref[30]
        _, total, all_lots = ref[90]
        base = total-recent
        if abs(base-60)<=6:
            result['baseSpan'] = base
            if all_lots>lots:
                result['ratio'] = (lots/recent)/((all_lots-lots)/base)
    return result
