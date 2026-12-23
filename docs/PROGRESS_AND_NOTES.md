# FriesTrader 项目进度与关键结论记录

> 本文档用于记录 `tsiyuk/FriesTrader_IBKR`（分支 `feat/moomoo-multibroker-agy`）的当前进度、实测结果以及关键设计/评估问题的阶段性结论，方便后续复盘回顾。
> （注：本 fork 默认未开启 GitHub Issues / Discussions，因此以受版本控制的 Markdown 文档形式保存在仓库中。）

**最后更新**：2026-12-23

---

## 一、项目当前进度快照

### 1. 已完成的代码里程碑（`feat/moomoo-multibroker-agy`）

| 提交 | 内容 |
| :--- | :--- |
| `4b11fb0` | 多券商解耦 MCP Server：`BrokerAdapter` 抽象与注册表、`MoomooBroker`（`FUTUSG`、paper-first）、`SafetyGuard` 安全护栏、`yfinance` 数据补全与 `trade_log.jsonl` FIFO 盈亏回退、Antigravity 原生规则/技能/插件/配置生成器（`friestrader-agy-setup`） |
| `f7892e3` | 镜像 10 只 IBKR 多头持仓到 `universe.json`（含 `IBKR_Holdings` 列表）与 `paper_seed_positions.json`，并新增严格仅限模拟盘的幂等同步工具 `friestrader-sync-paper`（当前按计划保持模拟盘空仓、仅观察） |
| `7bba041` | 修复 `MoomooBroker.run_scan` 低流动性 OTC 粉单 ADR 霸榜问题（服务端叠加 `AccumulateFilter(VOLUME, days=20)` 与 5 字母 `Y`/`F`/`Q` OTC 过滤）、新增纯标准库 NYSE 交易日历（`src/friestrader/calendar.py`）并在 `clock.py` 与 `get_earnings_results` 中直接计算交易日距今、放宽文档/技能中的 venv 命名约束（兼容 `moomoo_env`），同时在 `FriesTrader` 自选列表中加入 `ANT`（纯多头/规避观察，共 16 只） |
| `8d03fac` | 接入 [`51bodila/quant-trading-math`](https://github.com/51bodila/quant-trading-math)（`qtmath`）第一步：新增可选依赖组 `quant` 与只读、零下单组合相关性及风险体检 CLI `friestrader-risk-check`（`37 / 37` 单元测试全部通过） |

### 2. 本地真实环境验证状态（Windows + WSL2 + Moomoo OpenD + Antigravity Desktop）

- **连通性与 MCP 上线**：
  - Moomoo OpenD（Ubuntu CLI）在 WSL2 正常运行并登录 Moomoo SG 模拟盘账户（`$1,000,000.00` USD 初始现金，0 持仓）；
  - `friestrader-smoke --broker moomoo --symbol AAPL` **8 / 8 通过**；
  - Antigravity 桌面版已连接到 WSL，全局 MCP 配置生效。
- **端到端 Dry-Run 验证**：
  - 已完成 **1 / 10** 轮真实 Phase A + Phase B 端到端演练（2026-12-22，0 下单）；
  - Phase A 产出 `AVGO (high/long)`、`META (medium/long)`、`MSFT (low/avoid)`；
  - Phase B 经确定性脚本 `entry_gate.py` 校验，`AVGO`（高于 20 日均线 `+14.23%`）与 `META`（`+11.51%`）均因超过 `10%` 防追高上限被正常拦截，已写入 `trade_log.jsonl` 与 `trade_log_recent.md`。
- **真实行情组合风险体检（`friestrader-risk-check --broker moomoo --source seed --benchmark QQQM`）**：
  - 数据窗口：`2026-06-26 -> 2026-12-22`（124 个交易日，10 只 IBKR 多头镜像，总市值 `$16,121.49` USD）；
  - 组合指标：日波动率 `1.98%` / 年化波动率 `31.50%`、`Ledoit-Wolf Shrinkage delta = 0.0503`、`Diversification Ratio = 1.40x`、平均两两相关系数 `0.332`、有效独立押注 `4.68 / 10`、最大回撤 `24.50%`、年化夏普 `-0.38`（`rf=4.0%`）、相对 `QQQM` Beta `1.05` / CAPM 年化 Alpha `-0.81%`；
  - 尾部风险（95% 1 日）：VaR `$526.26 (3.26%)`、ES `$659.96 (4.09%)`（均在 `5.0%` 日亏损红线内，但 ES 距红线较近）；
  - 主要结构发现：
    - `GOOG`（权重 `35.48%` → 风险 `32.31%`）、`AVGO`（权重 `21.71%` → 风险 `29.06%`）、`QQQM`（权重 `22.22%` → 风险 `17.43%`）三者合计贡献 **78.8%** 风险；
    - `CRWV`（权重 `3.57%`，年化波动 `112.13%`，Beta `2.98`）+ `OKLO`（权重 `2.53%`，年化波动 `87.30%`，Beta `2.13`）仅占 **6.1%** 资金却贡献 **13.0%** 风险，主导协方差第一主成分（`PC1 = 58.9%`）；
    - 防御仓 `XLU (2.67%) + GLDM (2.21%) + SLV (0.46%)` 合计风险贡献不到 **0.9%**；
    - `GLDM` 与 `SLV` 样本相关系数高达 `+0.910`（收缩后 `+0.768`），若目标为对冲科技波动，`GLDM`（Beta `0.36`）比 `SLV`（Beta `0.88`）更纯粹。

### 3. 推荐定时任务配置（新加坡本地笔记本友好）

使用桌面版 Antigravity 的 **`/automation`**（持久化于 `~/.gemini/config/sidecars/`，需开启 `Prevent sleep` 与 `Keep in menu bar`），按美中时区 `CRON_TZ=America/Chicago` 自动适配冬夏令时，并内置 `is_nyse_trading_day` 美股休市日自动跳过：

| 阶段 | Cron 表达式 | 对应新加坡时间（夏令时 / 冬令时） | 建议模型档位 |
| :--- | :--- | :--- | :--- |
| **Phase A**（开盘前 1 小时筛选） | `CRON_TZ=America/Chicago 35 7 * * 1-5` | 周一至周五 `20:35` / `21:35` | `Pro` |
| **Phase B**（开盘后 5 分钟复核与演练） | `CRON_TZ=America/Chicago 35 8 * * 1-5` | 周一至周五 `21:35` / `22:35` | `Flash`（切实盘建议 `Pro`） |

### 4. 安全红线现状

- `scripts/*.py`（7 个原始确定性风控脚本）：**0 修改**；
- `risk_rules.json`：`execution.mode == "dry_run"`，`broker.environment == "paper"`；
- 环境变量门控：`FRIESTRADER_ALLOW_PAPER_ORDERS=false`，`FRIESTRADER_ALLOW_LIVE_ORDERS=false`。

---

## 二、关键问题结论留档（供后续复盘）

### 问题 1：我们的仓库目前可以“推荐股票”吗？

- **结论**：**可以**——它每天都能产出带基本面研究、财报核验、反证分析与风控门控的做多/规避提案（`pending_proposals.jsonl` + `trade_log_recent.md`），但它是一套**纪律化的右侧多头趋势波段系统**，不是泛泛的“拍脑袋荐股工具”。
- **候选来源**：
  1. `universe.json` 中 `FriesTrader` 列表的 **16 只观察股**（10 只 IBKR 多头镜像 + 5 只大盘科技 + `ANT` 纯观察）；
  2. `MoomooBroker.run_scan` 每日从美股全市场扫出的 **最多 5 只高流动性异动新票**（已过滤低量 OTC 粉单）。
- **边界与约束**：
  - 纯多头右侧策略：要求站上 200 日均线，且开盘价不高于 20 日均线 `10%`；不推左侧抄底股，也不做空；
  - 默认补充扫描名额为 `supplementary_scan_max_candidates = 5`，若想扩大发现面可调整该值或扩充 `universe.json`；
  - 所有输出仅供研究与模拟演练参考，不构成投资建议。

### 问题 2：我们现在加入的 `quant-trading-math`（`qtmath`）对目前有用吗？

- **结论**：**分场景**——对当前**人工持仓诊断与加仓前风险预演立刻有用**；对**全自动 Phase A / Phase B 主流程尚未自动生效**。
- **立刻有用的部分**：
  - `friestrader-risk-check` 已直接揭示真实 IBKR 持仓的隐形高波动风险源（`CRWV`/`OKLO`）、防御仓过薄以及 `GLDM`/`SLV` 高度重叠，这些单看券商 App 持仓页难以察觉；
  - 后续 Phase A 给出新做多提案时，买入前可用 `--symbols` 快速预估加入新标的后的相关性、主成分集中度及 95% VaR/ES 变化。
- **尚未发挥威力的部分**：
  - 遵循「先不动交易核心」的原则，目前 `friestrader-risk-check` 仅是独立只读体检 CLI，**不会**在 Phase B 自动拦截高相关标的；
  - `qtmath` 另一半核心能力 `qtmath-check`（夏普 t 统计量、PSR / DSR 防过拟合检验、MinTRL 所需样本长度）需要等定时任务积累 **30–60 个交易日** 的真实日收益序列后才能真正发挥作用。
- **工程约束**：
  - 不将 `qtmath-mcp` 的 150 个工具直接挂入日常交易会话（避免撑大上下文并诱导模型绕开 7 个 `scripts/*.py`），而是按需封装为聚焦的只读 CLI / 模块。

---

## 三、后续演进路线图

- [ ] **阶段 1（当前）**：通过桌面版 `/automation` 每日定时跑通 **10+ 个交易日 `dry_run`**（当前进度 `1 / 10`），积累真实 `trade_log.jsonl` 与 `trade_log_recent.md`；每周顺手跑一次 `friestrader-risk-check` 监控组合风险集中度。
- [ ] **阶段 2（切模拟盘下单前）**：落地 `quant-trading-math` 第二步：
  - 在 `review_equity_order` 中加入 `spread_bps` 盘口点差预警；
  - 在 `trade_log.jsonl` 复盘中加入 `implementation_shortfall` 滑点统计；
  - 积累 30–60 天收益序列后，接入 `qtmath-check` 做 PSR / DSR 统计显著性体检。
- [ ] **阶段 3（可选扩展）**：
  - 编写完全独立的**离线机械骨架回测工具**（不碰 `scripts/*.py`，避免 LLM 历史记忆带来的未来函数）；
  - 如需 24×7 彻底免开笔记本，可迁移至新加坡 Linux VPS（Ubuntu CLI OpenD + `agy` CLI，配合桌面版 `Connect over SSH`）；
  - 未来按 [`docs/ADDING_A_BROKER.md`](ADDING_A_BROKER.md) 扩展 IBKR Pro、Webull SG 或 Longbridge SG 适配器。
