<script setup lang="ts">
import { NDataTable, type DataTableColumns } from 'naive-ui';
import { h, computed, onMounted, onBeforeUnmount, ref } from 'vue';
import { ArrowDown, ArrowUp } from 'lucide-vue-next';
import StockActions from './StockActions.vue';
import { type Board, type Stock, lots, multiple, amount, pct, money, tone, clock } from '../api';
import { usePrefs, useDesk } from '../stores/workspace';
import { tagRules } from '../radarTags';
type Row = Stock | Board;
const p = defineProps<{
  page: string;
  rows: Row[];
  current?: string;
  missing: boolean;
  order: number;
  dir: number;
}>();
const emit = defineEmits<{ select: [string]; order: [number] }>();
const d = useDesk(),
  { prefs } = usePrefs();
const table = ref<InstanceType<typeof NDataTable>>();
onMounted(() => table.value?.scrollTo({ top: d.scroll[p.page] || 0 }));
function remember(e: Event) {
  d.scroll[p.page] = (e.target as HTMLElement).scrollTop;
}
function rowProps(r: Row) {
  return {
    tabindex: 0,
    [p.page === 'sectors' ? 'data-sector-code' : 'data-row-code']: r.code,
    class: [r.code === p.current ? 'chosen' : '', 'radarSignals' in r && r.radarSignals?.length ? 'signal-row' : ''].join(' '),
    onClick: () => emit('select', r.code),
    onKeydown: (e: KeyboardEvent) => {
      if (e.target === e.currentTarget && e.key === 'Enter') emit('select', r.code);
    },
  };
}
function header(label: string, k: number) {
  return () =>
    h('button', { class: ['sorter', p.order === k ? 'sorted' : ''], onClick: () => emit('order', k) }, [
      label,
      p.order === k ? h(p.dir < 0 ? ArrowDown : ArrowUp, { size: 12 }) : null,
    ]);
}
const compact = ref(false), showLots = ref(false);
let observer: ResizeObserver;
onMounted(() => {
  observer = new ResizeObserver(([entry]) => {
    compact.value = entry.contentRect.width < 860;
    showLots.value = entry.contentRect.width >= 1020;
  });
  observer.observe(table.value!.$el);
});
onBeforeUnmount(() => observer?.disconnect());
function status(r: Row) {
  const radar = p.page === 'radar';

  const s = r as Stock,
    [m, l] = s.radarFlow;
  if (radar && !p.missing && s.inflowCheck?.warningAt) {
    const failed = !!s.inflowCheck.failedAt;
    return h('span', { class: failed ? 'tag tag-down' : 'tag tag-warn' }, failed ? '已证伪' : '反转预警');
  }
  const text =
    s.quoteSource === 'priceOnly' ? '仅价格 · 等资金' : s.price == null
      ? s.observation
      : p.missing
        ? '东财未确认'
        : radar
          ? m == null || l == null
            ? '缺基准'
            : m > 0 && l > 0
              ? '双流入'
              : m < 0 && l < 0
                ? '双流出'
                : '仅观察'
          : s.observation;
  if (s.priorityWatch && !p.missing && (radar || p.page === 'focus'))
    return h('span', {
      class: 'tag tag-warn priority-watch',
      title: '开盘涨幅在 ±1% 内（不含边界），现价在均价下方 1% 内或等于均价，连续至少两次双流入。原状态：' + text,
    }, '重点观察');
  return h(
    'span',
    { class: ['tag', text === '双流入' ? 'tag-up' : text === '双流出' ? 'tag-down' : 'tag-plain'] },
    text,
  );
}
const columns = computed<DataTableColumns<Row>>(() => {
  const board = p.page === 'sectors',
    radar = p.page === 'radar',
    market = p.page === 'market';
  function flow(k: number, label: string, read: (r: Row) => number | null | undefined) {
    const max = Math.max(1, ...p.rows.map((r) => Math.abs(read(r) ?? 0)));
    return {
      key: k,
      title: header(label, k),
      align: 'right' as const,
      render: (r: Row) => {
        const selected = (r as Stock).selection3m;
        if (k === 180 && selected && !p.missing && !r.windows[k]) {
          return h('div', { class: 'flow-cell', title: '入选时的历史增量，未参与实时排序' }, [
            money(selected.net), h('small', '入选 ' + clock(selected.asOf)),
          ]);
        }
        const v = read(r),
          w = r.windows[k],
          slow = w?.baseline_source === 'slow';
        return h(
          'div',
          { class: ['flow-cell', tone(v)], title: w ? '实际 ' + w.span_seconds + ' 秒' : '' },
          [
            board ? amount(v) : money(v),
            v ? h('i', { style: { width: (Math.abs(v) * 100) / max + '%' } }) : null,
            w?.asOf ? h('small', '截至 ' + clock(w.asOf)) :
              slow ? h('small', '慢轨基准 · ' + w.span_seconds + ' 秒') :
              w?.baseline_source === 'fast' ? h('small', '快轨基准 · ' + w.span_seconds + ' 秒') : null,
          ],
        );
      },
    };
  }
  const cols: DataTableColumns<Row> = [
    {
      key: 'name',
      title: board ? '行业板块' : '股票',
      width: board ? 116 : compact.value ? 146 : 166,
      render: (r) =>
        h('div', { class: 'stock-cell' }, [
          'price' in r ? h(StockActions, { s: r }) : null,
          h('div', { class: 'stock-meta' }, [
            h('strong', { class: 'stock-name' }, r.name),
            h(
              'small',
              { class: 'stock-sub' },
              r.code + ('sector' in r && prefs.industry ? ' · ' + r.sector : ''),
            ),
            radar && 'radarSignals' in r && r.radarSignals?.length
              ? h('div',{class:'limit-badges'},r.radarSignals.map(k=>h('span',{'data-signal':k,title:tagRules[k][1]},tagRules[k][0]))) : null,
            compact.value && !board ? status(r) : null,
          ]),
        ]),
    },
  ];
  if (!board)
    cols.push({
      key: 'price',
      title: radar ? '现价 / 涨跌' : '现价',
      align: 'right',
      width: radar ? 82 : compact.value ? 49 : 66,
      render: (r) => {
        const stock = r as Stock;
        return h('div', [
          stock.price?.toFixed(2) ?? '—',
          stock.quoteSource === 'priceOnly' ? h('small', {
            style: 'display:block;font-size:11px;color:#925310;line-height:14px',
            title: stock.priceOrigin === 'marketlist' ? '慢轨行情来源时间（北京）' : '通达信行情接收时间（北京）'
          }, clock(stock.priceAt)) : null,
          radar ? h('div', { class: tone(stock.changePct) }, pct(stock.changePct)) : null,
        ]);
      },
    });
  if (radar || p.page === 'focus') {
    cols.push({
      key: -7, title: header('开盘涨幅', -7), width: 88, align: 'right',
      render: (r) => {
        const value = (r as Stock).openPct;
        if (value == null) return h('span', { class: 'val-miss', title: '暂无开盘价或昨收价' }, '—');
        const label = value > 0 ? '高开' : value < 0 ? '低开' : '平开';
        return h('div', { class: tone(value), title: '今日开盘价相对昨收价的涨跌幅' }, [
          pct(value), h('small', { style: 'display:block;font-size:11px;line-height:15px;color:inherit' }, label),
        ]);
      },
    });
  }
  cols.push({
    key: 'pct',
    title: header(radar ? '30秒涨跌' : '涨跌幅', -1),
    align: 'right',
    width: compact.value ? 59 : 73,
    render: (r) => {
      const n = 'change' in r ? r.change : radar ? r.move30 : r.changePct;
      return h('span', { class: tone(n) }, pct(n));
    },
  });
  if (board) {
    for (const [k, label] of [
      [180, '3 分钟'],
      [300, '5 分钟'],
      [1800, '30 分钟'],
      [3600, '1 小时'],
      [0, '当天'],
    ] as const)
      cols.push(flow(k, label, (r) => (k ? r.windows[k]?.net : (r as Board).main)));
    return cols;
  }
  if (radar) {
    cols.push(
      flow(-2, '30 秒成交额', (r) => (r as Stock).radarAmount[0]),
      flow(30, '30 秒主力', (r) => (p.missing ? null : (r as Stock).radarFlow[0])),
      flow(-3, '30 秒超大单', (r) => (p.missing ? null : (r as Stock).radarFlow[1])),
    );
  } else {
    const periods = market ? [180, 300] : [30, 60, 180, 300];
    cols.push({
      title: '主力资金净增量 · 万元',
      key: 'flows',
      align: 'center',
      children: periods.map((k) =>
        flow(k, k === 30 ? '约30秒' : k / 60 + '分钟', (r) => (p.missing ? null : r.windows[k]?.net)),
      ),
    });
  }
  if (!market) {
    if (showLots.value) {
      for (const [n, key] of [[30, -5], [60, -6]] as const) {
        cols.push({
          key, title: header(n === 30 ? '30秒量·手' : '1分钟量·手', key),
          width: 86, align: 'right',
          render: (r) => {
            const v = (r as Stock).volume, span = v?.[n === 30 ? 'span30' : 'span60'];
            return h('span', { title: span ? '实际 ' + span.toFixed(1) + ' 秒' : '等待有效成交量' },
              lots(v?.[n === 30 ? 'lots30' : 'lots60']));
          },
        });
      }
    }
    cols.push({
      key: -4, title: header('放量倍数', -4), width: 80, align: 'right',
      render: (r) => h('span', { title: '近 30 秒每秒成交手数 ÷ 此前 60 秒每秒成交手数' },
        multiple((r as Stock).volume?.ratio)),
    });
  }
  if (prefs.gap)
    cols.push({
      key: 'gap',
      title: '距均价',
      align: 'right',
      width: compact.value ? 59 : 71,
      render: (r) => h('span', { class: tone((r as Stock).gapPct) }, pct((r as Stock).gapPct)),
    });
  if (!compact.value)
    cols.push({ key: 'status', title: '观察状态', align: 'center', width: 110, render: status });
  return cols;
});
</script>
<template>
  <n-data-table
    ref="table"
    class="ranking"
    :data="rows"
    :row-key="(r: Row) => r.code"
    :columns="columns"
    :row-props="rowProps"
    :bordered="false"
    :virtual-scroll="page === 'sectors'"
    flex-height
    size="small"
    @scroll="remember"
  >
    <template #empty>当前没有符合条件的数据</template></n-data-table
  >
</template>
