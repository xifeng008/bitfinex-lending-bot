# Bitfinex 绿叶放贷机器人 🍃

自动在 Bitfinex funding（放贷）市场挂单的机器人，部署在 GitHub Actions 上 24 小时运行。每个长跑作业约 340 分钟（约 5.7 小时），期间每 60 秒检查一次市场和挂单，作业结束时自动排队下一轮长跑。

**USDT 与 USD 均已启用**（USDT 的 API 币种代码为 `UST`），两者各自独立运行，全部资金都按 **100% 主仓** 处理（狙击仓已取消）。

**公开只读看板**：<https://xifeng008.github.io/bitfinex-lending-bot/>

机器人只会提交、撤销未成交的放贷挂单（`auth/w/funding/offer/submit`、`auth/w/funding/offer/cancel`）。**不会提现、转账，也不会做现货交易。** 已撮合的贷款一律不动：已被借走、正在生息的贷款（credits）和已撮合但尚未被取用的贷款（未使用 loans）都不会被收回或关闭。

---

## 公开看板

地址：<https://xifeng008.github.io/bitfinex-lending-bot/>

- **已适配 PC 与移动端**：顶部栏提供「总览 / 仓位 / 收益」三个模块切换和「全部 / USDT / USD」币种切换，另有浅色/深色主题与金额隐藏按钮；窄屏时模块切换排成一整行，内容单列展示。
- **三个模块**：
  - **总览**：资金钱包总额与分配（放贷中 / 挂单中 / 闲置）、预计明日收益与实际收益、在贷年化与实际年化、窗口实领、总收益与账面收益，以及 Bitfinex 公开牌价 FRR 卡片（PC 上位于右侧：「全部」视图并排对比 USDT 与 USD 的 FRR、在贷加权、相对 FRR、在贷金额、挂单 / 闲置和 FRR 可借量；单币种视图显示该币种 FRR、年化、在贷加权对比和起挂规则）。
  - **仓位**：在贷仓位按利率分组（可展开逐笔），可切换查看挂单等待成交，并显示到期分布。
  - **收益**：收益详情，每日实领趋势图默认近 14 日（可切换 7 日 / 30 日 / 全部，以及折线 / 柱状 / 累计），每日收益表默认近 7 日，可用快捷筛选或日期筛选查看其他时间段，并可下载 CSV 导出当前表格。
- **没有前端设置页，也没有密码校验**：页面只能查看，不能修改任何参数。要调整策略请直接修改仓库里的 `config.json`（见「配置说明」）。
- **刷新机制**：前端每 15 秒读取一次按 UTC 分钟命名的 `live/YYYYMMDDHHMM.json` 快照，绕开 `data.json` 约 10 分钟的 CDN 缓存；切回标签页或点「刷新」也会立即拉取。页面显示「数据更新于 …（N 秒/分钟前）GMT+8」，快照超过约 4 分钟未更新时提示「数据可能已过时」。
- **公开数据**：仓库和看板都是公开的，任何人都看得到钱包余额、收益、放贷仓位和运行日志。导出的 `data.json` 只包含 `generated_ms`、`currencies`、`runs` 三个字段，不含 API 密钥或配置。

---

## 放贷策略

所有利率单位都是**日利率 %**，例如 0.020 = 0.020%/日 ≈ 年化 7.30%。USD 与 USDT 各自独立配置（初期参数相同，只有累计深度门槛不同）。

### 仓位：100% 主仓

USD 与 USDT 各自独立计算。狙击仓已取消（`sniper_pct = 0`）：全部可用资金都走主仓策略。模式 A 两阶段扫描找到目标墙时，新资金挂到墙前；没有目标墙时，全部按模式 B 挂出。

### 每轮流程

长跑模式下每 60 秒执行一轮，单次模式只执行一轮：

