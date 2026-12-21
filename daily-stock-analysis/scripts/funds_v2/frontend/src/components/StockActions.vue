<script setup lang="ts">
import { Star, ExternalLink } from 'lucide-vue-next';
import { useDesk } from '../stores/workspace';
import type { Stock } from '../api';
defineProps<{ s: Stock; detail?: boolean }>();
const d = useDesk();
</script>
<template>
  <button
    class="star-btn"
    :data-watch="s.code"
    :aria-pressed="d.watchlist.includes(s.code)"
    :title="d.watchlist.includes(s.code) ? '移出自选' : '加入自选'"
    @click.stop="d.toggle(s.code)"
    @keydown.stop
  >
    <Star
      :size="16"
      :fill="d.watchlist.includes(s.code) ? '#e89b10' : 'none'"
      :color="d.watchlist.includes(s.code) ? '#e89b10' : 'currentColor'"
    />
  </button>
  <a
    class="ext-link"
    :href="'https://quote.eastmoney.com/' + s.market + s.code + '.html'"
    title="东方财富"
    target="_blank"
    rel="noopener noreferrer"
    @keydown.stop
    @click.stop
    ><ExternalLink :size="detail ? 16 : 12"
  /></a>
</template>
