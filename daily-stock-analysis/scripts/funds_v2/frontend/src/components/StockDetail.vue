<script setup lang="ts">
import { tagRules } from '../radarTags';
import { computed } from 'vue';
import { ChevronDown, ChevronRight } from 'lucide-vue-next';
import { type Stock, lots, multiple, fixed, clock, tone, pct, amount, money } from '../api';
import { useDesk, usePrefs } from '../stores/workspace';
import PriceFlowChart from '../charts/PriceFlowChart.vue';

import StockActions from './StockActions.vue';
const p = defineProps<{ s: Stock; radar: boolean; missing: boolean }>();
const d = useDesk(),
  { prefs } = usePrefs();
const chartStock = computed(() =>
  p.missing ? { ...p.s, history: p.s.history.map((h) => ({ ...h, net: null, largeNet: null })) } : p.s,
);
const stats = computed(
  () =>
    [
      ['当日主力', p.s.mainYuan, '累计净流入'],
      ['当日超大单', p.s.largeYuan, '包含在主力内，不相加'],
      [
        p.s.selection3m ? '入选时 3 分钟增量' : '3 分钟主力增量',
        p.s.windows[180]?.net ?? p.s.selection3m?.net,
        p.s.selection3m ? '历史 · ' + clock(p.s.selection3m.asOf) :
        (p.s.windows[180]?.asOf ? '截至 ' + clock(p.s.windows[180].asOf) + ' · ' : '') +
        (p.s.windows[180]?.baseline_source === 'slow' ? '慢轨基准 · ' : '') +
          (p.s.windows[180]?.span_seconds ?? '—') +
          ' 秒',
      ],
    ] as const,
);
</script>
<template>
  <div class="detail-header-card">
    <div class="detail-row-main">
      <div class="detail-identity">
        <h2 class="detail-title">{{ s.name }}</h2>
        <span class="detail-code">{{ s.code }}</span><span class="detail-sub">{{ s.sector }}</span>
      </div>
      <div class="detail-price-actions">
        <div class="detail-price-inline">
          <strong class="detail-price" :class="tone(s.changePct)">{{ fixed(s.price) }}</strong>
          <span
            class="detail-pct-pill"
            :class="(s.changePct ?? 0) > 0 ? 'up' : (s.changePct ?? 0) < 0 ? 'down' : ''"
            >{{ pct(s.changePct) }}</span
          >
        </div>
        <div class="detail-actions"><StockActions :s="s" detail /></div>
      </div>
    </div>
    <div v-if="radar && s.radarSignals?.length" class="limit-badges detail-signals">
      <span v-for="key in s.radarSignals" :key="key" :data-signal="key" :title="tagRules[key][1]">{{tagRules[key][0]}}</span>
      <small>按快照估算 · 悬停查看条件</small>
    </div>
    <div class="detail-row-meta">
      <div class="detail-price-kv">
        <span
          >均价 {{ fixed(s.vwap) }}　偏离 <b :class="tone(s.gapPct)">{{ pct(s.gapPct) }}</b></span
        ><span>今高 {{ fixed(s.dayHigh) }}</span
        ><span>今低 {{ fixed(s.dayLow) }}</span>
      </div>
      <div class="detail-timestamps">
        <template v-if="s.quoteSource === 'priceOnly'">
          仅保留价格 · {{ s.priceOrigin === 'marketlist' ? '慢轨来源' : '行情接收' }} {{ clock(s.priceAt) }} · 暂停资金判断
        </template>
        <template v-else>
        <template v-if="s.priceAt">行情接收 {{ clock(s.priceAt) }} · </template>资金来源
        {{ clock(s.sourceAt) }} · 发布 {{ clock(s.receivedAt) }}
        </template>
      </div>
    </div>
  </div>
  <div v-if="radar" class="inline-notice" :class="{ info: missing || !s.inflowCheck?.warningAt }">
    <strong>双流入证伪 · </strong>
    <template v-if="missing || s.radarFlow[0] == null || s.radarFlow[1] == null">数据不足，暂不判断</template>
    <template v-else-if="!s.inflowCheck">等待双流入</template>
    <template v-else>
      {{ clock(s.inflowCheck.startedAt) }} 双流入
      <template v-if="s.inflowCheck.warningAt"> → {{ clock(s.inflowCheck.warningAt) }} 双流出预警</template>
      <template v-if="s.inflowCheck.failedAt">
        → <strong>{{ clock(s.inflowCheck.failedAt) }} 已证伪</strong>
        <div>连续两次双流出，触发时主力 {{ amount(s.inflowCheck.evidence?.[0]) }}，超大单 {{ amount(s.inflowCheck.evidence?.[1]) }}</div>
      </template>
      <template v-else-if="!s.inflowCheck.warningAt"> · 跟踪中</template>
    </template>
    <details>
      <summary style="cursor: pointer">查看试用规则 · 仅供观察</summary>
      主力和超大单约 30 秒净增量同时为正后开始跟踪。两项同时为负时预警，连续两次同时为负则证伪。
      按东财来源时间计次，重复时间不计，窗口可能重叠。零值或分歧解除预警。证伪后再次双流入开启新一轮。
      缺数、来源间隔超过 30 秒或移出雷达会中断跟踪。仅保留本轮结果。
    </details>
  </div>
  <div class="stat-grid stat-grid-4">
    <div class="stat-card" v-for="[label, n, note] in stats">
      <small>{{ label }}</small><strong :class="tone(missing ? null : n)">{{
        missing ? '—' : amount(n)
      }}</strong
      ><span class="sub">{{ missing ? '资金不可用' : note }}</span>
    </div>
    <div class="stat-card">
      <small>观察提示</small><strong>{{ missing ? '待确认' : s.priorityWatch ? '重点观察 · 连续双流入' : s.observation }}</strong
      ><span class="sub">正式资格未接入</span>
    </div>
  </div>
  <div class="stat-grid" v-if="radar || ['focus', 'watchlist'].includes(d.frame?.scope ?? '')">
    <div class="stat-card" v-for="n in [30,60]" :key="n">
      <small>{{ n === 30 ? '30 秒' : '1 分钟' }}成交量 · 手</small>
      <strong>{{ lots(n === 30 ? s.volume?.lots30 : s.volume?.lots60) }}</strong>
      <span class="sub">{{ (n === 30 ? s.volume?.span30 : s.volume?.span60)?.toFixed(1) ?? '—' }} 秒 · {{ s.volume?.receivedAt ? clock(s.volume.receivedAt) + " 接收" : "按接收时间" }}</span>
    </div>
    <div class="stat-card" title="近 30 秒每秒成交手数 ÷ 此前 60 秒每秒成交手数。基准为零或不完整时不计算。">
      <small>放量倍数</small><strong>{{ multiple(s.volume?.ratio) }}</strong>
      <span class="sub">近 30 秒对比此前 60 秒</span>
    </div>
  </div>
  <div class="chart-card">
    <div class="chart-head">
      <h4>近期价格与分段资金</h4>
      <small>{{ missing ? '仅显示价格' : radar ? '主力与超大单 · 万元' : '主力净增量 · 万元' }}</small>
    </div>
    <PriceFlowChart
      id="stock-price-chart"
      aria-label="价格、均价与分段资金"
      :asset="chartStock"
      :radar="radar"
    />
  </div>
  <details
    id="stock-segments-details"
    class="segment-details"
    :open="d.segments"
    @toggle="d.segments = ($event.target as HTMLDetailsElement).open"
  >
    <summary>
      最近 6 条分段明细 <component :is="d.segments ? ChevronDown : ChevronRight" :size="15" />
    </summary>
    <table class="mini-table">
      <thead>
        <tr>
          <th>北京时间</th>
          <th>现价</th>
          <th>跨度</th>
          <th>主力增量（万）</th>
          <th v-if="radar">超大单（万）</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="x in chartStock.history.slice(-6).reverse()" :key="x.at">
          <td>{{ clock(x.fundAt ?? x.at) }}</td>
          <td>{{ fixed(x.price) }}</td>
          <td>{{ x.span ?? '—' }} 秒</td>
          <td :class="tone(x.net)">{{ money(x.net) }}</td>
          <td v-if="radar" :class="tone(x.largeNet)">{{ money(x.largeNet) }}</td>
        </tr>
      </tbody>
    </table>
  </details>
</template>
