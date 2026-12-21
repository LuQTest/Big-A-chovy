<script setup lang="ts">
import type { Stock } from '../api';
import EChartHost from './EChartHost.vue';
import { renderPriceFlowChart } from './options.js';
defineProps<{ asset: Stock; radar?: boolean }>();
</script>
<template><EChartHost :options="() => renderPriceFlowChart(asset, { radarMode: radar })" /></template>