1. **读取盘口并判断模式**：读取公开资金订单簿 `GET /v2/book/{symbol}/P2?len=250`（精度 0.0001%/日）和公开 ticker 的 FRR，计算累计卖盘深度价，并按 0.001% 分桶做模式 A 两阶段大墙扫描（是否找到目标墙）。若 P2 卖盘满 250 档被截断、且 P2 上没有找到目标墙，模式 A 会自动补扫 `GET /v2/book/{symbol}/P3?len=250` 再扫一次；模式 B 的深度参考价按累计卖盘计算（USD、UST 均为 250,000）：若 P2 卖盘满 250 档被截断、且 P2 卖盘累计不足该门槛，改用 `P3?len=250` 计算深度价（同一轮若模式 A 已取过 P3 则复用）。模式 B 起挂价不再参考 FRR：深度参考价 > 0.035% 时起挂 = min(深度参考价, 0.050%)（`mode_b_depth_undercut_pct = 0` 不减价，最高 `mode_b_max_start_rate_pct = 0.050%`）；深度参考价 ≤ 0.035% 或取不到时起挂 = 0.035%；不低于模式 B 下限 0.025%。
2. **已撮合贷款不动**：`recall_unused_loans` 默认为 `false`，机器人不查询、也不收回未使用贷款，更不会动已使用的贷款（credits）。只有未成交挂单会被调整。
3. **调整已有挂单**：守在当前模式 A 目标墙前面的挂单，只要模式 A 仍解析到同一个墙前价、且该挂单挂出未满 `wall_hold_max_minutes`（80 分钟）就不降价，保住排队位置；墙前挂单挂满 80 分钟仍未成交时死墙超时释放，从当前挂单利率直接每 0.0008% 降价，只以 0.020% 为下限，不夹深度参考价。模式 A 仍有目标墙、但挂单不在当前墙前价时，挂单在当前利率上挂满 `wall_rescan_minutes`（10 分钟）后重新对齐到最新墙前价（墙向上或向下移动都对齐），除非最新墙前价仍是刚超时的同一死墙。其余挂单按模式 B：在当前利率上挂满 30 分钟后，无条件降 0.0008%/日，只以模式 B 下限 0.025% 为底（不再夹深度参考价）。降价后重新计时 30 分钟。
4. **处理零头**：可用余额在 `min_dust_consolidate_size` 与 `min_offer_size` 之间、且有未成交挂单时，撤回最新一笔挂单，把零头并进去重挂。
5. **挂出新资金**：可用余额减去 `reserve_amount`，若设置了 `max_lend_amount` 还会受总上限约束；有模式 A 目标墙时全部按墙前价挂出，否则全部按模式 B 挂出，并按约 500 一笔拆分。

### 深度参考价

资金订单簿每档为 `[RATE, PERIOD, COUNT, AMOUNT]`。`AMOUNT > 0` 是放贷方挂单（卖盘，对应 ticker 的 ASK 侧），`AMOUNT < 0` 是借款方出价，忽略；`RATE <= 0` 也忽略。把卖盘按利率从低到高排序并累加金额，累计达到 `ask_depth_target` 的那一档利率就是深度参考价（UST 100,000，USD 700,000）。若取回的卖盘总量仍不足门槛，取最高的卖盘利率；订单簿为空或请求失败时视为取不到。

### 模式 A：0.001% 分桶、两阶段大墙扫描 + 真空区（仅主仓，找到目标墙时优先）

**分桶**：只看卖盘（`AMOUNT > 0`），所有天期都计入。把卖盘按 `wall_bucket_step_pct = 0.001%/日` 分桶汇总：桶编号 = ⌊日利率% ÷ 0.001⌋，例如 `0.0300%–0.03099%` 属于桶 `0.030%`，`0.0310%–0.03199%` 属于桶 `0.031%`。同一桶内不同天期、不同细利率的挂单金额相加。计算用 Decimal 精确向下取整，并先消除二进制浮点误差，`0.030%` 不会被错分到 `0.029%` 桶。

