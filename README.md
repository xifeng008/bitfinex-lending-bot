# Bitfinex 绿叶放贷机器人 🍃

自动在 Bitfinex funding（放贷）市场挂单的机器人，部署在 GitHub Actions 上 24 小时运行。每个长跑作业约 340 分钟（约 5.7 小时），期间每 60 秒检查一次市场和挂单，作业结束时自动排队下一轮长跑。

**当前只启用 USDT**（API 币种代码 `UST`），USD 已关闭（`enabled: false`）。

**公开只读看板**：<https://xifeng008.github.io/bitfinex-lending-bot/>

机器人只会提交、撤销放贷挂单，以及尝试收回利率低于下限的「未使用」贷款（`auth/w/funding/offer/submit`、`auth/w/funding/offer/cancel`、`auth/w/funding/close`）。**不会提现、转账，也不会做现货交易。** 已被借走、正在生息的贷款不会被改动。

---

## 公开看板

地址：<https://xifeng008.github.io/bitfinex-lending-bot/>

- **已适配 PC 与移动端**：屏幕宽度 ≥ 960px 时，导航「总览 / 明细」位于顶部栏，版心按 1320px 居中，明细页左右双栏展示；窄屏时保持底部 Tab 栏和单列排版。
- **只有两个视图**：
  - **总览**：资金钱包总额与分配（放贷中 / 挂单中 / 闲置）、在贷年化、窗口实领、总收益与账面收益、收益详情（每日实领折线图默认近 14 日，每日收益表默认近 7 日，可用日期筛选查看其他时间段，下载 CSV 导出当前表格）。
  - **明细**：放贷中、逐笔明细表、挂单等待成交、运行记录。
- **没有前端设置页，也没有密码校验**：页面只能查看，不能修改任何参数。要调整策略请直接修改仓库里的 `config.json`（见「配置说明」）。
- **刷新机制**：前端每 15 秒读取一次按 UTC 分钟命名的 `live/YYYYMMDDHHMM.json` 快照，绕开 `data.json` 约 10 分钟的 CDN 缓存；切回标签页或点「刷新」也会立即拉取。页面显示「数据更新于 …（N 秒/分钟前）GMT+8」，快照超过约 4 分钟未更新时提示「数据可能已过时」。
- **公开数据**：仓库和看板都是公开的，任何人都看得到钱包余额、收益、放贷仓位和运行日志。导出的 `data.json` 只包含 `generated_ms`、`currencies`、`runs` 三个字段，不含 API 密钥或配置。

---

## 放贷策略

所有利率单位都是**日利率 %**，例如 0.026 = 0.026%/日 ≈ 年化 9.49%。

### 每轮流程

长跑模式下每 60 秒执行一轮，单次模式只执行一轮：

1. **读取牌价 FRR**：从公开接口 `GET /v2/ticker/fUST` 取第一项 FRR，换算成日利率%（FRR × 100），作为本轮新挂单的起始价，且不低于 `min_daily_rate_pct`。FRR 取不到时，退回 `config.json` 里的 `preferred_daily_rate_pct`，再不行就用下限。
2. **检查未使用贷款**：利率低于 `min_daily_rate_pct` 的未使用贷款（已被撮合但借款方尚未取用）会尝试收回并重挂；已被借走生息的贷款（credits）不动。交易所拒绝收回时，这笔贷款 6 小时内不再重试。
3. **调整已有挂单**：按挂单年龄计算阶梯目标价。当前利率比目标价高出超过 `reprice_tolerance_pct`（0.5%）时撤单重挂，新单继承原单的年龄、起始价和到达下限的时间。
4. **处理零头**：可用余额在 `min_dust_consolidate_size` 与 `min_offer_size` 之间、且有未成交挂单时，撤回最新一笔挂单，把零头并进去重挂。
5. **挂出新资金**：可用余额减去 `reserve_amount`，若设置了 `max_lend_amount` 还会受总上限约束；然后按约 500 UST 一笔拆分挂出。

### 利率：以 FRR 起挂，按时间阶梯降价

