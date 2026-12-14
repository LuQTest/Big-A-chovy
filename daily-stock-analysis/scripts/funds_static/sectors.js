// Slow-track display only. All amounts in the payload are cumulative yuan or differences in yuan.
const sectorView = {code: null, member: null, sort: 0, direction: -1, window: 180,
  expanded: false, scroll: 0};
const sectorPeriods = [[180,"3 分钟"],[300,"5 分钟"],[1800,"30 分钟"],[3600,"1 小时"],[0,"当天"]];
function sectorValue(row, key) {
  if (key === -1) return row.change ?? null;
  return key ? row.windows[key]?.net ?? null : row.main;
}
function rankSector(rows, key, direction) {
  return rows.slice().sort((a,b) => {
    const x = sectorValue(a,key), y = sectorValue(b,key);
    if (x === null || y === null) return Number(x === null) - Number(y === null);
    return direction * (x-y) || a.code.localeCompare(b.code);
  });
}
function sectorMoney(n) {
  if (!Number.isFinite(n)) return "—";
  const big = Math.abs(n) >= 1e8;
  return '<span class="'+tone(n)+'">'+(big ? signed(n/1e8,2)+'亿' : fundAmount(n/1e4)+'万')+'</span>';
}
function sectorChange(row) {
  return Number.isFinite(row.change) ? '<span class="'+tone(row.change)+'">'+signed(row.change,2)+'%</span>' : "—";
}
function sectorCell(row,key,max) {
  const v = sectorValue(row,key);
  const span = row.windows[key]?.span_seconds;
  const bar = v && max ? '<i class="money-bar '+tone(v)+'" style="--bar-width:'+100*Math.abs(v)/max+'%"></i>' : "";
  return '<td title="'+(span ? spanLabel(span) : "")+'">'+sectorMoney(v)+bar+'</td>';
}
function renderSectors() {
  const state = sectorView, frame = currentFrame(), data = frame.data;
  const source = frame.state === "complete" ? data?.sectors || [] : [];
  const counts = new Map(), groups = new Map();
  for (const b of source) counts.set(b.name,(counts.get(b.name)||0)+1);
  for (const r of data?.rows || []) {
    if (!r.sector || r.sector==="-" || counts.get(r.sector)!==1) continue;
    if (!groups.has(r.sector)) groups.set(r.sector,[]);
    groups.get(r.sector).push(r);
  }
  const members = b => (groups.get(b.name)||[]).filter(r=>Math.abs(r.at-b.at)<=90);
  const matched = byId("sector-matched").checked;
  const rows = rankSector(source.filter(b => (!matched || members(b).length) &&
    (b.name+b.code).toLowerCase().includes(stockSearch)),state.sort,state.direction);
  const table = byId("sector-table");
  const selectedBoard = rows.find(b=>b.code===state.code) || rows[0];
  if (selectedBoard && selectedBoard.code !== state.code) {
    state.code = selectedBoard.code;
    state.member = null;
  }
  for (const b of scopeButtons) b.setAttribute("aria-pressed",String(b.dataset.scope==="sector"));
  for (const id of ["price-range","fund-watchlist","data-notice","price-error"]) byId(id).hidden = true;
  byId("range-note").textContent = "东财行业 · 多级板块不可相加";
  byId("ranking-count").textContent = rows.length+" / "+source.length+" 个板块 · 主力净流入 · 悬停查看实际跨度";
  const asOf = Math.max(0,...source.map(b=>b.at));
  byId("snapshot-time").textContent = asOf ? dateLabel.format(asOf*1000)+" "+timeLabel(asOf) : "—";
  renderLiveStatus();
  const heads = [[-1,"涨跌幅"],...sectorPeriods];
  const max = sectorPeriods.map(([k])=>Math.max(0,...rows.map(r=>Math.abs(sectorValue(r,k)))));
  table.innerHTML = '<thead><tr><th>行业板块</th>'+heads.map(([k,t])=>
    '<th><button data-rank="'+k+'">'+t+(state.sort===k?(state.direction<0?" ↓":" ↑"):"")+'</button></th>').join("")+
    '</tr></thead><tbody>'+rows.map(b=>'<tr class="stock-row '+(state.code===b.code?"selected":"")+'" data-board="'+escapeHTML(b.code)+'"><td><button class="stock-button"><strong>'+
    escapeHTML(b.name)+'</strong><small>'+escapeHTML(b.code)+'</small></button></td><td>'+sectorChange(b)+'</td>'+
    sectorPeriods.map(([k],i)=>sectorCell(b,k,max[i])).join("")+'</tr>').join("")+'</tbody>';
  const detail = byId("detail");
  disposeDetailChart();
  if (!selectedBoard) {
    detail.innerHTML = '<h2 id="detail-title">板块资金</h2><p class="detail-sub">'+
      (source.length ? "没有匹配的板块" : "等待完整板块快照。旧版回放未记录板块资金。")+'</p>';
    return;
  }
  const matches = members(selectedBoard);
  if (state.member) {
    const stock = matches.find(x=>x.key===state.member);
    renderDetail(stock);
    detail.insertAdjacentHTML("afterbegin",'<button class="btn btn-sm follow-button board-back" data-back>← 返回 '+escapeHTML(selectedBoard.name)+'</button>');
    return;
  }
  renderSectorDetail(selectedBoard,matches);
}
function renderSectorDetail(b,matches) {
  const state=sectorView, detail=byId("detail"), pts=b.points;
  const delta=(i,j)=>j<0 || pts[i][1]===null || pts[j][1]===null ? null : pts[i][1]-pts[j][1];
  const last=pts.length-1, start=timeLabel(pts[0][0]);
  const period=state.window, members=rankSector(matches,period,-1);
  const positive=members.map(r=>sectorValue(r,period)).filter(n=>n>0);
  const sum=a=>a.reduce((x,y)=>x+y,0);
  const concentration=positive.length ? (100*sum(positive.slice(0,3))/sum(positive)).toFixed(1)+"%" : "—";
  const shown=state.expanded ? members : members.slice(0,10);
  const star=r=>focusAvailable? '<button class="stock-star" data-watch-code="'+escapeHTML(r.code)+'" aria-label="切换自选" aria-pressed="'+watchlistCodes.has(r.code)+'">'+(watchlistCodes.has(r.code)?"★":"☆")+'</button>':"";
  detail.innerHTML = `<div class="detail-heading"><div><h2 id="detail-title">${escapeHTML(b.name)}</h2>
    <p class="detail-sub">${escapeHTML(b.code)} · ${timeLabel(b.at)} · 当天超大单 ${sectorMoney(b.large)}</p></div>
    <div class="detail-price">${sectorChange(b)}</div></div>
    <div class="evidence">${[["当天主力",b.main],["较 "+start,last?delta(last,0):null],["本轮",delta(last,last-1)]].map(([t,v])=>
      '<div class="detail-stat">'+t+'<strong>'+sectorMoney(v)+'</strong></div>').join("")}</div>
    <h3 class="chart-section">主力累计净流入 · 亿元</h3>
    <div id="board-chart"></div><details open><summary>主力资金变化</summary>
    <table class="board-data flow-steps"><thead><tr><th>北京时间</th><th>当天累计</th><th>近 90 秒净流入</th><th>自 ${start.slice(0,5)} 净增</th></tr></thead>
    <tbody>${pts.map(([at,n],i)=>{
      const seconds=i ? at-pts[i-1][0] : 0;
      const span=seconds && seconds!==90 ? '<small>实际 '+seconds+' 秒</small>' : '';
      return `<tr><td>${timeLabel(at)}</td><td>${sectorMoney(n)}</td>
        <td><strong>${sectorMoney(delta(i,i-1))}</strong>${span}</td>
        <td>${i ? sectorMoney(delta(i,0)) : (n===null ? "—" : "基准")}</td></tr>`;
    }).reverse().join("")}</tbody></table></details>
    <div class="detail-heading chart-section"><h3>同业个股 · ${matches.length} 只</h3>
    <select aria-label="个股资金排名周期" class="form-select" id="member-period">${sectorPeriods.map(([k,t])=>'<option value="'+k+'" '+(period===k?"selected":"")+'>'+t+'</option>').join("")}</select>
    ${members.length>10?'<button class="btn btn-sm follow-button" data-expand>'+(state.expanded?"收起":"展开全部")+'</button>':""}</div>
    <p class="detail-sub">${matches.length ? "选定交易板内行业同名匹配 · "+members.filter(r=>sectorValue(r,period)!==null).length+" 只有数据 · 前三占正流入 "+concentration : "当前范围内无唯一同名匹配，未推测成分股。"}</p>
    <table class="board-data"><thead><tr><th>股票</th><th>现价</th><th>涨跌幅</th><th>${sectorPeriods.find(([k])=>k===period)[1]} ↓</th>${period?"<th>当天</th>":""}</tr></thead>
    <tbody>${shown.map(r=>'<tr class="stock-row" data-member="'+escapeHTML(r.key)+'"><td><div class="stock-cell">'+star(r)+'<div class="stock-identity"><button type="button" class="stock-button"><strong>'+escapeHTML(r.name)+'</strong></button><small>'+renderEastmoneyLink(r.code)+'</small></div></div></td><td>'+fixed(r.price)+'</td><td>'+sectorChange(r)+'</td>'+sectorCell(r,period,0)+(period?sectorCell(r,0,0):"")+'</tr>').join("")}</tbody></table>`;
  if(window.echarts) {
    detailChart=echarts.init(byId("board-chart"));
    detailChart.setOption({textStyle:{fontFamily:"Inter, PingFang SC, sans-serif"},animation:false,tooltip:{trigger:"axis"},grid:{left:4,right:10,top:15,bottom:5,containLabel:true},
      xAxis:{type:"category",data:pts.map(p=>timeLabel(p[0])),axisLabel:{fontSize:10}},
      yAxis:{type:"value",scale:true,splitNumber:3},series:[{name:"累计净流入（亿）",type:"line",data:pts.map(p=>p[1]===null?null:p[1]/1e8),
      color:colors.accent,symbolSize:6,areaStyle:{opacity:.07}}]});
  }
}

document.addEventListener("click",event=>{
  if(scope!=="sector") return;
  const el=event.target.closest("[data-rank],[data-board],[data-member],[data-back],[data-expand]");
  if(!el || event.target.closest("[data-watch-code], a")) return;
  const d=el.dataset, s=sectorView, panel=byId("detail");
  let scroll=panel.scrollTop;
  if(d.rank!==undefined){
    const key=Number(d.rank);
    s.direction=s.sort===key?-s.direction:-1;
    s.sort=key;
    if(key>=0) s.window=key;
    document.querySelector(".table-scroll").scrollTop=0;
  } else if(d.board){
    s.code=d.board; s.member=null; s.expanded=false; scroll=0;
  } else if(d.member){
    s.member=d.member; s.scroll=scroll; scroll=0;
  } else if(d.back!==undefined){
    s.member=null; scroll=s.scroll;
  } else if(d.expand!==undefined) s.expanded=!s.expanded;
  renderSectors();
  panel.scrollTop=scroll;
});
document.addEventListener("change",event=>{
  if(event.target.id==="sector-matched") renderSectors();
  if(event.target.id==="member-period"){
    sectorView.window=Number(event.target.value);
    renderSectors();
  }
});
