export { legacyTabs, glossary } from './legacy';

export type Point = {
  at: number;
  price: number | null;
  vwap: number | null;
  fundAt?: number;
  span: number | null;
  net: number | null;
  largeNet: number | null;
};
export type Flow = { net: number; span_seconds: number; baseline_source?: string; asOf?: number };
interface Asset {
  code: string;
  name: string;
  windows: Record<number, Flow | null>;
}
export interface Stock extends Asset {
  selection3m?: Flow & { asOf: number };
  market: string;
  sector: string;
  price: number | null;
  changePct: number | null;
  openPct?: number | null;
  priorityWatch?: boolean;
  gapPct: number | null;
  vwap: number | null;
  dayHigh: number | null;
  dayLow: number | null;
  receivedAt: number | null;
  quoteSource?: "marketlist" | "priceOnly";
  priceOrigin?: "marketlist" | "eltdx";
  priceAt?: number | null;
  sourceAt: number | null;
  observation: string;
  inflowCheck?: {
    startedAt: number;
    at: number;
    warningAt?: number;
    failedAt?: number;
    evidence?: [number, number];
  } | null;
  mainYuan: number | null;
  largeYuan: number | null;
  radarFlow: (number | null)[];
  radarAmount: (number | null)[];
  radarTop?: boolean;
  radarNear?: boolean;
  radarTracked?: boolean;
  radarSignals?: import('../radarTags').Signal[];
  volume?: {
    receivedAt?: number;
    lots30: number | null;
    lots60: number | null;
    span30: number | null;
    span60: number | null;
    baseSpan: number | null;
    ratio: number | null;
  } | null;
  move30: number | null;
  history: Point[];
  dailyK: { date: string; open: number; close: number; low: number; high: number; vol: number }[];
}
export interface Board extends Asset {
  main: number | null;
  large: number | null;
  change: number | null;
  at: number;
  points: [number, number | null][];
}

export type FocusBoard = 'main' | 'chinext' | 'both';
export type Frame = {
  marketPeriod?: number;
  focusBoard?: FocusBoard | null;
  kind: 'live';
  scope: string;
  revision: string;
  active: boolean;
  enabled: Record<string, boolean>;
  note: string;
  watchlist: string[];
  focus: string[];
  requested: string[];
  limits: [number, number | null];
  stocks: Stock[];
  sectors: Board[];
  stats: Partial<Record<'count' | 'valid' | 'duration' | 'matched' | 'requested' | 'baselines' | 'radarMatched' | 'radarRequested', number>>;
};
export const lots = (n?: number | null) => n == null ? '—' : n.toLocaleString('zh-CN');
export const multiple = (n?: number | null) => n == null ? '—' : n > 0 && n < 0.01 ? '<0.01×' : n.toFixed(2) + '×';
export const fixed = (v: number | null) => (v == null ? '—' : v.toFixed(2));
export async function post(path: string, body: unknown) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(5000),
  });
  const result = await r.json();
  if (!r.ok) throw Error(result.error || '保存失败');
  return result;
}
export const money = (v?: number | null, yi = false) =>
  v == null
    ? '—'
    : (v > 0 ? '+' : '') +
      (v / (yi ? 1e8 : 1e4)).toLocaleString('zh-CN', {
        minimumFractionDigits: yi ? 2 : 1,
        maximumFractionDigits: yi ? 2 : 1,
      });
export const amount = (v?: number | null) =>
  v == null ? '—' : Math.abs(v) >= 1e8 ? money(v, true) + '亿' : money(v) + '万';
export const tone = (v?: number | null) =>
  v == null ? 'val-miss' : v > 0 ? 'val-up' : v < 0 ? 'val-down' : 'val-zero';
export const pct = (v: number | null) => (v == null ? '—' : (v > 0 ? '+' : '') + v.toFixed(2) + '%');
const formatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
});
export const clock = (sec?: number | null) => (!sec ? '—' : formatter.format(sec * 1000));