| 阶段 | 规则 |
|---|---|
| 起始 | 新挂单挂在当前牌价 FRR（不低于 0.026%/日） |
| 阶梯降价 | 卖不出去时，每 `rate_step_minutes` = 120 分钟（2 小时）降 `rate_step_pct` = 0.001%/日 一档；每次撤单重挂最多降一档 |
| 正常下限 | 降到 `min_daily_rate_pct` = 0.026%/日 后停住，不会越过 |
| 绝对下限 | 在 0.026%/日 上挂满 `floor_hold_minutes` = 1440 分钟（24 小时，从到达 0.026 时开始计时）仍未成交，再降一档到 `absolute_min_daily_rate_pct` = 0.025%/日；**绝不低于 0.025%/日** |

已有挂单的阶梯从它自己出生时的起始价往下算，不会因为之后 FRR 波动被整体抬回去。只有利率确实被向上调整时，才会重置起始价和计时。

### 天期：按挂单自身日利率分档

| 挂单日利率 | 天期 |
|---|---|
| ≥ 0.03%/日 | 30 天 |
| 0.024%/日 ≤ 利率 < 0.03%/日 | 7 天 |
| < 0.024%/日 | 2 天 |

程序硬性把天期限制在 2～30 天之间（`MIN_PERIOD_DAYS = 2`、`MAX_PERIOD_DAYS = 30`），`max_period_days` 设得更大也会被压回 30。

### 金额：每笔约 500 UST

`num_ladder_steps = 1` 时按 `max_offer_size = 500` 拆分：笔数 = ⌈可挂资金 ÷ 500⌉，再保证每笔不低于 `min_offer_size = 150`。金额一律向下取整到 0.01。例如 1,200 UST 拆成 3 笔 400，700 UST 拆成 2 笔 350。

### 零头并单与重启

- **并单门槛**：`min_dust_consolidate_size = 5.0`。可用余额低于 5 UST 的取整残留不会触发撤单，避免把已经降价的挂单打回 FRR。
- **并单间隔**：同一币种两次并单至少间隔 `consolidate_dust_minutes`（未配置时默认 45 分钟）。进程刚启动、第一次看到零头时只开始计时，本轮不撤单。
- **保留降价进度**：并单重挂时，合并后的挂单沿用被撤挂单当时的利率、年龄、起始价和到达下限的时间，不会跳回 FRR。
- **跨长跑续上计时**：长跑作业切换进程后，机器人用交易所记录的挂单创建时间恢复年龄和到达下限的时间，2 小时降价和 24 小时下限计时不会被清零。

### 已成交贷款

已被借走、正在生息的贷款（credits）机器人不会收回或改动。放贷一旦成交，就按约定天期持有到期后回流。

### 暂停

把 `config.json` 顶层的 `paused` 改成 `true` 后，机器人每轮只撤销所有未成交挂单，不再挂新单；已经成交的放贷按原天期到期回流。改回 `false` 即恢复。

### 请关闭 Bitfinex 原生自动放贷

Bitfinex 的 Auto-Renew 会用利率 0（跟随 FRR）把整笔余额挂出去，和机器人争用同一笔资金。代码不会通过 API 开关 Auto-Renew，请在 Bitfinex 网页的放贷设置里手动关闭。

---

## 配置说明

