<script setup lang="ts">
import { tagRules, keys, radarTags, type Signal } from '../radarTags';
import { inject, type Ref, ref, computed, nextTick } from 'vue';
import { useRoute } from 'vue-router';
import { NButton, NInput, NPopover, NPopconfirm, NSwitch } from 'naive-ui';
import { ArrowLeft } from 'lucide-vue-next';
import { useDesk } from '../stores/workspace';
import { type Board, type Stock } from '../api';
import StockDetail from '../components/StockDetail.vue';
import SectorDetail from '../components/SectorDetail.vue';
import RankingTable from '../components/RankingTable.vue';
const d = useDesk(),
  v = d.sector,
  page = String(useRoute().name);
const board = page === 'sectors',
  radar = page === 'radar',
  focus = page === 'focus',
  market = page === 'market',
  wl = page === 'watchlist';
const title: Record<string, string> = {
  sectors: '板块资金',
  radar: '资金雷达',
  market: '全市场资金',
  focus: '重点跟踪',
  watchlist: '我的自选',
};
const code = ref(''),
  detail = ref<HTMLElement>();
const modes: Record<string, string> = {
  top: '成交额异动',
  near: '均价附近',
  both: '双流入',
  reversal: '预警与证伪',
  all: '持续跟踪',
};
const order = ref(board ? 0 : radar ? -2 : 180),
  dir = ref(-1);
