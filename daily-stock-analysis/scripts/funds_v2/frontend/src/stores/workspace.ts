import { inBoard } from './boards';
import { defineStore } from 'pinia';
import { computed, ref, reactive, watch, shallowRef } from 'vue';
import { type Frame, type FocusBoard, post } from '../api';

export const defaults = {
  accent: '#2255c5',
  up: '#c52640',
  down: '#0e7a5a',
  density: 'normal',
  home: 'radar',
  mainBoard: true,
  chinext: true,
  industry: true,
  gap: true,
  kline: true,
  min: '0',
  max: '100',
};
const key = 'funds.p3.live.prefs';
export const usePrefs = defineStore('prefs', () => {
  const prefs = reactive({ ...defaults });
  try {
    Object.assign(prefs, JSON.parse(localStorage.getItem(key) || '{}'));
  } catch {}
  if (!prefs.mainBoard && !prefs.chinext) prefs.mainBoard = prefs.chinext = true;
  watch(
    prefs,
    (p) => {
      try {
        localStorage.setItem(key, JSON.stringify(p));
      } catch {}
      const css = document.documentElement.style;
      for (const k of ['accent', 'up', 'down'] as const) css.setProperty('--' + k, p[k]);
      document.body.className = 'density-' + p.density;
    },
    { immediate: true },
  );
  return { prefs };
});
export const useDesk = defineStore('desk', () => {
  const frame = shallowRef<Frame>(),
    note = ref('正在连接本机服务'),
    watchlist = ref<string[]>([]);
  const { prefs } = usePrefs();
  const boardChoice = computed<FocusBoard>(() =>
    prefs.mainBoard ? (prefs.chinext ? 'both' : 'main') : 'chinext',
  );
  let supported = false;
  let pending: FocusBoard | undefined;
  let syncing = false;
  watch(boardChoice, (choice) => {
    if (!syncing) pending = choice;
  }, { flush: 'sync' });
  function acceptBoard(remote: Frame['focusBoard'], sent?: FocusBoard) {
    supported = remote !== undefined;
    if (!supported) return;
    if (sent && sent === remote && pending === sent) pending = undefined;
    if (pending) return;
    if (!remote) {
      if (boardChoice.value !== 'both') pending = boardChoice.value;
      return;
    }
    syncing = true;
    prefs.mainBoard = remote !== 'chinext';
    prefs.chinext = remote !== 'main';
    syncing = false;
  }
  const boardSynced = computed(() => {
    const remote = frame.value?.focusBoard;
    return remote !== undefined && (remote ?? 'both') === boardChoice.value;
  });
  const boardLabel = computed(() =>
    prefs.mainBoard ? (prefs.chinext ? '主板及创业板' : '仅主板') : '仅创业板',
  );
  // Display only. Keep the original snapshot, watchlist and collector priorities intact.
  const stocks = computed(() => {
    const f = frame.value;
    if (!f) return [];
    return f.scope === 'watchlist' ? f.stocks : f.stocks.filter((s) => inBoard(s.code, prefs));
  }),
    visibleFocus = computed(() => frame.value?.focus.filter((code) => inBoard(code, prefs)) ?? []),
    sectors = computed(() => frame.value?.sectors ?? []);
  const active = (k: string) => frame.value?.enabled[k] ?? true;
  const price = reactive({ min: '0', max: '100' });
  const invalid = computed(() => +price.min < 0 || (price.max !== '' && +price.max < +price.min));
  const market = computed(() =>
    invalid.value
      ? []
      : stocks.value.filter(
          (s) => s.price != null && s.price >= +price.min && (!price.max || s.price <= +price.max),
        ),
  );
  const focus = computed(() =>
    invalid.value ? [] : stocks.value.filter((s) => frame.value?.focus.includes(s.code)),
  );
  const sector = reactive({
    members: false,
    period: 180,
    expanded: false,
    drill: '',
    search: '',
    scroll: 0,
  });
  const feedback = ref(''),
    busy = ref(false);
  let clearTimer: number;
  function notify(s: string) {
    feedback.value = s;
    clearTimeout(clearTimer);
    clearTimer = window.setTimeout(() => (feedback.value = ''), 3000);
  }
  let scope = '',
    tick: number,
    version = 0,
    inflight: AbortController | undefined,
    rangeTimer: number,
    rangeDirty = false,
    rangeWriting = false;
  const page = ref('');
  function schedule(ms: number) {
    clearTimeout(tick);
    tick = window.setTimeout(read, ms);
  }
  function changeScope(name: string) {
    page.value = name;
    const next =
      name === 'sectors'
        ? sector.members
          ? 'members'
          : 'sector'
        : ['focus', 'watchlist', 'radar', 'market'].includes(name)
          ? name
          : 'status';
    if (scope === next) return;
    scope = next;
    frame.value = undefined;
    note.value = '正在读取本机快照';
    read();
  }
  watch(
    () => sector.members,
    () => changeScope(page.value),
  );
  function applyRange([low, high]: Frame['limits']) {
    if (+price.min !== low) price.min = String(low);
    if ((price.max === '' ? null : +price.max) !== high) price.max = high == null ? '' : String(high);
  }
  async function read() {
    clearTimeout(tick);
    const seq = ++version;
    inflight?.abort();
    if (document.hidden || !scope) return;
    const ctl = (inflight = new AbortController());
    const timeout = window.setTimeout(() => ctl.abort(), 8000);
    try {
      const headers: Record<string, string> = {};
      const sent = supported ? pending : undefined;
      if (sent) headers['Content-Type'] = 'application/json';
      else if (frame.value) headers['If-None-Match'] = '"' + frame.value.revision + '"';
      const res = await fetch(sent ? '/api/workspace' : '/api/workspace?scope=' + scope, {
        method: sent ? 'POST' : 'GET',
        body: sent ? JSON.stringify({ scope, focusBoard: sent }) : undefined,
        cache: 'no-store',
        headers,
        signal: ctl.signal,
      });
      if (res.status === 304 || seq !== version) return;
      if (!res.ok) throw Error();
      const f: Frame = await res.json();
      if (seq !== version) return;
      if (
        f.kind !== 'live' ||
        scope !== f.scope ||
        !Array.isArray(f.stocks) ||
        !Array.isArray(f.sectors) ||
        !Array.isArray(f.watchlist) ||
        !f.revision
      )
        throw Error();
      if (!busy.value) watchlist.value = f.watchlist;
      if (!rangeDirty && !rangeWriting) applyRange(f.limits);
      note.value = f.note;
      acceptBoard(f.focusBoard, sent);
      frame.value = f;
    } catch {
      if (seq === version) {
        frame.value = undefined;
        note.value = '本机服务连接中断，等待重连';
      }
    } finally {
      clearTimeout(timeout);
      if (seq === version)
        schedule(
          frame.value?.active === false
            ? 10000
            : ['market', 'sector', 'members', 'status'].includes(scope)
              ? 8000
              : 3000,
        );
    }
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      ++version;
      inflight?.abort();
      clearTimeout(tick);
    } else {
      frame.value = undefined;
      read();
    }
  });
  function edit(low: string, high: string) {
    price.min = low;
    price.max = high;
    rangeDirty = true;
    clearTimeout(rangeTimer);
    if (!invalid.value) rangeTimer = window.setTimeout(saveRange, 350);
  }
  async function saveRange() {
    if (rangeWriting || !rangeDirty || invalid.value) return;
    rangeWriting = true;
    rangeDirty = false;
    try {
      await post('/api/focus-range', { low: +price.min, high: price.max === '' ? null : +price.max });
    } catch (e) {
      notify(String(e));
      if (!rangeDirty && frame.value) applyRange(frame.value.limits);
    } finally {
      rangeWriting = false;
      if (rangeDirty) saveRange();
      else read();
    }
  }
  async function toggle(code: string, add = false, clear = false) {
    if (busy.value) return false;
    const selected = !watchlist.value.includes(code);
    if (!clear && add && !selected) {
      notify('已在自选');
      return false;
    }
    busy.value = true;
    try {
      const response = await post('/api/funds-watchlist', clear ? { clear: true } : { code, selected });
      watchlist.value = response.codes;
      notify(clear ? '已清空自选' : selected ? '已加入自选，等待下一批' : '已移出自选');
      return true;
    } catch (e) {
      notify(String(e));
      return false;
    } finally {
      busy.value = false;
      read();
    }
  }
  return {
    changeScope,
    frame,
    note,
    price,
    edit,
    invalid,
    active,
    watchlist,
    selected: reactive<Record<string, string>>({}),
    sector,
    stocks,
    boardSynced,
    boardLabel,
    visibleFocus,
    sectors,
    market,
    focus,
    toggle,
    busy,
    feedback,
    notify,
    previous: ref('radar'),
    mode: ref('top'),
    search: ref(''),
    segments: ref(true),
    scroll: reactive<Record<string, number>>({}),
  };
});