| 阶段 | 规则 |
|---|---|
| 第一阶段：基础墙 | 从低利率到高利率扫描，找**最近（利率最低）**的一个合计 **≥ `wall_base_amount`** 的桶（UST `400,000`，USD `800,000`，含等于）。基础墙即使 **< 0.020%/日**（例如 USD 在 `0.014%` 有 670 万），也**不**退回模式 B，只是跳过它直接进入第二阶段。只有整本书没有任何桶达到基础墙门槛时，才走模式 B |
| 巨型墙直接插队 | 第一阶段找到的基础墙如果 **≥ 0.020%/日**，且该桶金额 **≥ `wall_direct_front_min_amount`**（UST、USD 均为 `1,500,000`，含等于），就直接把这个基础墙当作**目标墙**，挂 `max(基础墙利率 − 0.001%, 0.020%)`，不再进入第二阶段，日志写明「巨型墙直接插队」。基础墙低于 0.020% 时，即使金额 ≥ 1,500,000 也照旧跳过，从 0.020% 所在桶进入第二阶段 |
| 第一阶段：0.045% 上限 | 第一阶段找到的最近基础墙如果 **> `wall_stage2_max_rate_pct = 0.045%/日`**，无论该桶金额是否 ≥ 1,500,000，都不使用它，也**不**继续模式 A，直接放弃模式 A，走模式 B。基础墙 ≤ 0.045% 时照常判断巨型墙直接插队或进入第二阶段 |
| 第二阶段：起点 | 从 `max(基础墙桶 + 1, 0.020% 所在桶)` 开始，按 0.001% 逐桶向上扫，最多扫到 `wall_stage2_max_rate_pct = 0.045%`（含），不看更高的桶；没有挂单的桶按金额 0 计 |
| 第二阶段：累计或单桶达标（二选一） | 逐桶累加金额，每个桶（含 < `wall_vacuum_max_amount = 20,000` 的真空桶与空桶）都计入累计。**第一个**满足以下任一条件的桶就是**目标墙**：累计 **≥ `wall_confirm_amount`**（USD、UST 均为 `250,000`），**或**该桶本身金额 **≥ `wall_target_min_amount = 50,000`**。目标墙利率 = 桶编号 × 0.001% |
| 没有目标墙 | 第二阶段扫到 0.045%（含）两个条件都未满足（或起点已超过最高桶）时，放弃模式 A，走模式 B |
| 挂单价 | `max(目标墙利率 − 0.001%/日, 0.020%/日)`（`wall_undercut_pct = 0.001`）。例如目标桶 `0.035%` → 挂 `0.0340%`；目标桶 `0.020%` → 挂 `0.0200%`。**目标墙来自 P3 补扫时**，先多减一个 `wall_bucket_step_pct = 0.001%`，即 `max(目标墙桶 − 0.001% − 0.001%, 0.020%)`：P3 会把卖盘利率向上取整到 2 位有效数字（`0.010%–0.099%` 区间步长 0.001%），真实 `0.0395%` 的墙在 P3 显示为 `0.040%`，所以 P3 的 `0.040%` 墙挂 `0.0380%`，排在真实区间 `(0.0390%, 0.0400%]` 之前；P2 路径不变，P2 的 `0.040%` 墙挂 `0.0390%`。应用该补偿时日志写明「P3 向上取整补偿」 |
| 不降价 | 只要当前模式 A 仍解析出目标墙，且挂单利率等于 `max(目标墙利率 − 0.001%, 0.020%)`（误差 ≤ 1e-6），并且该挂单挂出未满 `wall_hold_max_minutes = 80` 分钟，这笔挂单不降价 |
| 80 分钟死墙超时 | 墙前挂单按交易所记录的挂单创建时间计算已挂时长。挂满 80 分钟仍未成交时释放墙前锁定，记住这个死墙前价，**从当前挂单利率直接降 0.0008%**（例如 0.0389% → 0.0381%），不回到模式 B 的起挂价，也不夹到 1.5M 深度参考价，只以 0.020% 为下限。之后只要最新墙前价仍是这个死墙，就继续每 30 分钟从当前利率再降 0.0008%（例如 0.0381% → 0.0373%），同样只以 0.020% 为下限；天期按每次重挂后的新利率重新分档。已在 0.020% 时停住，不撤单重挂 |
| 10 分钟重新对齐 | 模式 A 仍有目标墙、但已有挂单不在当前墙前价时（目标墙向上移到更高利率，或向下移到新价位），该挂单在当前利率上挂满 `wall_rescan_minutes = 10` 分钟后撤单，按最新墙前价和对应天期重挂。挂出未满 10 分钟的单不会因为盘口小幅变动被反复撤挂 |
| 死墙不回挂 | 某笔墙前单因 80 分钟超时被释放、按模式 B 降价后，如果最新墙前价仍是刚才那个死墙，不会在 10 分钟后把它重新挂回这个死墙前价，而是继续死墙降价（每 30 分钟降 0.0008%，只以 0.020% 为下限，不夹深度价），避免在同一死墙上反复上下。目标墙前价变成别的价位，或模式 A 不再有目标墙时，清除死墙记忆；之后若出现新的目标墙，挂满 10 分钟的已有挂单会重新对齐过去。死墙记忆保存在本次长跑进程内，长跑作业换进程后会清空 |
| P3 自动补扫 | 模式 A 先扫 P2（`len=250`）。如果 P2 上没有目标墙，且 P2 返回的卖盘（`AMOUNT > 0`）达到 250 档，说明 P2 被 250 档上限截断、更高利率的墙可能没取到，此时自动读取 `book/{symbol}/P3?len=250`，在 P3 上重新做模式 A 扫描。日志会写明补扫 P3，以及 P3 是否找到目标墙。P3 找到的目标墙按上一行「挂单价」做 P3 向上取整补偿（多减 0.001%）。P2 找到目标墙，或 P2 卖盘不足 250 档时，不读取 P3。模式 B 深度参考价：P2 满 250 档截断且 P2 卖盘累计不足深度门槛（USD、UST 均为 250,000）时改用 P3（与模式 A 共用同一次 P3 请求） |
| 墙消失 | 模式 A 不再解析出目标墙时，已有挂单回到模式 B，按 30 分钟降 0.0008% 向当前深度价靠拢，保底 0.025% |

