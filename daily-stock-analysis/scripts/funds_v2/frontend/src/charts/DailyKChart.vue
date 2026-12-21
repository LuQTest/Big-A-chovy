<script setup lang="ts">
import type { Stock } from '../api';
import EChartHost from './EChartHost.vue';
import { renderDailyKChart } from './options.js';
defineProps<{ asset: Stock; radar?: boolean }>();
</script>
<template><EChartHost :options="() => renderDailyKChart(asset)" /></template>
