<script setup lang="ts">
import { ref, onMounted, onBeforeUnmount, watch } from 'vue';
import { usePrefs } from '../stores/workspace';
declare global {
  interface Window {
    echarts: {
      version: string;
      init: (el: HTMLElement) => {
        setOption: (o: object, replace: boolean) => void;
        resize: () => void;
        dispose: () => void;
      };
    };
  }
}
const props = defineProps<{ options: () => object }>();
const { prefs } = usePrefs();
const el = ref<HTMLElement>();
let chart: ReturnType<typeof window.echarts.init> | undefined, observer: ResizeObserver;
function paint() {
  chart?.setOption(props.options(), true);
}
onMounted(() => {
  chart = window.echarts.init(el.value!);
  observer = new ResizeObserver(() => chart?.resize());
  observer.observe(el.value!);
  paint();
});
watch([() => props.options, () => prefs.up, () => prefs.down, () => prefs.accent], paint, {
  flush: 'post',
});
onBeforeUnmount(() => {
  observer?.disconnect();
  chart?.dispose();
  chart = undefined;
});
</script>
<template><div class="chart-box" ref="el" role="img" /></template>