墙前挂单的识别是**无状态**的：每轮用当前订单簿重新跑两阶段扫描，再比较挂单利率，长跑作业重启、换进程后判断不变。

### 模式 B：按深度价起挂（USD、UST 均为 25 万）（不跟 FRR），每 30 分钟向深度价降一档

没有模式 A 目标墙时，全部资金使用模式 B。

| 阶段 | 规则 |
|---|---|
| 深度参考价 | 取累计卖盘达到 `ask_depth_target`（USD、UST 均为 `250,000`）那一档的利率。P2（`len=250`）卖盘满 250 档被截断、且 P2 卖盘累计不足该门槛时，改用 `P3?len=250` 计算 |
| 起始 | 新挂单不再被 FRR 拉高或压低。深度参考价 **> 0.035%/日**（`mode_b_low_depth_threshold_pct`）时，起挂 = `max(min(深度参考价 − mode_b_depth_undercut_pct 0%, mode_b_max_start_rate_pct 0.050%), 0.025%)`，即直接挂深度参考价（不减价），但最高 0.050%；深度参考价 **≤ 0.035%/日** 或取不到时，起挂 = **0.035%/日**（`mode_b_low_depth_start_pct`） |
| 阶梯降价 | 已有挂单在当前利率上挂满 `rate_step_minutes` = 30 分钟后，无条件降 `rate_step_pct` = 0.0008%/日，降到 `max(当前利率 − 0.0008, 0.025%)`，不再夹实时深度参考价；每次降价按新利率重新分档天期。已在 0.025% 则不降。若期间出现合格的模式 A 目标墙（≤ 0.045%），模式 B 挂单挂满 10 分钟后仍由模式 A 接管，对齐到墙前价 |
| 保底 | 模式 B 下限为 `mode_b_min_daily_rate_pct` = 0.025%/日。全局 `min_daily_rate_pct` = `absolute_min_daily_rate_pct` = 0.020%/日，模式 A 与死墙降价仍以 0.020% 为保底；`floor_hold_minutes` = 0 |

降价只看挂单在当前利率上的时长和深度参考价，与近 1 小时有没有 30 天期成交无关。利率确实需要变动时直接撤单重挂，不受 `reprice_tolerance_pct` 相对容差影响（高利率下 0.0008 的降幅可能小于 0.5% 的相对容差）。

