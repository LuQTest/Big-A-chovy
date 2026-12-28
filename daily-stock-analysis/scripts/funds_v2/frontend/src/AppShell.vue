<script setup lang="ts">
import { provide, ref, computed, watch, onUnmounted } from 'vue';
import { NConfigProvider, zhCN } from 'naive-ui';
import {
  TrendingUp,
  PanelLeft,
  Radar,
  ChartColumn,
  LayoutGrid,
  Crosshair,
  Star,
  Database,
  Settings,
  ArrowLeftRight,
} from 'lucide-vue-next';
import { useDesk, usePrefs } from './stores/workspace';
import { useRoute } from 'vue-router';
import { clock } from './api';
const d = useDesk(),
  { prefs } = usePrefs(),
  collapsed = ref(false);
const nav = [
  ['radar', '资金雷达', Radar],
  ['market', '全市场资金', ChartColumn],
  ['sectors', '板块资金', LayoutGrid],
  ['focus', '重点跟踪', Crosshair],
  ['watchlist', '我的自选', Star],
  ['sources', '数据源管理', Database],
  ['settings', '系统设置', Settings],
] as const;
const route = useRoute(),
  now = ref(Date.now() / 1000);
provide('deskClock', now);
const timer = setInterval(() => (now.value = Date.now() / 1000), 1000);
onUnmounted(() => clearInterval(timer));
watch(
  () => route.name,
  (n) => d.changeScope(String(n)),
  { immediate: true },
);
const badges = computed<Record<string, number>>(() => ({
  ...(route.name === 'radar' ? { radar: d.stocks.filter((s) => s.radarTop).length } : {}),
  focus: d.visibleFocus.length,
  watchlist: d.watchlist.length,
}));
</script>
<template>
  <n-config-provider
    :locale="zhCN"
    :theme-overrides="{
      common: {
        primaryColor: prefs.accent,
        primaryColorHover: prefs.accent,
        primaryColorPressed: prefs.accent,
        fontFamily: 'Inter, PingFang SC, Microsoft YaHei, sans-serif',
      },
    }"
  >
    <div class="app-shell">
      <header class="topbar">
        <div class="topbar-left">
          <button class="icon-btn" aria-label="折叠或展开导航" @click="collapsed = !collapsed">
            <PanelLeft :size="18" />
          </button>
          <div class="brand">
            <TrendingUp :size="21" /><span class="brand-title">A 股资金工作台</span>
          </div>
          <span class="env-pill">本机 · 个人研究</span>
        </div>
        <div class="topbar-right">
          <div
            class="status-pill"
            :class="{ warn: !d.frame?.active || (!!d.note && d.note !== '采集中') }"
          >
            <span class="status-dot" />{{
              !d.frame ? '连接中' : !d.frame.active ? '采集暂停' : d.note || '本机服务运行中'
            }}
          </div>
          <div class="clock-chip">
            北京时间 <strong>{{ clock(now) }}</strong>
          </div>
          <button class="topbar-btn" @click="$router.push('/settings')">设置</button>
        </div>
      </header>
      <div class="workspace-frame">
        <aside class="sidebar" :class="{ collapsed }">
          <nav class="nav-list">
            <template v-for="[id, title, icon] in nav" :key="id"
              ><div v-if="id === 'sources'" class="nav-divider" />
              <button
                class="nav-item"
                :data-route="id"
                :title="title"
                :class="{ active: $route.name === id }"
                @click="$router.push('/' + id)"
              >
                <component :is="icon" :size="17" /><span class="nav-label">{{ title }}</span
                ><span class="nav-badge" v-if="id in badges">{{ badges[id] }}</span>
              </button>
            </template>
          </nav>
          <div class="sidebar-footer">
            <button
              class="nav-item nav-legacy"
              data-route="legacy"
              :title="$route.name === 'legacy' ? '返回新版' : '切换旧版'"
              @click="$router.push('/' + ($route.name === 'legacy' ? d.previous : 'legacy'))"
            >
              <ArrowLeftRight :size="16" /><span class="nav-label">{{
                $route.name === 'legacy' ? '返回新版' : '切换旧版'
              }}</span>
            </button>
          </div>
        </aside>
        <main class="content-area">
          <div v-if="d.note && d.note !== '采集中'" class="global-banner">{{ d.note }}</div>
          <RouterView :key="$route.path" />
        </main>
      </div>
      <div v-if="d.feedback" role="status" class="toast">{{ d.feedback }}</div>
    </div></n-config-provider
  >
</template>