所有参数都在仓库根目录的 [`config.json`](https://github.com/xifeng008/bitfinex-lending-bot/blob/master/config.json)。

**运行中热生效**：长跑作业每 `publish_every_minutes`（2 分钟）重新读取工作目录里的 `config.json`，并在发布看板前执行 `git fetch origin master` 后只更新 `config.json`。所以直接在 GitHub 上编辑并提交 `config.json`，通常几分钟内就会生效。修改 Python 代码则要等下一轮长跑作业重新检出代码才会生效。

### 顶层字段

| 字段 | 当前值 | 说明 |
|---|---|---|
| `_說明` | （说明文字） | 策略备注，程序不读取 |
| `paused` | `false` | 全局暂停：撤销未成交挂单，不再挂新单 |
| `loop_interval_seconds` | `60` | 长跑模式每隔多少秒检查一次 |
| `publish_every_minutes` | `2` | 长跑中每隔多少分钟重读配置、写本地看板并请求刷新公开站 |

### 各币种字段（`currencies.UST` 与 `currencies.USD`）

| 字段 | 当前值 | 说明 |
|---|---|---|
| `enabled` | UST `true`，USD `false` | 是否启用该币种 |
| `min_offer_size` | `150` | 最小挂单金额（Bitfinex 对 USD/UST 的下限为 150） |
| `max_offer_size` | `500` | 单笔挂单目标上限，约 500 一笔 |
| `num_ladder_steps` | `1` | `1` 表示按约 `max_offer_size` 拆分；大于 1 时启用旧的阶梯拆分方式 |
| `preferred_daily_rate_pct` | `0.026` | 仅在 FRR 取不到时作为起始价的后备，且不低于 `min_daily_rate_pct` |
| `rate_step_pct` | `0.001` | 每档降价的日利率幅度 |
| `rate_step_minutes` | `120` | 相邻两档之间的最短间隔（分钟） |
| `min_daily_rate_pct` | `0.026` | 正常利率下限 |
| `floor_hold_minutes` | `1440` | 在正常下限挂满多少分钟后，才允许再降到绝对下限 |
| `absolute_min_daily_rate_pct` | `0.025` | 绝对利率下限 |
| `reprice_tolerance_pct` | `0.5` | 当前利率比目标价高出多少 % 才撤单重挂 |
| `max_period_days` | `30` | 天期上限，程序硬性不超过 30 |
| `consolidate_dust` | `true` | 是否启用零头并单 |
| `min_dust_consolidate_size` | `5.0` | 触发零头并单所需的最小可用余额；低于此值的残留不并单 |
| `reserve_amount` | `0` | 留在钱包里不挂出的金额 |
| `max_lend_amount` | `0` | 最大放贷总额（生息中 + 未使用 + 挂单中），`0` 表示不限 |
| `markets` | `[30]` | 读取成交带时参考的天期市场 |
| `band_hours` | `1` | 成交带回看的小时数 |
| `start_percentile` / `floor_percentile` / `decay_minutes` / `rung_spread_percentile` | `90` / `40` / `90` / `5` | 旧的成交带分位定价参数；当前 FRR 阶梯策略下不再决定挂单利率 |
| `fast_fill_share` | `0` | 新资金分配到较短天期市场的比例，`0` 表示不分配 |
| `switch_to_short_after_minutes` | `0` | 长天期挂单闲置多久后改挂短天期，`0` 表示关闭 |
| `spike_percentile` / `spike_lookback_hours` | `90` / `168` | 旧的「尖峰锁仓」参数，当前天期只按挂单自身利率分档，不再使用 |

另外，代码还支持可选字段 `consolidate_dust_minutes`（零头并单的最短间隔，默认 45），当前 `config.json` 没有写这个字段。

---

## GitHub Actions 部署

### 所需 Secrets

仓库 → Settings → Secrets and variables → Actions：

| 名称 | 用途 |
|---|---|
| `BFX_API_KEY` | Bitfinex API Key |
| `BFX_API_SECRET` | Bitfinex API Secret |

`GITHUB_TOKEN` 由 Actions 自动提供，不需要手动配置。建议 API 密钥只勾选 Margin Funding 的读取权限和挂单 / 撤单 / 收回权限，不要勾选提现或交易权限。

### `Bitfinex Lending Bot`（`.github/workflows/lending-bot.yml`）

- **触发**：定时 `*/15 * * * *`（GitHub 定时任务经常延迟），以及手动 `workflow_dispatch`。手动触发可填 `dry_run`（默认 `false`）和 `loop_minutes`（默认 `0`，即只跑一轮）。
- **长跑时长**：定时触发固定 `LOOP_MINUTES=340`；手动触发按 `loop_minutes`。作业超时上限 358 分钟。
- **权限**：`contents: read`、`pages: write`、`id-token: write`、`actions: write`（用于派发看板刷新）。
- **并发**：`concurrency: lending-bot`，`cancel-in-progress: false`，同一时间只有一个放贷作业在跑。
- **长跑中的发布**：设置了 `PUBLISH_IN_LOOP=1` 和 `TRIGGER_PAGES_ON_CHANGE=1`。挂单、在贷或钱包发生变化时，或到达 `publish_every_minutes` 间隔时，机器人会写本地看板、拉取远程 `config.json`，并派发 `Pages Dashboard` 刷新公开站。
- **作业结束**：无论成功失败都会再生成一次看板并部署到 GitHub Pages，方便在看板上看到错误日志。
- **自动接力**：作业结束时，如果没有被取消、且没有已排队的放贷作业，会用 `gh workflow run lending-bot.yml --ref master -f loop_minutes=340 -f dry_run=false` 排队下一轮 340 分钟长跑，避免依赖不稳定的定时触发。

### `Pages Dashboard`（`.github/workflows/pages-dashboard.yml`）

- **触发**：定时 `*/5 * * * *` 兜底刷新，以及 `workflow_dispatch`（由放贷长跑派发，可带上最新一笔运行记录）。
- **权限**：构建作业为 `contents: read`、`pages: write`、`id-token: write`；部署作业额外有 `contents: write` 和 `actions: write`，用于卡住时的恢复。
- **并发**：`concurrency: pages-dashboard`，`cancel-in-progress: true`。
- **内容**：只读取账户并重新生成看板，不执行放贷。
- **部署后核对**：部署完成后运行 `lending.pages_verify`，检查公开站的 `generated_ms` 是否跟上本次构建。如果确认公开站卡住，会创建一个空提交并重新派发本工作流（仓库里那些 `pages: empty commit` 提交就是这样来的）。

---

## 目录结构

```
.
├── README.md
├── config.json                           # 放贷参数
├── requirements.txt / pyproject.toml / pytest.ini
├── .github/workflows/
│   ├── lending-bot.yml                   # 放贷长跑，结束时排队下一轮
│   └── pages-dashboard.yml               # 刷新并部署公开看板
└── src/
    ├── lending/
    │   ├── bfx.py                        # REST 客户端、字段常量、天期上下限、.env 读取
    │   ├── pricing.py                    # 定价纯函数：FRR 阶梯降价、拆单、天期分档
    │   ├── bot.py                        # 挂单编排、零头并单、长跑循环、拉取远程配置
    │   ├── publish.py                    # 生成 dashboard/（data.json、live/ 快照、前端文件）
    │   ├── pages_sync.py                 # 检测账面变化并派发 Pages Dashboard
    │   ├── pages_verify.py               # 部署后核对公开站是否更新，卡住时恢复
    │   ├── dashboard.py + dashboard.html # 本机只读看板（http://localhost:8899）
    ├── tests/                            # 单元测试
    ├── tools/
    │   ├── backtest.py                   # 用公开 K 线做策略回测
    │   └── export_history.py             # 导出历史账务到 history/（已 gitignore）
    └── web/                              # 公开看板前端源码
        ├── index.html
        ├── css/app.css
        └── js/app.js
```

`dashboard/` 是本地和 CI 的构建输出，已加入 `.gitignore`，不会提交。

---

## 本地运行与测试

需要 Python 3.11 及以上。

```bash
pip install -r requirements.txt
```

在仓库根目录创建 `.env`（已 gitignore）：

```
BFX_API_KEY=你的key
BFX_API_SECRET=你的secret
DRY_RUN=1
```

运行机器人：

```bash
# 只跑一轮；DRY_RUN=1 只打印将要执行的动作，不会真正下单或撤单
PYTHONPATH=src python3 -m lending.bot

# 本机长跑 5 分钟
DRY_RUN=1 LOOP_MINUTES=5 PYTHONPATH=src python3 -m lending.bot
```

本地看板：

```bash
# 生成本地 dashboard/（前端 + data.json + live/ 快照），再用任意静态服务器打开
PYTHONPATH=src python3 -m lending.publish
python3 -m http.server -d dashboard 8000

# 或者启动本机只读看板，直接从 Bitfinex API 读取数据：http://localhost:8899
PYTHONPATH=src python3 -m lending.dashboard
```

测试：

```bash
PYTHONPATH=src python3 -m pytest -q src/tests
```

工具：

```bash
# 回测（第一次会下载公开 K 线并缓存到 .cache/）
PYTHONPATH=src python3 src/tools/backtest.py
PYTHONPATH=src python3 src/tools/backtest.py --grid

# 导出历史账务到 history/
PYTHONPATH=src python3 src/tools/export_history.py UST
```

`backtest.py` 模拟的是早期的成交带分位策略，结果不能代表当前 FRR 阶梯策略的收益。

---

## 风险提示

- 本项目按现状提供，不构成任何投资建议。放贷利率随市场变化，成交和收益都不保证。
- 放贷资金借出后要等到期才能收回，天期最长 30 天；交易所本身也存在平台风险。
- 看板和运行日志是公开的，请不要把 API 密钥或任何私密信息写进仓库。
