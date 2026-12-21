function cssVar(name, fallback) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
}

function clock(epoch) {
  if (!epoch) return '—';
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).format(epoch * 1000);
}

function fmtWan(yuan) {
  if (yuan == null || !Number.isFinite(yuan)) return '—';
  const v = yuan / 1e4;
  if (Math.abs(v) < 0.05) return '0.0 万';
  return `${v > 0 ? '+' : ''}${v.toLocaleString('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })} 万`;
}

function fmtYi(yuan) {
  if (yuan == null || !Number.isFinite(yuan)) return '—';
  const v = yuan / 1e8;
  return `${v > 0 ? '+' : ''}${v.toFixed(2)} 亿`;
}

/* 1. 个股近 10 分钟价格/均价 + 分段资金联动图（雷达模式下分开展示主力与超大单） */
export function renderPriceFlowChart(stock, opts = {}) {
  const accent = cssVar('--accent', '#2255c5');
  const up = cssVar('--up', '#c52640');
  const down = cssVar('--down', '#0e7a5a');
  const pts = stock.history || [];
  const radarMode = Boolean(opts.radarMode);
  const times = pts.map((p) => clock(p.at));

  const series = [
    {
      name: '现价',
      type: 'line',
      xAxisIndex: 0,
      yAxisIndex: 0,
      data: pts.map((p) => p.price),
      showSymbol: false,
      symbolSize: 5,
      lineStyle: { color: accent, width: 2 },
      itemStyle: { color: accent },
      areaStyle: {
        color: new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: 'rgba(34, 85, 197, 0.14)' },
          { offset: 1, color: 'rgba(34, 85, 197, 0.01)' },
        ]),
      },
    },
    {
      name: '当日均价',
      type: 'line',
      xAxisIndex: 0,
      yAxisIndex: 0,
      data: pts.map((p) => p.vwap),
      showSymbol: false,
      lineStyle: { color: '#8a7055', width: 1.5, type: 'dashed' },
      itemStyle: { color: '#8a7055' },
    },
  ];

  if (radarMode) {
    series.push(
      {
        name: '分段主力(万)',
        type: 'bar',
        xAxisIndex: 1,
        yAxisIndex: 1,
        barMaxWidth: 8,
        data: pts.map((p) =>
          p.net == null
            ? null
            : {
                value: +(p.net / 1e4).toFixed(1),
                itemStyle: {
                  color: p.net >= 0 ? up : down,
                  borderRadius: p.net >= 0 ? [2, 2, 0, 0] : [0, 0, 2, 2],
                },
              },
        ),
      },
      {
        name: '分段超大单(万)',
        type: 'bar',
        xAxisIndex: 1,
        yAxisIndex: 1,
        barMaxWidth: 8,
        data: pts.map((p) =>
          p.largeNet == null
            ? null
            : {
                value: +(p.largeNet / 1e4).toFixed(1),
                itemStyle: {
                  color: p.largeNet >= 0 ? up : down,
                  opacity: 0.55,
                  borderRadius: p.largeNet >= 0 ? [2, 2, 0, 0] : [0, 0, 2, 2],
                },
              },
        ),
      },
    );
  } else {
    series.push({
      name: '分段主力(万)',
      type: 'bar',
      xAxisIndex: 1,
      yAxisIndex: 1,
      barMaxWidth: 12,
      data: pts.map((p) =>
        p.net == null
          ? null
          : {
              value: +(p.net / 1e4).toFixed(1),
              itemStyle: {
                color: p.net >= 0 ? up : down,
                borderRadius: p.net >= 0 ? [2, 2, 0, 0] : [0, 0, 2, 2],
              },
            },
      ),
    });
  }

  return {
    animation: false,
    textStyle: { fontFamily: 'Inter, PingFang SC, sans-serif', fontSize: 11 },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'rgba(20, 35, 60, 0.94)',
      borderWidth: 0,
      textStyle: { color: '#f1f5f9', fontSize: 12 },
      formatter(params) {
        if (!params || !params.length) return '';
        const idx = params[0].dataIndex;
        const p = pts[idx];
        const gap = p.vwap ? ((p.price / p.vwap - 1) * 100).toFixed(2) : '—';
        let html = `<div style="font-weight:600;margin-bottom:4px">${clock(p.at)}（跨度 ${p.span ?? '—'} 秒）</div>`;
        html += `现价：<b>${p.price?.toFixed(2) ?? '—'}</b>　均价：${p.vwap?.toFixed(2) ?? '—'}（${gap >= 0 ? '+' : ''}${gap}%）<br>`;
        html += `分段主力：<b>${fmtWan(p.net)}</b>`;
        if (radarMode)
          html += `<br>分段超大单：<b>${fmtWan(p.largeNet)}</b> <span style="opacity:.75">（不与主力相加）</span>`;
        return html;
      },
    },
    grid: [
      { left: 50, right: 14, top: 14, height: '44%' },
      { left: 50, right: 14, top: '67%', height: '23%' },
    ],
    xAxis: [
      {
        type: 'category',
        gridIndex: 0,
        data: times,
        axisLabel: { show: false },
        axisLine: { lineStyle: { color: '#dce4f0' } },
        axisTick: { show: false },
      },
      {
        type: 'category',
        gridIndex: 1,
        data: times,
        axisLabel: { color: '#64748b', fontSize: 10, interval: 'auto' },
        axisLine: { lineStyle: { color: '#dce4f0' } },
      },
    ],
    yAxis: [
      {
        type: 'value',
        gridIndex: 0,
        scale: true,
        splitNumber: 3,
        axisLabel: { color: '#64748b', fontSize: 10, formatter: (v) => v.toFixed(2) },
        splitLine: { lineStyle: { color: '#eef2f7' } },
      },
      {
        type: 'value',
        gridIndex: 1,
        splitNumber: 2,
        axisLabel: { color: '#64748b', fontSize: 10 },
        splitLine: { lineStyle: { color: '#eef2f7' } },
      },
    ],
    series,
  };
}

