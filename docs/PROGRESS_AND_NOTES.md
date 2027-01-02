# FriesTrader 项目进度与关键结论记录

> 本文档用于记录 `tsiyuk/FriesTrader_IBKR`（分支 `feat/moomoo-multibroker-agy`）的当前进度、实测结果以及关键设计/评估问题的阶段性结论，方便后续复盘回顾。
> （注：本 fork 默认未开启 GitHub Issues / Discussions，因此以受版本控制的 Markdown 文档形式保存在仓库中。）

**最后更新**：2026-12-28

---

## 一、项目当前进度快照

### 1. 已完成的代码里程碑（`feat/moomoo-multibroker-agy`）

| 提交 | 内容 |
| :--- | :--- |
| `4b11fb0` | 多券商解耦 MCP Server：`BrokerAdapter` 抽象与注册表、`MoomooBroker`（`FUTUSG`、paper-first）、`SafetyGuard` 安全护栏、`yfinance` 数据补全与 `trade_log.jsonl` FIFO 盈亏回退、Antigravity 原生规则/技能/插件/配置生成器（`friestrader-agy-setup`） |
| `f7892e3` | 镜像 10 只 IBKR 多头持仓到 `universe.json`（含 `IBKR_Holdings` 列表）与 `paper_seed_positions.json`，并新增严格仅限模拟盘的幂等同步工具 `friestrader-sync-paper`（当前按计划保持模拟盘空仓、仅观察） |
| `7bba041` | 修复 `MoomooBroker.run_scan` 低流动性 OTC 粉单 ADR 霸榜问题（服务端叠加 `AccumulateFilter(VOLUME, days=20)` 与 5 字母 `Y`/`F`/`Q` OTC 过滤）、新增纯标准库 NYSE 交易日历（`src/friestrader/calendar.py`）并在 `clock.py` 与 `get_earnings_results` 中直接计算交易日距今、放宽文档/技能中的 venv 命名约束（兼容 `moomoo_env`），同时在 `FriesTrader` 自选列表中加入 `ANT`（纯多头/规避观察，共 16 只） |
| `8d03fac` | 接入 [`51bodila/quant-trading-math`](https://github.com/51bodila/quant-trading-math)（`qtmath`）第一步：新增可选依赖组 `quant` 与只读、零下单组合相关性及风险体检 CLI `friestrader-risk-check`（`37 / 37` 单元测试全部通过） |
| `41dd870` | 新增本进度与设计复盘文档 `docs/PROGRESS_AND_NOTES.md` |
| `c31ea5b` / `5fb82cd` | 接入 4 个免费公开 Substack RSS 专栏（`substack_feeds.json` + `friestrader-substack` CLI + 只读 MCP `get_substack_posts`），并修复 `Read more` 付费墙预览截断与副标题回退 |
| `f23c063` | Watchlist 将 `QQQM` 替换为 `QQQ` 并新增 `SOXX`、`SPY`（核心观察池扩至 **18 只**，`IBKR_Holdings` 保持原 10 只）；Substack 升级为 `strict / soft / broad` 中英文软匹配与 8 大主题/行业类别筛选 |
| `feca937` | 新增严格仅限模拟盘的 **$30,000 虚拟本金预算**（`broker.paper_capital_usd`）与可配置仓位分档（`position_sizing.conviction_tier_pct`），`live` 环境强制忽略，`review_equity_order` 增加 `INSUFFICIENT_PAPER_BUDGET` 硬拦截 |
| `bb2eaab` / `61826ac` | 将 `get_substack_posts` 必调与汇报模板正式写入 `PHASE_A_TASK.md`；上线 **Research Idea Inbox**（`research_inbox.jsonl` + `friestrader-idea` + 只读 MCP `get_research_inbox` + `friestrader-idea-triage` 技能，支持 GitHub Secret Gist / Telegram 手机转发），已录入 `CRL`（实验猴 NHP 供应链）与 `TSM`（AI 代工瓶颈及 1/14 财报观察） |
| `94a863a` | 为只读 `friestrader-risk-check` 新增 **Rob Carver 波动率定仓对照表**（含 10% 无交易缓冲带与单日 1σ 美元风险对比）及 **`^VIX / ^VIX3M` 期限结构尾部风险监控** |
| 本次提交 | 经人工确认下调 `universe.min_avg_daily_volume` 至 `500,000`（并修复 `MoomooBroker.run_scan` 优先读取该字段）、将默认委托切换为保护限价 **`limit_collar`（±30 bps）**、启用仅限模拟盘的 Phase B 自动下单门控（`execution.mode = "live"` + `broker.environment = "paper"` + `friestrader-agy-setup --skip-dry-run-cycle-check` + `broker_health()` 门控遥测）；实盘 `live` 仍保持 10 天无旁路硬锁定 |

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
- `risk_rules.json`：`execution.mode == "live"`（仅限模拟盘，`broker.environment == "paper"`）、`broker.default_order_type == "limit_collar"`（±30 bps）、`universe.min_avg_daily_volume == 500000`、`execution.dry_run_min_cycles_before_live == 10`；
- 环境变量门控：默认配置与 `.env.example` 保持 `FRIESTRADER_ALLOW_LIVE_ORDERS=false` 与 `FRIESTRADER_ALLOW_PAPER_ORDERS=false`；本地模拟盘由人工执行 `friestrader-agy-setup --target global --allow-paper-orders --skip-dry-run-cycle-check` 开启（实盘绝不允许跳过 10 天门禁）。

---

## 二、关键问题结论留档（供后续复盘）

### 问题 1：我们的仓库目前可以“推荐股票”吗？

- **结论**：**可以**——它每天都能产出带基本面研究、财报核验、反证分析与风控门控的做多/规避提案（`pending_proposals.jsonl` + `trade_log_recent.md`），但它是一套**纪律化的右侧多头趋势波段系统**，不是泛泛的“拍脑袋荐股工具”。
- **候选来源**：
  1. `universe.json` 中 `FriesTrader` 列表的 **22 只观察股**（上限 `watchlist_max_candidates = 30`；IBKR 多头镜像中 `QQQM` 换为 `QQQ`，含 `SOXX`/`SPY`、`5` 只大盘科技、`ANT` 纯观察，以及新增的 `MU`/`U`/`SPCX`/`LITE`）；
  2. `MoomooBroker.run_scan` 每日从美股全市场扫出的 **最多 5 只高流动性异动新票**（已过滤低量 OTC 粉单）；
  3. `research_inbox.jsonl` 中未过期的外部研究线索（可配置上限 `universe.research_inbox_max_candidates = 15`，最高 `30`，标记 `source="research_inbox"`，零特权照样过所有机械过滤；目前已录入 `PLTR`/`BE`/`MRNA`/`TSM`/`CRL`）。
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

### 问题 3：为什么目前开仓比例是固定 3 档？能升级成 Rob Carver 波动率定仓吗？

- **为什么原版是固定 3 档（`high 20% / medium 12% / low 6%`）**：
  1. 防止 LLM 每次输出任意小数点产生随机漂移、难以复盘审计；
  2. 职责解耦：LLM 只做定性研究分级，算钱交由确定性 `scripts/position_sizing.py`；
  3. 兼顾整股交易与低换手成本（\$30k 资金下 `low` 档仍有 \$1,800，且已有 `10%` 加仓缓冲带）。
- **最正统的升级方式**：不是让 LLM 直接报小数，而是保持 LLM 输出 3 档不变，在确定性层叠加**波动率缩放**（`tier_pct × ref_vol / stock_vol`，上限仍卡在 `max_position_pct`），与仓库现有的 `stop_loss.mode = "volatility_scaled"` 同源。
- **落地节奏**：
  - **Stage 1（已上线，只读零风险）**：在 `friestrader-risk-check` 中并排展示固定金额 vs 波动率定仓参考（`--capital-usd 30000 --ref-vol 0.30`）、单日 1σ 美元风险对比、10% 无交易缓冲带动作（`HOLD(buf)/ADD/TRIM`）以及 `^VIX / ^VIX3M` 期限结构尾部风险监控。
  - **Stage 2（可选，待 dry_run 验证后）**：在 `risk_rules.json` 增加 `position_sizing.mode = "fixed_tier" | "volatility_scaled"` 开关，把波动率定仓正式接入 Phase B。

---

## 三、后续演进路线图

- [ ] **阶段 1（当前）**：通过桌面版 `/automation` 每日定时跑通 **10+ 个交易日 `dry_run`**，积累真实 `trade_log.jsonl` 与 `trade_log_recent.md`；每周顺手跑一次 `friestrader-risk-check --broker moomoo --source seed --capital-usd 30000` 监控组合风险集中度、波动率定仓参考及 VIX 期限结构。
- [x] **研究记忆与运维（2027-01-01）**：新增只追加的决策日志 `journal/decisions-YYYY-MM.jsonl`（Phase A 每日全量候选 + `latest_close` 参考价 + 配置哈希 + 当日活跃 research inbox），分支感知的 `friestrader.git_sync`（修复 Phase B 推送 `HEAD:main` 的 exit 128），以及只读的 `friestrader.heartbeat`（漏跑 / 未推送 / 未提交告警）。
- [ ] **下一步（积累 10–20 个交易日 journal 后）**：只读复盘报告——按 `rejected` / `no_signal` / `avoid` / `long` / 被 gate 拦截 / research inbox 来源分桶，统计决策后 5 / 20 个交易日收益 vs QQQ。
- [x] **Step 2 信号事件研究（2027-01-02，只读）**：`friestrader-signal-study`（`src/friestrader/signal_study.py`）用 2 年日线 + Nasdaq-100 对照池，衡量各信号触发后 5/10/20 日相对 QQQ 的表现，`entry_gate.py` 原样调用。结论见 [`docs/research/signal_study_2026-12-31.md`](research/signal_study_2026-12-31.md)：信号整体相对基线无可靠增量（285 个差值检验仅 10 个显著，低于随机预期 14 个）；entry_extension 拦截的多为后续继续上涨的动量股、entry_price_gap 拦截显著降低回撤（均为待前瞻验证的假设）；约 20% 放量信号来自四巫日。**未改任何阈值。**
- [x] **影子账本 + 四巫日标注（2027-01-02，只读）**：`friestrader-shadow-book`（`src/friestrader/shadow_book.py`）从 `trade_log.jsonl` 已有的 `risk_check` 行重建 通过 / 被门控拦截 / 名额不足 等候选，按决策日开盘 → 5/10/20 个交易日后收盘对比 QQQ，未到期的标 pending；Phase B 的拦截行新增 `blocking_condition` / `fresh_ask` / `gap_pct` 等结构化字段（照抄 `entry_gate.py` 输出）。`friestrader.clock` 新增 `is_quad_witching`，Phase A 对四巫日放量只做标注（不改阈值和打分）。约 20 个交易日后首次有成熟样本。
- [ ] **阶段 2（切模拟盘下单前）**：落地 `quant-trading-math` 第二步与可选波动率定仓开关：
  - 在 `review_equity_order` 中加入 `spread_bps` 盘口点差预警；
  - 在 `trade_log.jsonl` 复盘中加入 `implementation_shortfall` 滑点统计；
  - 积累 30–60 天收益序列后，接入 `qtmath-check` 做 PSR / DSR 统计显著性体检；
  - 视实测效果决定是否开启 `position_sizing.mode = "volatility_scaled"`。
- [ ] **阶段 3（可选扩展）**：
  - 编写完全独立的**离线机械骨架回测工具**（不碰 `scripts/*.py`，避免 LLM 历史记忆带来的未来函数）；
  - 如需 24×7 彻底免开笔记本，可迁移至新加坡 Linux VPS（Ubuntu CLI OpenD + `agy` CLI，配合桌面版 `Connect over SSH`）；
  - 未来按 [`docs/ADDING_A_BROKER.md`](ADDING_A_BROKER.md) 扩展 IBKR Pro、Webull SG 或 Longbridge SG 适配器。
