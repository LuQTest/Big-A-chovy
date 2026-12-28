<script setup lang="ts">
import { NSwitch, NButton, NSelect, NColorPicker } from 'naive-ui';
import { defaults, useDesk, usePrefs } from '../stores/workspace';
const { prefs: p } = usePrefs(),
  d = useDesk();
const colors = ['accent', 'up', 'down'] as const;
const flags = ['industry', 'gap'] as const;
function reset() {
  Object.assign(p, defaults);
  d.edit('0', '100');
}
</script>
<template>
  <div class="full-workspace">
    <div class="full-card">
      <h2 class="panel-title">系统设置</h2>
      <p>偏好保存在本机浏览器，仅当前浏览器使用。</p>
      <n-button id="btn-prefs-reset" @click="reset">恢复默认</n-button>
    </div>
    <div class="settings-grid">
      <div class="full-card">
        <h3>界面与配色</h3>
        <div class="color-presets">
          <button
            class="swatch-btn"
            :data-theme-preset="i"
            v-for="(c, i) in ['#2255c5', '#6545ba', '#007b83', '#a3511c']"
            @click="p.accent = c"
          >
            <span class="swatch-dot" :style="{ background: c }" />{{
              ['深蓝', '紫罗兰', '青蓝', '琥珀'][i]
            }}
          </button>
        </div>
        <div class="source-form-row" v-for="(k, i) in colors">
          {{ ['主题色', '上涨 / 净流入', '下跌 / 净流出'][i]
          }}<n-color-picker v-model:value="p[k]" :show-alpha="false" :modes="['hex']" />
        </div>
        <div class="source-form-row">
          列表密度<n-select
            v-model:value="p.density"
            :options="
              ['compact', 'normal', 'comfortable'].map((value, i) => ({
                value,
                label: ['紧凑', '标准', '宽松'][i],
              }))
            "
          />
        </div>
      </div>
      <div class="full-card">
        <h3>交易板范围</h3>
        <div class="board-options" role="group" aria-label="交易板范围">
          <label><input type="checkbox" v-model="p.mainBoard" :disabled="!p.chinext" />沪深主板</label>
          <label><input type="checkbox" v-model="p.chinext" :disabled="!p.mainBoard" />创业板</label>
        </div>
        <p>至少保留一个交易板。重点跟踪先筛交易板，再按 3 分钟主力净增量取前 8 只。</p>
        <p>范围由本机服务共享，也用于过滤资金雷达、全市场资金和同业个股。自选与行业总额不变。</p>
        <p v-if="!d.boardSynced" role="status">
          {{ d.frame && d.frame.focusBoard === undefined
            ? '当前服务尚未加载交易板重选功能，暂时只过滤显示。'
            : '等待下一轮同步交易板范围…' }}
        </p>
        <h3>展示偏好</h3>
        <div class="source-form-row">
          默认首页<n-select
            v-model:value="p.home"
            :options="
              ['radar', 'market', 'sectors', 'focus', 'watchlist'].map((value, i) => ({
                value,
                label: ['资金雷达', '全市场资金', '板块资金', '重点跟踪', '我的自选'][i],
              }))
            "
          />
        </div>
        <label class="source-form-row" v-for="(k, i) in flags"
          >{{ ['列表显示行业', '显示距均价'][i]
          }}<n-switch v-model:value="p[k]" style="justify-self: start"
        /></label>
        <p>价格区间由本机服务共享，在全市场或重点跟踪页修改。</p>
        <p>快轨目标 15 秒 · 全市场 60 或 90 秒（数据源管理） · 板块按需 90 秒 · 实际时间以行情返回为准</p>
      </div>
    </div>
  </div>
</template>
