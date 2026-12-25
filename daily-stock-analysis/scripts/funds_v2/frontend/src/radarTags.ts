import type { Stock } from './api';

export const tagRules = {
  burst: ['跌停放量', '近60秒曾距跌停约1个百分点以内，现价仍在2个百分点内。30秒成交额≥1000万元，或≥300万元且达到前段3倍'],
  open: ['跌停打开', '近60秒内从跌停价升到跌停价上方，当前仍高于跌停价'],
  turn: ['资金反转', '近60秒曾靠近跌停。前30秒主力净流入不为正，近30秒主力和超大单增量均为正'],
  back: ['再次回封', '观察到跌停、打开、再回到跌停价，最近一次回到跌停在60秒内。价格快照不代表盘口封单'],
} as const;
export type Signal = keyof typeof tagRules;
export const keys = Object.keys(tagRules) as Signal[];
const num = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const cents = (v: number) => Math.round(v * 100);
function session(at: number) {
  const sec = (at + 28800) % 86400;
  return sec >= 34200 && sec < 41400 ? 1 : sec >= 46800 && sec < 53820 ? 2 : 0;
}
export function radarTags(s: Stock, now: number, funds: boolean): Signal[] {
  const result: Signal[] = [];
  const { price: p, changePct: change, priceAt: end } = s;
  if (!s.radarTracked || !num(p) || p <= 0 || !num(change) || change <= -100 ||
      !num(end) || now < end || now - end > 30 || !session(now) || session(end)!==session(now)) return result;
  // Use the unrounded quote change to reconstruct the previous close in integer cents.
  const limit = /^(600|601|603|605|000|001|002|003)/.test(s.code) ? 10 :
    /^(300|301)/.test(s.code) ? 20 : 0;
  if (!limit || /^(?:[NC]|S?\*?ST|退市)|退$/i.test(s.name.trim())) return result;
  const raw = 100 * p / (1 + change / 100);
  const prev = Math.round(raw);
  if (prev <= 1 || Math.abs(raw-prev)>0.0001) return result;
  const floor = Math.min(prev-1, Math.floor((prev*(100-limit)+50)/100));
  const q = s.history;
  if (!q.length || q[q.length-1].at !== end || q[q.length-1].price !== p) return result;
  let touched = false, near = false, opened = 0, resealed = 0, last = 0;
  for (const x of q) {
    if (!num(x.at) || !num(x.price) || x.price<=0 || x.at>end || session(x.at)!==session(end) ||
        (last && (x.at<=last || x.at-last>30))) {
      touched = near = false;
      opened = resealed = last = 0;
    }
    if (!num(x.at) || !num(x.price) || x.price<=0 || x.at>end || session(x.at)!==session(end)) continue;
    const px = cents(x.price);
    if (px < floor) return [];
    if (now-x.at<=60 && (px-floor)*100<=prev) near=true;
    if (px===floor) {
      if (opened) resealed=x.at;
      touched=true;
      opened=0;
    } else if (touched && !opened) {
      opened=x.at;
      resealed=0;
    }
    last=x.at;
  }
  if (resealed && now-resealed<=60) result.push('back');
  if (opened && now-opened<=60) result.push('open');
  const [a,b]=s.radarAmount;
  if (near && (cents(p)-floor)*100<=prev*2 && num(a) &&
      (a>=10000000 || (a>=3000000 && num(b) && b>=a && a>=3*(b-a)))) result.push('burst');
  const [m,l,m60]=s.radarFlow;
  if (funds && near && num(s.sourceAt) && session(s.sourceAt)===session(now) &&
      now>=s.sourceAt && now-s.sourceAt<=30 && num(m) && num(l) && num(m60) &&
      m>0 && l>0 && m60-m<=0) result.push('turn');
  return result;
}