### 天期：按挂单自身日利率分 5 档

| 挂单日利率 | 天期 |
|---|---|
| < 0.026%/日 | 2 天 |
| 0.026%/日 ≤ 利率 < 0.030%/日 | 5 天 |
| 0.030%/日 ≤ 利率 < 0.045%/日 | 30 天 |
| 0.045%/日 ≤ 利率 < 0.070%/日 | 60 天 |
| ≥ 0.070%/日 | 120 天 |

程序把天期限制在 2～120 天之间（`MIN_PERIOD_DAYS = 2`、`MAX_PERIOD_DAYS = 120`），`max_period_days` 设得更大也会被压回 120。

### 金额：每笔约 2000 UST

`num_ladder_steps = 1` 时按 `max_offer_size = 2000` 拆分：笔数 = ⌈可挂资金 ÷ 2000⌉，再保证每笔不低于 `min_offer_size = 150`。金额一律向下取整到 0.01。例如 4,800 UST 拆成 3 笔 1,600，2,800 UST 拆成 2 笔 1,400。

### 零头并单与重启

- **并单门槛**：`min_dust_consolidate_size = 5.0`。可用余额低于 5 UST 的取整残留不会触发撤单，避免把已经降价的挂单打回 FRR。
- **并单间隔**：同一币种两次并单至少间隔 `consolidate_dust_minutes`（未配置时默认 45 分钟）。进程刚启动、第一次看到零头时只开始计时，本轮不撤单。
- **保留降价进度**：并单重挂时，合并后的挂单沿用被撤挂单当时的利率、年龄、起始价和到达下限的时间，不会跳回起挂价。
- **跨长跑续上计时**：长跑作业切换进程后，机器人用交易所记录的挂单创建时间恢复年龄和到达下限的时间，30 分钟降价计时不会被清零。

### 已成交贷款

