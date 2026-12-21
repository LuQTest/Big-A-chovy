<script setup lang="ts">
import { computed, ref, onUnmounted } from 'vue';
import { NButton, NSwitch, NSelect, NInput } from 'naive-ui';
import { post, clock } from '../api';
type Values = Record<string, Record<string, boolean | number | string>>;
type Plugin = {
  id: string;
  title: string;
  note: string;
  fields: Record<
    string,
    { label: string; default: string | number | boolean; choices?: (number | string)[] }
  >;
};
type Config = {
  values: Values;
  plugins: Plugin[];
  health: Record<string, { at: number; message: string; ok: boolean; ms?: number }>;
  revision: number;
  requests: number[];
  warning: string;
  stopped: boolean;
};
const state = ref<Config>(),
  draft = ref<Values>({}),
  idx = ref(0),
  msg = ref(''),
  rev = ref(-1),
  saving = ref(false);
const p = computed(() => state.value?.plugins[idx.value]);
const current = computed(() => draft.value[p.value?.id ?? '']);
function undo() {
  if (!state.value) return;
  draft.value = JSON.parse(JSON.stringify(state.value.values));
  rev.value = state.value.revision;
  msg.value = '';
}
async function read() {
  try {
    const response = await fetch('/api/sources', {
      cache: 'no-store',
      signal: AbortSignal.timeout(4000),
    });
    if (!response.ok) throw Error();
    const fresh = await response.json();
    if (!saving.value) {
      state.value = fresh;
      if (rev.value < 0) undo();
    }
  } catch {
    msg.value = '获取数据源配置失败';
  }
}
read();
const timer = setInterval(() => {
  if (!document.hidden) read();
}, 6000);
onUnmounted(() => clearInterval(timer));
function reset() {
  if (p.value)
    draft.value[p.value.id] = Object.fromEntries(
      Object.entries(p.value.fields).map(([k, v]) => [k, v.default]),
    );
  msg.value = '尚未保存';
}
async function validate(save: boolean) {
  if (saving.value) return;
  saving.value = true;
  try {
    const result = await post(save ? '/api/sources' : '/api/validate', {
      values: draft.value,
      revision: rev.value,
    });
    if (save) {
      state.value = result;
      undo();
    }
    msg.value = save ? '已保存到数据源配置，下轮采集生效' : '格式正确，未请求外部接口';
  } catch (e) {
    msg.value = String(e);
  } finally {
    saving.value = false;
  }
}
</script>
<template>
  <div class="full-workspace">
    <div class="full-card">
      <h2 class="panel-title">数据源管理</h2>
      <p>
        仅操作本机服务 · 东财近 1 / 10 / 60 秒实际请求 {{ state?.requests.join(' / ') ?? '—' }}
        {{ state?.warning }}
      </p>
    </div>
    <div class="full-card sources-grid" v-if="state && p && current">
      <div class="source-menu">
        <button
          v-for="(item, i) in state.plugins"
          class="source-menu-btn"
          :class="{ active: idx === i }"
          :data-src-select="item.id"
          @click="
            () => {
              idx = i;
              msg = '';
            }
          "
        >
          <strong>{{ item.title }}</strong>
          <p class="panel-sub">
            {{ item.id }} ·
            {{
              !state.values[item.id].enabled
                ? '已关闭'
                : state.stopped
                  ? '已暂停'
                  : !state.health[item.id]
                    ? '待采集'
                    : state.health[item.id].ok
                      ? '上次正常'
                      : '采集异常'
            }}
          </p>
        </button>
      </div>
      <form @submit.prevent="validate(true)" @input="msg = ''">
        <h2 class="panel-title">{{ p.title }}</h2>
        <p>{{ p.note }}</p>
        <div class="inline-notice info">
          {{ clock(state.health[p.id]?.at) }} · {{ state.health[p.id]?.message ?? '未采集' }}
        </div>
        <div class="source-form-row" v-for="(f, k) in p.fields" :key="p.id + k">
          <span>{{ f.label }}</span>
          <n-switch
            v-if="typeof f.default === 'boolean'"
            style="justify-self: start"
            :aria-label="f.label"
            :value="Boolean(current[k])"
            @update:value="
              (x) => {
                current[k] = x;
                msg = '';
              }
            "
          />
          <n-select
            v-else-if="f.choices"
            :value="current[k] as string | number"
            :options="f.choices.map((value) => ({ value, label: String(value) }))"
            @update:value="
              (x) => {
                current[k] = x;
                msg = '';
              }
            "
          />
          <n-input
            v-else
            :value="String(current[k])"
            :placeholder="f.label"
            @update:value="(x) => (current[k] = x.trim())"
          />
        </div>
        <div class="toolbar">
          <n-button id="src-reset" @click="reset">恢复本项默认</n-button>
          <n-button @click="undo">放弃修改</n-button
          ><n-button id="src-validate" @click="validate(false)">校验配置</n-button>
          <n-button type="primary" attr-type="submit" :disabled="saving || rev !== state.revision"
            >保存数据源配置</n-button
          >
        </div>
        <p v-if="rev !== state.revision">其他页面已修改配置，请放弃修改后重试</p>
      </form>
    </div>
    <p role="status">{{ msg }}</p>
  </div>
</template>
