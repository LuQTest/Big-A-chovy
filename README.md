# Big-A-chovy · A 股资金工作台

[![Latest release](https://img.shields.io/github/v/release/LuQTest/Big-A-chovy?label=latest%20release&style=flat-square)](https://github.com/LuQTest/Big-A-chovy/releases)
[![GitHub stars](https://img.shields.io/github/stars/LuQTest/Big-A-chovy?style=flat-square&label=stars)](https://github.com/LuQTest/Big-A-chovy/stargazers)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square)](LICENSE)

一只股票刚放量，主力资金也在流入吗？价格离当天均价还有多远？

**先看资金雷达，再看个股和板块。** 雷达用通达信行情找成交额突然放大的股票，再用东方财富的主力、超大单净额核对资金方向。两种数据分开显示，成交额放大本身不能证明资金净流入，也不能识别交易者身份。

[下载 v0.8.0](https://github.com/LuQTest/Big-A-chovy/releases/tag/v0.8.0) · [更新日志](CHANGELOG.md) · [旧版筛选与 Docker](旧版使用指南.md) · [反馈问题](https://github.com/LuQTest/Big-A-chovy/issues)

![资金雷达展示 30 秒成交额异动、主力和超大单净增量，以及所选股票的价格与资金走势](docs/images/v0.8.0/radar.png)

*本文截图均使用模拟行情，仅供演示。*

## 第一次打开

| 想看什么 | 打开哪里 | 数据如何更新 |
| --- | --- | --- |
| 哪些股票刚刚放量 | 资金雷达 | 沪深北 A 股，目标每 15 秒扫描一轮。候选股再查东财资金 |
| 最近几分钟谁在净流入 | 全市场资金 | 主板和创业板，按需约 90 秒采一轮，比较 3 分钟、5 分钟增量 |
| 同行业有哪些股票一起动 | 板块资金 | 打开页面后按需采集行业数据，可下钻查看同业个股 |
| 持续观察短时资金变化 | 重点跟踪 | 从完整榜单中动态选出最多 8 只，跟踪短窗增量 |
| 持续观察自己选的股票 | 我的自选 | 输入代码或点星标，最多 15 只，和重点跟踪合并去重采集 |

点击股票行查看价格、均价和分段资金。新加入的股票要先积累基准。**横线表示缺少可用数据，0 表示有数据但净变化为零。** 扫描延迟时页面保留最近有效价格和时间，过期资金退出异动判断。

举例来说，10:00 的当日主力净流入为 8 亿，10:01:30 为 9 亿，10:03 为 12 亿。此时当日累计为 **12 亿**，近 3 分钟净增 **4 亿**，最近一轮净增 **3 亿**。实际跨度以行情时间为准。

### 更多界面预览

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