/* 2. 板块主力累计净流入走势图（与 4 列明细共用同一 points 数组，缺口不自动连线） */
export function renderSectorFlowChart(sector) {
  const accent = cssVar('--accent', '#2255c5');
  const pts = sector.points || [];
  const labels = pts.map(([at]) => clock(at));
  const vals = pts.map(([, v]) => (v == null ? null : +(v / 1e8).toFixed(2)));

  return {
    animation: false,
    textStyle: { fontFamily: 'Inter, PingFang SC, sans-serif', fontSize: 11 },
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'rgba(20, 35, 60, 0.94)',
      borderWidth: 0,
      textStyle: { color: '#f1f5f9', fontSize: 12 },
      formatter(params) {
        if (!params || !params.length) return '';
        const i = params[0].dataIndex;
        const [at, raw] = pts[i];
        const prev = i > 0 ? pts[i - 1][1] : null;
        const delta = raw != null && prev != null ? raw - prev : null;
        return `<div style="font-weight:600;margin-bottom:3px">${clock(at)}</div>当天累计：<b>${fmtYi(raw)}</b><br>本轮变化：<b>${fmtYi(delta)}</b>`;
      },
    },
    grid: { left: 48, right: 16, top: 16, bottom: 24 },
    xAxis: {
      type: 'category',
      data: labels,
      axisLabel: { color: '#64748b', fontSize: 10 },
      axisLine: { lineStyle: { color: '#dce4f0' } },
    },
    yAxis: {
      type: 'value',
      scale: true,
      splitNumber: 3,
      axisLabel: { color: '#64748b', fontSize: 10, formatter: (v) => `${v}亿` },
      splitLine: { lineStyle: { color: '#eef2f7' } },
    },
    series: [
      {
        name: '主力累计净流入（亿）',
        type: 'line',
        data: vals,
        connectNulls: false,
        symbolSize: 7,
        lineStyle: { color: accent, width: 2.2 },
        itemStyle: { color: accent },
        areaStyle: { color: 'rgba(34, 85, 197, 0.08)' },
      },
    ],
  };
}

