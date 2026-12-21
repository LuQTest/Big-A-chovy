<script setup lang="ts">
import type { Board } from '../api';
import EChartHost from './EChartHost.vue';
import { renderSectorFlowChart } from './options.js';
defineProps<{ asset: Board; radar?: boolean }>();
</script>
<template><EChartHost :options="() => renderSectorFlowChart(asset)" /></template>