const missing = computed(() => !market && !board && !d.active('eastmoney'));
const enabled = computed(
  () =>
    d.active(board ? 'sectors' : market ? 'marketlist' : 'eltdx') && (!focus || d.active('marketlist')),
);
const period = computed(() => d.frame?.marketPeriod ?? 60);
const kpis = computed(() => {
  const x = d.frame?.stats;
  return [
    x?.count ? x.count + ' / ' + x.valid : '—',
    x?.duration ? x.duration + ' 秒' : '—',
    x?.radarRequested ? x.radarMatched + ' / ' + x.radarRequested : '—',
    x?.baselines ?? '—',
  ];
});
const now = inject<Ref<number>>('deskClock')!;
const signal = ref<Signal | ''>('');
const groups = computed<Record<string, Stock[]>>(() => {
  const all = radar && d.active('eltdx') ? d.stocks.filter((s) => s.radarTracked).map(s=>({
    ...s, radarSignals: radarTags(s, now.value, !missing.value)
  })) : [];
  return {
    ...Object.fromEntries(keys.map(key=>[key,all.filter(s=>s.radarSignals.includes(key))])),
    top: all.filter((s) => s.radarTop),
    near: all.filter((s) => s.radarNear),
    both: all.filter((s) => !missing.value && (s.radarFlow[0] ?? 0) > 0 && (s.radarFlow[1] ?? 0) > 0),
    reversal: all.filter((s) => !missing.value && s.inflowCheck?.warningAt),
    all,
  };
});
const emptyMessage = computed(() => {
  if (!radar || d.note !== '采集中') return d.note || '等待可用行情或调整筛选条件';
  if (groups.value.all.length) return '当前分组暂无匹配，可切换到「持续跟踪」';
  if (d.frame?.stocks.some((s) => s.radarTracked)) return '雷达候选不在当前交易板范围内';
  return '等待雷达候选，东财请求可能仅包含自选或重点跟踪';
});
function metric(s: Stock | Board) {
  const k = order.value;
  if ('change' in s) return k === -1 ? s.change : k === 0 ? s.main : s.windows[k]?.net;
  if (k === -1) return radar ? s.move30 : s.changePct;
  if (k === 30 && radar) return missing.value ? null : s.radarFlow[0];
  if (k === -7) return s.openPct;
  if (k === -4) return s.volume?.ratio;
  if (k === -5) return s.volume?.lots30;
  if (k === -6) return s.volume?.lots60;
  if (k === -2) return s.radarAmount[0];
  if (missing.value) return null;
  if (k === -3) return s.radarFlow[1];
  return s.windows[k]?.net;
}
const rows = computed(() => {
  const list: (Stock | Board)[] =
    !wl && !enabled.value
      ? []
      : board
        ? d.sectors.filter((s) => (s.code + s.name).includes(v.search.trim().toUpperCase()))
        : radar
          ? groups.value[signal.value || d.mode]
          : market
            ? d.market.filter((s) => (s.code + s.name).includes(d.search.trim()))
            : focus
              ? d.focus
              : d.stocks.filter((s) => d.watchlist.includes(s.code));
  return [...list].sort((a, b) => {
    const x = metric(a),
      y = metric(b);
    return (
      (x == null ? (y == null ? 0 : 1) : y == null ? -1 : (x - y) * dir.value) ||
      a.code.localeCompare(b.code)
    );
  });
});
const current = computed(
  () =>
    (market ? rows.value.slice(0, 50) : rows.value).find((s) => s.code === d.selected[page]) ??
    rows.value[0],
);
const drill = computed(() =>
  board && v.members && d.active('marketlist') && current.value
    ? d.stocks.find((s) => s.code === v.drill && s.sector === current.value.name)
    : undefined,
);
function choose(id: string) {
  d.selected[page] = id;
  v.drill = '';
  v.expanded = false;
  detail.value?.scrollTo(0, 0);
}
async function openMember(id: string) {
  if (id) v.scroll = detail.value!.scrollTop;
  v.drill = id;
  await nextTick();
  detail.value?.scrollTo(0, id ? 0 : v.scroll);
}
function changeSort(k: number) {
  dir.value = k === order.value ? -dir.value : -1;
  order.value = k;
}
function preset(n: string) {
  d.edit('0', n);
}
</script>
<template>
  <div class="split-workspace" :class="{ 'volume-layout': radar || focus || wl }">
    <section class="panel list-panel">
      <div class="panel-head">
        <div>
          <div class="panel-title-row">
            <h2 class="panel-title">{{ title[page] }}</h2>
            <span class="tag tag-accent">{{
              board
                ? '东财多级行业'
                : market
                  ? d.boardLabel
                  : wl
                    ? d.watchlist.length + ' / 15 只'
                    : focus
                      ? '3 分钟主力前 8'
                      : signal ? tagRules[signal][0] : modes[d.mode]
            }}</span>
          </div>
          <p class="panel-sub">
            {{
              board
                ? '多级行业不可加总 · 90 秒目标'
                : market
                  ? '主力净流入变化 · ' + period + ' 秒目标'
                  : focus
                    ? '排除涨停后取前 8 · ' + period + ' 秒重选 · 15 秒跟踪'
                    : wl
                      ? '独立名单 · 15 秒目标 · 自选优先'
                      : '通达信沪深北 · 15 秒目标 · 金额单位为万元'
            }}
            <span v-if="radar || focus"> · {{ d.boardLabel }}</span>
            <span v-if="board && v.members"> · 同业个股 · {{ d.boardLabel }}</span>
          </p>
        </div>
        <div v-if="radar" class="segmented" style="flex-wrap: wrap">
          <button
            v-for="(name, k) in modes"
            :data-radar-view="k"
            :class="{ active: !signal && k === d.mode }"
            @click="
              () => {
                signal = '';
                d.mode = k;
                order = k === 'both' ? 30 : -2;
                dir = -1;
              }
            "
          >
            {{ name }} {{ groups[k].length }}
          </button>
        </div>
        <template v-if="focus"
          ><n-popover trigger="click" style="max-width: 320px"
            ><template #trigger
              ><n-button size="small" id="btn-focus-rules">筛选规则</n-button></template
            >
            主板、创业板按昨收和所属板块推算涨停价，精确到分。新股等特殊情形或昨收缺失时不推断。触及涨停从重点移出，开板后下一轮重选。价格区间内，3 分钟主力净增量为正，按增量降序取前
            8，同额按代码升序。缺基准不补位。按所选交易板筛选后排名，符合条件不足 8 只时按实际数量显示。持仓与观察池不占名额，自选独立。约 {{ period }} 秒重选，15
            秒跟踪。短窗需积累。3、5
            分钟缺快轨历史时，以慢轨历史值为起点、当前快轨值为终点，仅用于展示。</n-popover
          >
          <span class="tag"
            >已入批 {{ d.frame?.requested.filter((c) => d.visibleFocus.includes(c)).length ?? 0 }} /
            {{ d.visibleFocus.length }}</span
          ></template
        >
      </div>
      <div v-if="focus && !d.boardSynced" class="panel-sub" role="status">
        {{ d.frame && d.frame.focusBoard === undefined
          ? '当前服务尚未加载交易板重选功能，暂时只过滤显示。'
          : '等待交易板范围同步，当前名单尚未重选。' }}
      </div>
      <div class="kpi-strip" v-if="radar">
        <div class="kpi-box" v-for="(n, i) in kpis">
          <small>{{ ['扫描 / 有效数', '本轮耗时', '雷达东财确认', '30 秒基准数'][i] }}</small><strong>{{
            enabled ? n : '—'
          }}</strong>
        </div>
      </div>
      <div v-if="radar" class="limit-filters" role="group" aria-label="跌停异动筛选">
        <span title="从当前交易板的全部雷达跟踪股中单独筛选，按普通交易板估算跌停价。打开和回封仅依据价格快照。">跌停异动</span>
        <button v-for="key in keys" :key="key" :data-signal="key" :aria-pressed="signal===key"
          :title="tagRules[key][1]" @click="signal = signal === key ? '' : key">
          {{tagRules[key][0]}} <b>{{groups[key].length}}</b>
        </button>
        <button v-if="signal" class="reset-signal" @click="signal=''">清除筛选</button>
        <small v-else>全部跟踪股 · 按快照估算</small>
      </div>
      <div v-if="market || focus" class="toolbar">
        <div class="price-filter">
          现价（元）<input
            type="number"
            min="0"
            step="any"
            :id="market ? 'mk-min' : 'fc-min'"
            aria-label="最低价"
            :value="d.price.min"
            @input="d.edit(($event.target as HTMLInputElement).value, d.price.max)"
          />
          –
          <input
            type="number"
            min="0"
            step="any"
            :id="market ? 'mk-max' : 'fc-max'"
            aria-label="最高价"
            :value="d.price.max"
            @input="d.edit(d.price.min, ($event.target as HTMLInputElement).value)"
            placeholder="不限"
          />
          <button
            v-for="n in ['', '20', '30', '50', '100']"
            class="btn btn-sm btn-chip"
            :class="{ active: d.price.max === n && +d.price.min === 0 }"
            @click="preset(n)"
          >
            {{ n ? '≤' + n : '不限' }}
          </button>
        </div>
        <n-input
          v-if="market"
          size="small"
          clearable
          style="width: 170px"
          placeholder="代码或名称"
          v-model:value="d.search"
        />
        <span v-if="d.invalid" class="val-up">请检查价格范围</span>
      </div>
      <div class="toolbar" v-if="board">
        <label
          ><n-switch id="sector-load-members" v-model:value="v.members" size="small" />
          显示同业个股（共享全市场快照）</label
        ><n-input
          size="small"
          style="width: 190px"
          placeholder="板块或 BK 代码"
          clearable
          v-model:value="v.search"
        />
      </div>
      <form
        v-if="wl"
        class="toolbar"
        @submit.prevent="
          () => {
            d.toggle(code, true).then((ok) => {
              if (ok) code = '';
            });
          }
        "
      >
        <input
          id="wl-input"
          v-model.trim="code"
          placeholder="六位代码，如 600101"
          maxlength="6"
          required
          pattern="[0-9]{6}"
        />
        <n-button size="small" type="primary" attr-type="submit">加入</n-button>
        <n-popconfirm :disabled="!d.watchlist.length" @positive-click="d.toggle('', false, true)"
          ><template #trigger
            ><n-button size="small" id="wl-clear" :disabled="!d.watchlist.length"
              >清空自选</n-button
            ></template
          >确定清空自选吗？</n-popconfirm
        >
      </form>
      <div class="inline-notice" v-if="!enabled || missing">
        {{ !enabled ? '当前行情不可用，请检查数据源。' : '东财资金不可用，仅展示行情。' }}
      </div>
      <RankingTable
        :rows="market ? rows.slice(0, 50) : rows"
        :page="page"
        :current="current?.code"
        :missing="missing"
        :order="order"
        :dir="dir"
        @select="choose"
        @order="changeSort"
      />
      <footer class="panel-footer">
        <span
          >显示 {{ market ? Math.min(50, rows.length) + ' / ' + rows.length : rows.length }}
          {{ board ? '个行业' : '只' }} · 盘中行情</span
        ><span>— 表示缺少有效数据</span>
      </footer>
    </section>
    <section class="panel detail-panel" ref="detail">
      <template v-if="drill"
        ><n-button
          size="small"
          style="align-self: flex-start"
          id="btn-sector-back"
          @click="openMember('')"
          ><ArrowLeft :size="14" />返回 {{ current.name }}</n-button
        ><StockDetail :s="drill" :missing="false" :radar="false"
      /></template>
      <div class="empty-state" v-else-if="!current">{{ signal && enabled && d.note === '采集中' ? '当前跟踪股中暂无「'+tagRules[signal][0]+'」' : emptyMessage }}</div>
      <SectorDetail v-else-if="'main' in current" :b="current" @drill="openMember" />
      <div class="empty-state" v-else-if="current.price == null">
        {{ current.name }} · {{ current.observation }}
      </div>
      <StockDetail v-else :s="current" :radar="radar" :missing="missing" />
    </section>
  </div>
</template>