/* 3. 个股近 60 日 K 线 + MA5/10/20 + 成交量（P1 明确标注演示占位，P5 接真实前复权日 K） */
export function renderDailyKChart(stock) {
  const up = cssVar('--up', '#c52640');
  const down = cssVar('--down', '#0e7a5a');
  const bars = stock.dailyK || [];
  const dates = bars.map((b) => b.date.slice(5));

  return {
    animation: false,
    textStyle: { fontFamily: 'Inter, PingFang SC, sans-serif', fontSize: 10.5 },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    tooltip: {
      trigger: 'axis',
      backgroundColor: 'rgba(20, 35, 60, 0.94)',
      borderWidth: 0,
      textStyle: { color: '#f1f5f9', fontSize: 11.5 },
      formatter(params) {
        if (!params || !params.length) return '';
        const b = bars[params[0].dataIndex];
        return (
          `<div style="font-weight:600;margin-bottom:3px">${b.date}${b.intraday ? '（盘中未收盘 · 演示）' : '（演示前复权）'}</div>` +
          `开 ${b.open.toFixed(2)}　高 ${b.high.toFixed(2)}　低 ${b.low.toFixed(2)}　收 <b>${b.close.toFixed(2)}</b><br>` +
          `涨跌 ${b.changePct > 0 ? '+' : ''}${b.changePct.toFixed(2)}%　成交额 ${b.amount.toFixed(2)} 亿<br>` +
          `MA5 ${b.ma5 ?? '—'}　MA10 ${b.ma10 ?? '—'}　MA20 ${b.ma20 ?? '—'}`
        );
      },
    },
    grid: [
      { left: 48, right: 12, top: 14, height: '54%' },
      { left: 48, right: 12, top: '74%', height: '18%' },
    ],
    xAxis: [
      {
        type: 'category',
        gridIndex: 0,
        data: dates,
        axisLabel: { show: false },
        axisTick: { show: false },
        axisLine: { lineStyle: { color: '#dce4f0' } },
      },
      {
        type: 'category',
        gridIndex: 1,
        data: dates,
        axisLabel: { color: '#64748b', fontSize: 10 },
        axisLine: { lineStyle: { color: '#dce4f0' } },
      },
    ],
    yAxis: [
      {
        type: 'value',
        gridIndex: 0,
        scale: true,
        splitNumber: 3,
        axisLabel: { color: '#64748b', fontSize: 10 },
        splitLine: { lineStyle: { color: '#eef2f7' } },
      },
      {
        type: 'value',
        gridIndex: 1,
        splitNumber: 2,
        axisLabel: { show: false },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: '日K',
        type: 'candlestick',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: bars.map((b) => [b.open, b.close, b.low, b.high]),
        itemStyle: { color: up, color0: down, borderColor: up, borderColor0: down },
      },
      {
        name: 'MA5',
        type: 'line',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: bars.map((b) => b.ma5),
        showSymbol: false,
        lineStyle: { width: 1.1, color: '#d97706' },
      },
      {
        name: 'MA10',
        type: 'line',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: bars.map((b) => b.ma10),
        showSymbol: false,
        lineStyle: { width: 1.1, color: '#2563eb' },
      },
      {
        name: 'MA20',
        type: 'line',
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: bars.map((b) => b.ma20),
        showSymbol: false,
        lineStyle: { width: 1.1, color: '#9333ea' },
      },
      {
        name: '成交量',
        type: 'bar',
        xAxisIndex: 1,
        yAxisIndex: 1,
        data: bars.map((b) => ({
          value: b.vol,
          itemStyle: { color: b.close >= b.open ? up : down, opacity: 0.55 },
        })),
      },
    ],
  };
}
