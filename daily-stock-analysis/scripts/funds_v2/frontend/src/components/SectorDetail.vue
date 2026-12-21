<script setup lang="ts">
import { computed } from 'vue';
import { NSelect, NButton } from 'naive-ui';
import { type Board, type Stock, amount, tone, clock, pct } from '../api';
import { useDesk } from '../stores/workspace';
import SectorFlowChart from '../charts/SectorFlowChart.vue';
import StockActions from './StockActions.vue';
const p = defineProps<{ b: Board }>();
const emit = defineEmits<{ drill: [code: string] }>();
const d = useDesk(),
  v = d.sector;
const options = [180, 300, 1800, 3600, 0].map((value, i) => ({
  value,
  label: ['3 分钟', '5 分钟', '30 分钟', '1 小时', '当天累计'][i],
}));
const changes = computed(() => {
  const pts = p.b.points;
  return pts
    .map(([at, n], i) => {
      const prev = pts[i - 1],
        start = pts[0][1];
      return {
        at,
        n,
        span: prev ? at - prev[0] : null,
        delta: n != null && prev?.[1] != null ? n - prev[1] : null,
        total: i && n != null && start != null ? n - start : null,
      };
    })
    .reverse();
});
const value = (s: Stock) => (v.period ? (s.windows[v.period]?.net ?? null) : s.mainYuan);
const members = computed(() =>
  d.sectors.filter((b) => b.name === p.b.name).length !== 1
    ? []
    : d.stocks
        .filter(
          (s) => s.sector === p.b.name && s.sourceAt != null && Math.abs(s.sourceAt - p.b.at) <= 90,
        )
        .sort(
          (a, b) => (value(b) ?? -Infinity) - (value(a) ?? -Infinity) || a.code.localeCompare(b.code),
        ),
);
const available = computed(() => members.value.map(value).filter((v): v is number => v != null));
const share = computed(() => {
  const list = available.value.filter((n) => n > 0),
    sum = (xs: number[]) => xs.reduce((a, b) => a + b, 0);
  return list.length ? ((sum(list.slice(0, 3)) / sum(list)) * 100).toFixed(1) + '%' : '—';
});
</script>
<template>
  <div class="detail-head">
    <div>
      <h2 class="detail-title">{{ b.name }}</h2>
      <p class="detail-sub">{{ b.code }} · {{ clock(b.at) }}</p>
    </div>
    <strong class="detail-price" :class="tone(b.change)">{{ pct(b.change) }}</strong>
  </div>
  <div class="stat-grid stat-grid-4">
    <div class="stat-card" v-for="(n, i) in [b.main, b.large, changes[0]?.total, changes[0]?.delta]">
      <small>{{ ['当天主力', '当天超大单', '较 ' + clock(b.points[0][0]), '本轮'][i] }}</small><strong
        :class="tone(n)"
        >{{ amount(n) }}</strong
      >
    </div>
  </div>
  <div class="sector-top-grid">
    <div class="chart-card">
      <div class="chart-head"><h4>主力累计净流入 · 亿元</h4></div>
      <SectorFlowChart class="chart-box-sm" aria-label="行业累计主力净流入" :asset="b" />
    </div>
    <div class="chart-card">
      <div class="chart-head"><h4>主力资金变化</h4></div>
      <table class="mini-table">
        <thead>
          <tr>
            <th>北京时间</th>
            <th>当天累计</th>
            <th>近 90 秒净流入</th>
            <th>较起点</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="x in changes">
            <td>{{ clock(x.at) }}</td>
            <td :class="tone(x.n)">{{ amount(x.n) }}</td>
            <td :class="tone(x.delta)">
              <b>{{ amount(x.delta) }}</b><small v-if="x.span && x.span !== 90">{{ x.span }} 秒</small>
            </td>
            <td :class="tone(x.total)">{{ x.span ? amount(x.total) : '基准' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
  <div class="chart-card">
    <div class="chart-head">
      <h4>同业个股{{ v.members && d.active('marketlist') ? ' · ' + members.length + ' 只' : '' }}</h4>
      <n-button v-if="!v.members" size="small" id="btn-enable-members" @click="v.members = true"
        >开启加载同业个股</n-button
      >
      <div class="chart-head-actions" v-else-if="d.active('marketlist')">
        <n-select
          id="member-period-select"
          style="width: 110px"
          size="small"
          v-model:value="v.period"
          :options="options"
        />
        <n-button
          id="btn-expand-members"
          size="small"
          v-if="members.length > 10"
          @click="v.expanded = !v.expanded"
          >{{ v.expanded ? '收起' : '展开全部' }}</n-button
        >
      </div>
    </div>
    <p class="panel-sub" v-if="!v.members">按需使用全市场快照，行业同名匹配不等于官方全部成分股。</p>
    <p v-else-if="!d.active('marketlist')">全市场行情未启用或不完整。</p>
    <template v-else
      ><p class="panel-sub">
        {{
          !members.length
            ? '无唯一同名匹配'
            : !available.length
              ? '该周期缺少基准，可切到当天累计'
              : '行业同名匹配 · ' + available.length + ' 只可比较 · 前三占正流入 ' + share
        }}
      </p>
      <table class="mini-table members">
        <thead>
          <tr>
            <th>股票</th>
            <th>现价</th>
            <th>涨跌幅</th>
            <th>{{ options.find((o) => o.value === v.period)?.label }}</th>
            <th v-if="v.period">当天</th>
          </tr>
        </thead>
        <tbody>
          <tr
            class="clickable"
            v-for="s in members.slice(0, v.expanded ? undefined : 10)"
            :key="s.code"
            :data-drill-stock="s.code"
            tabindex="0"
            @keydown.enter.self="emit('drill', s.code)"
            @click="emit('drill', s.code)"
          >
            <td>
              <div class="stock-cell">
                <StockActions :s="s" /><strong>{{ s.name }}</strong
                >{{ s.code }}
              </div>
            </td>
            <td>{{ s.price?.toFixed(2) ?? '—' }}</td>
            <td :class="tone(s.changePct)">{{ pct(s.changePct) }}</td>
            <td :class="tone(value(s))">{{ amount(value(s)) }}</td>
            <td v-if="v.period" :class="tone(s.mainYuan)">{{ amount(s.mainYuan) }}</td>
          </tr>
        </tbody>
      </table>
    </template>
  </div>
</template>
