# Big-A-chovy · A 股资金工作台

[![Latest release](https://img.shields.io/github/v/release/LuQTest/Big-A-chovy?label=latest%20release&style=flat-square)](https://github.com/LuQTest/Big-A-chovy/releases)
[![GitHub stars](https://img.shields.io/github/stars/LuQTest/Big-A-chovy?style=flat-square&label=stars)](https://github.com/LuQTest/Big-A-chovy/stargazers)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)

一只股票刚放量，主力资金也在流入吗？价格离当天均价还有多远？

**先看资金雷达，再看个股和板块。** 雷达用通达信行情找成交额突然放大的股票，再用东方财富的主力、超大单净额核对资金方向。两种数据分开显示，成交额放大本身不能证明资金净流入，也不能识别交易者身份。

[下载 v0.8.3](https://github.com/LuQTest/Big-A-chovy/releases/tag/v0.8.3) · [更新日志](CHANGELOG.md) · [旧版筛选与 Docker](旧版使用指南.md) · [反馈问题](https://github.com/LuQTest/Big-A-chovy/issues)

![资金雷达展示 30 秒成交额异动、主力和超大单净增量，以及所选股票的价格与资金走势](docs/images/v0.8.0/radar.png)

*本文截图均使用模拟行情，仅供演示。*

## 第一次打开

| 想看什么 | 打开哪里 | 数据如何更新 |
| --- | --- | --- |
| 哪些股票刚刚放量 | 资金雷达 | 沪深北 A 股，目标每 15 秒扫描一轮。候选股再查东财资金 |
| 最近几分钟谁在净流入 | 全市场资金 | 主板和创业板，盘中后台默认约 60 秒一轮，可切回 90 秒，比较 3 分钟、5 分钟增量 |
| 同行业有哪些股票一起动 | 板块资金 | 打开页面后按需采集行业数据，可下钻查看同业个股 |
| 持续观察短时资金变化 | 重点跟踪 | 从完整榜单中动态选出最多 8 只，跟踪短窗增量 |
| 持续观察自己选的股票 | 我的自选 | 输入代码或点星标，最多 15 只，和重点跟踪合并去重采集 |

点击股票行查看价格、均价和分段资金。新加入的股票要先积累基准。**横线表示缺少可用数据，0 表示有数据但净变化为零。** 扫描延迟时页面保留最近有效价格和时间，过期资金退出异动判断。

## Token 赞助

如果 Big-A-chovy 帮你省下了时间，欢迎赞助一点 AI Token 续命 ☕（开源免费、纯属自愿，感谢支持！）

<table>
  <tr>
    <td align="center">
      <img src="docs/images/sponsor/wechat-pay.png" alt="微信赞助" width="240" />
      <br />
      微信赞助
    </td>
    <td align="center">
      <img src="docs/images/sponsor/alipay.jpg" alt="支付宝赞助" width="240" />
      <br />
      支付宝赞助
    </td>
  </tr>
</table>

## 资金看板更新

新版资金工作台把全市场资金采集的目标周期从 90 秒缩短到 **60 秒**。重点跟踪仍按**近 3 分钟主力净增量**排名。刷新周期决定多久重算一次，排名窗口决定比较哪段时间。

| 页面 | 数据来源和更新方式 |
| --- | --- |
| 资金雷达 | 通达信约每 15 秒扫描一次成交额变化。进入跟踪池后，用东财快轨确认主力、超大单净增量。新入池时可能还没有资金基准。 |
| 全市场资金 | 东财主板、创业板盘中后台分页采集，默认每 60 秒启动一轮。完整返回后发布，展示近 3 分钟、5 分钟等窗口。 |
| 重点跟踪 | 在勾选的交易板和价格区间内，排除估算涨停股，取近 3 分钟主力净增量为正的前 8 只。符合条件不足 8 只时不补位。入选后约每 15 秒跟踪。 |
| 我的自选 | 最多 15 只，与雷达和重点跟踪合并去重，共用快轨。正式版继续使用本机原有自选文件。 |
| 板块资金 | 打开时按需采集东财多级行业，约 90 秒一轮。行业分页会增加请求，同业个股复用全市场数据。多级行业有重叠，不能直接相加。 |

### 怎么读资金数字

- **当日主力**是东财当日累计净流入。**近 3 分钟主力**是同一股票当前累计值减去约 3 分钟前的累计值。例如从 −5000 万元变为 −2000 万元，近 3 分钟净流入为 +3000 万元，当天仍净流出 2000 万元。
- **双流入**指约 30 秒内主力和超大单净增量都为正。主力口径已包含超大单，两列不能相加。成交额反映交易活跃度，不能代替资金流向。
- 资金按东财来源时间计算，价格和成交量按通达信接收时间记录。实际跨度可能偏离目标。缺基准、过期或午休跨段不作有效增量，横线表示缺数据，0 表示有效差值为零。换股时带时间的「入选参考」只用于展示。
- **重点观察**要求开盘涨幅严格介于 −1% 和 +1% 之间、现价在当日成交均价的 99% 至 100% 之间，并连续至少两次双流入。按不同资金时间确认，两次窗口可能重叠。标记不改变排名。

- **开盘涨幅**按通达信开盘价相对昨收计算，支持升降序。开盘列按正负标示高开、平开或低开。例如高开 0.3% 仍在重点观察的开盘区间内。
- **放量倍数**比较最近 30 秒与此前 60 秒的每秒成交手数。它和下方「跌停放量」使用的成交额及分段不同。基准成交量为零时不计算倍数。

### 新增四个雷达筛选

| 标签 | 判断条件 |
| --- | --- |
| 跌停放量 | 近 60 秒曾距估算跌停价不超过昨收的 1%，当前不超过 2%。约 30 秒成交额达到 1000 万元，或达到 300 万元且至少为前一段的 3 倍。 |
| 跌停打开 | 近 60 秒观察到从跌停价升到其上方，当前仍高于跌停价。 |
| 资金反转 | 近 60 秒曾靠近跌停，前一段主力增量不为正，最近约 30 秒主力和超大单增量均为正。原有「反转预警」则表示双流入后转为双流出，连续两次双流出可标记「已证伪」。 |
| 再次回封 | 依次观察到跌停、打开、回到跌停，最近一次回到跌停发生在 60 秒内。 |

标签从当前交易板的雷达跟踪池中筛选，可同时出现。跌停价按普通主板 10%、创业板 20% 和昨收估算，跳过可识别的特殊证券。价格快照不能确认封单、排队或成交。新增开盘涨幅排序、重点观察和四种标签均复用已有行情，不单独请求。标记只供观察，不能证明交易者身份或预测收益。

### 更新和请求预算

1. 退出旧服务，下载完整源码包，解压到新目录。按 README 启动新版，刷新浏览器。保留原有运行状态目录，不要同时运行两套采集。
2. 需要降低请求频率时，在「数据源管理 → 全市场资金 → 全市场目标周期（秒）」选择 90 并保存。切换周期后需要重新积累全市场基准。旧配置未指定周期时使用 60 秒。
3. 60 秒模式会增加全市场请求频率。按每页 100 条、约 5000 只股票估算，每轮约 50 次东财请求。快轨约每 15 秒一个合并批次。板块页若返回 495 个行业，每轮另需 5 次请求。新版共享内部滑窗预算，1、10、60、300 秒分别最多 2、18、60、290 次，最小间隔 0.56 秒。触发预算时等待，遇东财 HTTP 403 或 429 至少冷却 300 秒，遵守更长的有效 Retry-After。内部预算不代表服务商许可，网络延迟或保护机制可能延后更新。

## 更多界面预览

<details>
<summary>全市场资金 · 比较近 3 分钟和 5 分钟的主力资金净增量</summary>

![全市场资金榜单按近 3 分钟主力资金净增量排序](docs/images/v0.8.0/market.png)

</details>

<details>
<summary>板块资金 · 查看行业排名和资金走势</summary>

![板块资金榜单和半导体行业的累计净流入曲线、分段变化明细](docs/images/v0.8.0/sectors.png)

</details>

<details>
<summary>个股资金详情 · 点击股票行，对照价格、均价和分段资金</summary>

![选中立讯精密后显示的价格与均价曲线、主力和超大单增量及最近 6 条分段明细](docs/images/v0.8.0/stock.png)

</details>

## 在本机运行新版

使用 Python 3.10 或更高版本。下载源码解压，在项目根目录执行以下命令。已附带编译好的前端，无需安装 Node.js。

**macOS / Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt eltdx==3.3.8
.venv/bin/python daily-stock-analysis/scripts/funds_v2/desktop.py
```

macOS 完成安装后，下次可以直接双击 **daily-stock-analysis/运行实时看板.command**。

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt eltdx==3.3.8
.\.venv\Scripts\python.exe daily-stock-analysis/scripts/funds_v2/desktop.py
```

浏览器打开 [本机资金雷达](http://127.0.0.1:8765/v2/radar)。终端按 Ctrl+C 停止。新版主要在 macOS 验证，Windows 和 Linux 的盘中采集尚未完成同等验证。

- **交易时段**按北京时间工作日 09:30–11:30、13:00–14:57 运行，不用修改电脑时区。当前不会自动排除法定休市日。
- **没有数据时**先检查交易时段和数据源管理。重新启动或切换版本后，需要重新积累短窗。遇到限流请等待冷却，避免反复重启。
- **升级用户**可以沿用原资金自选。保留原目录中的个人文件，更新前先停止旧进程。新版只监听本机，和旧版共用 8765 端口。

## 需要筛选报告或 Docker？

在新版点击「切换旧版」进入原筛选引擎。只用旧版时无需安装 eltdx，macOS 可双击「运行旧版看板.command」。Windows 的「启动工作台.bat」和 Docker 仍使用原工作台。详见[旧版使用指南](旧版使用指南.md)。

## 数据和许可

行情请求会访问第三方服务。采集周期是目标值，网络延迟、接口调整或限流可能造成空窗。请勿在 Issue 或 PR 中附上持仓、自选、回放、配置密钥或原始交易记录。

本项目自有代码采用 [Apache-2.0](LICENSE)。新版依赖单独安装的 [eltdx](https://github.com/electkismet/eltdx/blob/main/LICENSE)，仅供个人非商业学习和数据研究，请遵守其许可及行情服务协议。请勿用于商业服务、生产服务、行情转售或自动交易。看板不下单，不构成投资建议。

[开发与构建](daily-stock-analysis/scripts/funds_v2/README.md) · [贡献指南](CONTRIBUTING.md) · [第三方许可](THIRD_PARTY_NOTICES.md) · [声明](NOTICE)

## GitHub Star History

仓库的 Star 数量和趋势图会随 GitHub 数据自动更新。点击徽章可查看当前 Star 列表，点击趋势图可查看详细历史：

<a href="https://www.star-history.com/?repos=LuQTest%2FBig-A-chovy&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=LuQTest/Big-A-chovy&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=LuQTest/Big-A-chovy&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=LuQTest/Big-A-chovy&type=date&legend=top-left" />
 </picture>
</a>
