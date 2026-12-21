<template>
  <section class="full-card" style="padding:24px">
    <h2>实时筛选看板</h2>
    <p>切换后暂停资金雷达，启用原筛选引擎、报告和工作台。两版共用资金自选，每次只运行一套采集。</p>
    <form action="/switch/legacy" method="post">
      <button class="btn btn-primary" type="submit">切换到旧版</button>
    </form>
  </section>
</template>