已撮合的贷款，无论是否已被借走生息（credits）还是尚未被取用（未使用 loans），机器人都不会收回或改动。放贷一旦成交，就按约定天期持有到期后回流。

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
| `enabled` | UST `true`，USD `true` | 是否启用该币种 |
| `min_offer_size` | `150` | 最小挂单金额（Bitfinex 对 USD/UST 的下限为 150） |
| `max_offer_size` | `2000` | 单笔挂单目标上限，约 2000 一笔 |
| `num_ladder_steps` | `1` | `1` 表示按约 `max_offer_size` 拆分；大于 1 时启用旧的阶梯拆分方式 |
| `preferred_daily_rate_pct` | `0.020` | 旧的起始价后备；当前模式 B 起挂价由深度参考价决定，程序每轮覆盖 |
| `mode_b_low_depth_threshold_pct` | `0.035` | 模式 B 深度参考价不高于此值时，起挂改用 `mode_b_low_depth_start_pct` |
| `mode_b_depth_undercut_pct` | `0.0` | 模式 B 深度参考价 > 0.035% 时，起挂 = 深度参考价 − 0%（直接用深度参考价，不减价） |
| `mode_b_max_start_rate_pct` | `0.05` | 模式 B 起挂价上限：深度参考价 > 0.035% 时起挂最高 0.050% |
| `mode_b_min_daily_rate_pct` | `0.025` | 模式 B 起挂与降价下限；模式 A 与死墙仍用 0.020% |
| `mode_b_low_depth_start_pct` | `0.035` | 模式 B 深度参考价 ≤ 0.035% 或取不到时的起挂价 |
| `rate_step_pct` | `0.0008` | 每档降价的日利率幅度 |
| `rate_step_minutes` | `30` | 在当前利率上至少挂多少分钟才允许再降一档 |
| `min_daily_rate_pct` | `0.020` | 绝对保底利率 |
| `floor_hold_minutes` | `0` | 旧的下限停顿；当前为 0，不再使用 |
| `absolute_min_daily_rate_pct` | `0.020` | 绝对保底利率 |
| `reprice_tolerance_pct` | `0.5` | 旧的相对容差；当前只要利率需要变动就重挂，不受它压制 |
| `max_period_days` | `120` | 天期上限，程序硬性不超过 120 |
| `ask_depth_target` | USD、UST 均为 `250000` | 累计卖盘深度门槛，达到该累计金额的卖盘档利率即深度参考价 |
| `frr_cap_pct` | `0.045` | 旧的 FRR 封顶；模式 B 起挂已不再使用 FRR |
| `sniper_pct` | `0` | 狙击仓比例，已取消；`0` 表示 100% 主仓。未配置时默认 0 |
| `wall_bucket_step_pct` | `0.001` | 模式 A 卖盘分桶宽度（日利率 %） |
| `wall_base_amount` | UST `400000`，USD `800000` | 第一阶段基础墙门槛：最近一个合计 ≥ 此金额的 0.001% 桶 |
| `wall_confirm_amount` | USD、UST 均为 `250000` | 第二阶段累计达标金额；与单桶 ≥ `wall_target_min_amount` 为「或」关系，任一满足即作为目标墙 |
| `wall_direct_front_min_amount` | `1500000` | 第一阶段基础墙 ≥ 0.020% 且金额 ≥ 此值时，直接以基础墙为目标墙；`<= 0` 关闭此规则 |
| `wall_vacuum_max_amount` | `20000` | 记录用：单桶金额低于此值视为真空桶；第二阶段仍照常累计 |
| `wall_target_min_amount` | `50000` | 第二阶段单桶金额达标线；该桶本身 ≥ 此值即可作为目标墙（即使累计未达 `wall_confirm_amount`） |
| `wall_stage2_max_rate_pct` | `0.045` | 模式 A 上限（含）：第一阶段最近基础墙高于此值时直接放弃模式 A 走模式 B；第二阶段最高扫描利率，扫到此仍无目标墙则走模式 B |
| `wall_undercut_pct` | `0.001` | 模式 A 挂在目标墙利率下方多少（日利率 %） |
| `wall_hold_max_minutes` | `80` | 模式 A 墙前挂单最长守候分钟数；挂满后仍未成交则作为死墙释放，从当前挂单利率直接每档降 0.0008%，只以 0.020% 为下限。未配置时默认 80；`<= 0` 表示不设超时 |
| `wall_rescan_minutes` | `10` | 模式 A 有目标墙时，不在当前墙前价的已有挂单挂满这么多分钟后重新对齐到最新墙前价；刚超时的同一死墙除外。未配置时默认 10；`<= 0` 表示不对齐 |
| `recall_unused_loans` | `false` | 是否收回未使用贷款；当前关闭，已撮合贷款（已使用和未使用）一律不动 |
| `unused_recall_spread_pct` | `0.002` | 仅在 `recall_unused_loans` 为 `true` 时生效：深度参考价至少高出该贷款利率这么多才收回 |
| `consolidate_dust` | `true` | 是否启用零头并单 |
| `min_dust_consolidate_size` | `5.0` | 触发零头并单所需的最小可用余额；低于此值的残留不并单 |
| `reserve_amount` | `0` | 留在钱包里不挂出的金额 |
| `max_lend_amount` | `0` | 最大放贷总额（生息中 + 未使用 + 挂单中），`0` 表示不限 |
| `markets` | `[30]` | 读取成交带时参考的天期市场 |
| `band_hours` | `1` | 成交带回看的小时数 |
| `start_percentile` / `floor_percentile` / `decay_minutes` / `rung_spread_percentile` | `90` / `40` / `90` / `5` | 旧的成交带分位定价参数；当前深度双锚策略下不再决定挂单利率 |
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
    │   ├── pricing.py                    # 定价纯函数：大墙识别、深度双锚起挂、阶梯降价、拆单、天期分档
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

`backtest.py` 模拟的是早期的成交带分位策略，结果不能代表当前深度双锚策略的收益。

---

## 风险提示

- 本项目按现状提供，不构成任何投资建议。放贷利率随市场变化，成交和收益都不保证。
- 放贷资金借出后要等到期才能收回，天期按利率分为 2 / 4 / 30 / 60 / 120 天，最长 120 天；交易所本身也存在平台风险。
- 看板和运行日志是公开的，请不要把 API 密钥或任何私密信息写进仓库。
