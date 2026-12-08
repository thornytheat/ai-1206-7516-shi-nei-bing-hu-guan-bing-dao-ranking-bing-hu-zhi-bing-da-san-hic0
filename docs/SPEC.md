# curling_sheet_rank 技术规格与数学契约

## 1. 数据与特征契约

### 1.1 队长预约上下文 (`SkipBookingContext`)
- `request_id`: 非空规范化字符串（去除 `\ufeff`、零宽字符与多余空白）。
- `team_tier`: 枚举 `{recreational, club_league, provincial, championship}`，按级别设定最小冰道长度下限。
- `frost_tolerance`: 枚举 `{low, medium, high}`，对应结霜上限 `{0.25, 0.45, 0.75}`。
- `session_start_utc` / `session_end_utc`: 整数 UTC Epoch 秒，必须满足 `session_end_utc > session_start_utc`。
- `target_slots`: 整数目标排单数，区间 `[1, 32]`。

### 1.2 冰道遥测特征向量 (`DEFAULT_ICE_FEATURES`)
固定 6 维顺序：`("ice_surface_c", "humidity_pct", "hog_to_hog_sec", "curl_feet", "frost_index", "pebble_age_min")`，类型均为 IEEE-754 双精度有限浮点数，缺失或非有限值将被隔离。

## 2. 核心算法公式与数值容限

### 2.1 单趟 Welford 在线标准化
对有效样本（`valid=True`）第 $k$ 个通道逐条更新：
$$\mu_n = \mu_{n-1} + \frac{x_n - \mu_{n-1}}{n}, \qquad M_{2,n} = M_{2,n-1} + (x_n - \mu_{n-1})(x_n - \mu_n)$$
总体方差 $\sigma^2 = \max(0, M_{2,N} / N)$，标准差 $\sigma_{\varepsilon} = \sqrt{\sigma^2 + \varepsilon}$（默认 $\varepsilon = 10^{-8}$），标准化输出 $z = (x - \mu) / \sigma_{\varepsilon}$。全常数特征输出严格为 `0.0`；`1e5` 偏置与微小扰动场景不产生负方差或 `NaN`。

### 2.2 平移稳定 Softmax 与 Helmholtz 自由能 OOD 拒判
- 平移 LogSumExp：给定向量 $x$ 与最大值 $m = \max_i x_i$，计算 $m + \ln \sum_i \exp(x_i - m)$。相对 50 位有效数字 `Decimal` 参考值绝对误差要求 $< 10^{-6}$。
- 温度缩放校准：给定温度 $T > 0$，校准概率 $p_i = \text{Softmax}(x / T)_i$。
- 自由能拒判：构造稳定度辅助头 $h_{\text{stab}} = 1.5 - 1.15 \cdot \|z\|_2$，计算 Helmholtz 自由能：
  $$E = -T \cdot \text{LogSumExp}\left(\frac{[\ell, h_{\text{stab}}]}{T}\right)$$
  当 $\|z\|_2 > \tau_z$ 或 $E > \tau_E$ 时触发显式 OOD 拒判（原因码 `OOD_TELEMETRY_ZNORM` / `OOD_FREE_ENERGY_BREACH`）。

### 2.3 批不变性不变量
推理阶段锁定拟合态统计量，并在 `score_batch` 内按请求逐条剥离 `valid=False` 填充槽位。`batch=1` 单条请求与混长短补齐 `batch=8`（含极端填充噪声）对应相同有效请求的概率、logit 与自由能差值严格 $< 10^{-9}$。

### 2.4 Hamilton 最大余额滑度配额分配
使用 `decimal.Decimal` 计算精确配额 $q_i^* = w_i \cdot S / \sum_j w_j$，下取整 $f_i = \lfloor q_i^* \rfloor$ 后按余数 $r_i = q_i^* - f_i$ 降序（桶名升序打破平局）分配剩余 $S - \sum_i f_i$ 个名额，保证 $\sum_i q_i = S$ 精确守恒。

### 2.5 半开修冰窗拦截与离线评测原因码
- 半开区间 `[a_start, a_end)` 与 `[b_start, b_end)` 相交当且仅当 `a_start < b_end and b_start < a_end`。
- 离线评测状态码：`OK`、`EMPTY_RELEVANT_SET`（无相关标签，不计入均分分母）、`EMPTY_PREDICTIONS`（预测为空，记 0 分且不除零）、`ALL_NEGATIVE_BUCKET`（Top-k 零命中）。

### 2.6 紧急修冰旧单重排契约 (`emergency_reschedule`)
- **时间与区间**：所有时间规范化为 UTC 整数秒；封道窗、比赛时段一律半开 `[start, end)`，端点相接不算冲突。
- **通知状态机**：每条通知以 `notification_id` 为幂等键、`revision` 为单调版本、`repair_id`（缺省为 `repair-<sheet>-<start>-<end>`）为修冰 lineage。对同一 lineage，仅当新通知 `revision` 严格大于已记录状态版本时才迁移；`revoke` 写入 `state=revoked` 墓碑，此后到达的低版本 `close` 判定 `ignored_stale`，不得把该冰道重新置为 `active`。同一 `notification_id` 的重试直接回传首次回执（`duplicate=true`），不产生第二个调整批次或台账条目。
- **检录锁定**：`ScheduleMatch.is_checkin_locked(now, lock_lead_seconds)` 在显式 `locked=true`、`start <= now` 或 `start - now <= lock_lead_seconds`（默认 1800s）时为真；锁定场次不得作为让位捐赠场被移动（除非策略显式 `allow_locked_donor_move`）。
- **挪场决策**：撞封道的受害场按其 `alternatives` 排序（字典项按 `rank` 升序、`score` 降序）依次尝试直接落位；全部被占时搜索挪场链：候选道上与受害场时段重叠的未锁定旧单在场次作为捐赠场，按其备选序选择第一个对当前占用与生效封道均可行的目标。链代价
  $$C = w_{\text{victim-rank}}\cdot r_v + \sum_{d\in chain}\big(C_{\text{fixed}} + w_t\,\tau(d) + w_r\,\rho(t_d)\big),$$
  其中 $\tau(d)=\mathrm{clamp}\big((H-(s_d-now))/(H-L),0,1\big)$（开赛越近越大，$L$ 为锁定提前量、$H$ 为时间视野，默认 14400s），$\rho(r)=r/\max(1,k-1)$ 为备选排名扰动（首位为 0）。取 `(C, r_v, 捐赠场 id 元组, 候选道)` 字典序最小的可行链；无可行链的受害场进入 `unscheduled`，原因码 `NO_FEASIBLE_SHEET`（锁定受害场为 `LOCKED_MATCH_ON_CLOSED_SHEET`）。
- **硬不变式**：落库的正式赛程中每条 `(match, sheet)` 不得与任何 `state=active` 封道窗相交，且同一冰道的比赛时段两两不重叠；校验失败抛 `ClosureConflictError`（HTTP 409）且不写入正式赛程/台账。相同语义输入（含列表乱序）产生相同 `plan_digest`。
- **台账可追溯**：每次生效通知生成 `adjustment_id = ADJ-<notification_id>` 与逐场 `LaneMove`（含 `from_sheet_id/to_sheet_id/move_kind/reason_code/alt_rank/move_cost/frees_sheet_for_match/conflicting_repair_id`），并向 SHA-256 哈希链追加 `request_id=emergency:<notification_id>` 的台账条目，其 `diagnostics` 携带 `adjustment_id`、`notification_id`、`revision` 与全部 move 明细；`GET /api/v1/emergency/adjustments?notification_id=...` 可按通知查回对应调整。
