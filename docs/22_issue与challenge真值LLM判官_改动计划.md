# 22. issue / challenge 真值 LLM 判官 —— 改动计划

> 状态：**计划稿，未实施**。所有新能力默认关闭；关闭时行为与现状**逐位一致**（硬门）。
> 关联文档：`docs/21_balrog出题式挑战_设计与实施计划.md`（出题链路）、
> `AGENTS.md`「`verdict_stability` = per-issue mechanical truth」、`docs/20`（L1 行为事实）。

---

## 0. 一句话目标

给两条"真值通道"各增加一种 **LLM 判官**实现，**默认仍走机械**：

| 通道 | 现在 | 改完（可选） |
|---|---|---|
| issue 真值 | `gan/framework/issue_checks.py` 里 13 个纯函数 checker | 新增 `mode: llm / hybrid`，机械原样保留 |
| challenge 真值 | `domains/<域>/challenge_adjudication.py` 机械适配器 | 通过已有 `register_adjudicator()` 注册一个 LLM 版 |

并且把 challenge 的记账从**对称混合**改成**非对称**：**判错扣分，判对不加分**。
理由：challenge 是 evaluator 自己挑的题（自选择），判对说明不了什么，判错才是硬证据；
同时它不该被当成"第二票"与 issue 相加（同一件事会被数两遍）。

---

## 1. 现状与三条硬约束（决定了"不能直接换"）

| # | 事实 | 出处 | 后果 |
|---|---|---|---|
| 1 | **loop 进程没有 provider 凭据、没有网络** | `gan/driver.py: _outer_worker_command` → `--unshare-net`，只挂 `task_broker_socket` / `role_broker_socket`，`del proxy_socket` | 判官不能在 loop 里裸调 LLM |
| 2 | **proxy 只授权 `task/planner/evaluator` 三种角色**做 completion | `gan/framework/llm_proxy.py: _authorize_completion` | 新增 `judge` 角色 = 动安全边界，需显式决策 |
| 3 | **机械通道离线可重算**（回放归档 run） | `scripts/local/test_deadend_revisit.py` 回放 31 代、`test_challenge_adjudication.py` 回放 stage-4 | LLM 判定不可重算 → 必须可区分、可回退 |

结论：所谓"替换"= **增加可切换实现 + 一条新的调用通路**，不是改写 checker。

---

## 2. 护栏（先钉死，后续任何阶段都不得违反）

1. **机械默认**：`issues.check.mode=mechanical`、`challenge.adjudication.mode=mechanical` 为默认值；
   关闭时所有产物**逐位等于**现状。
2. **语义不变**：issue 仍是 `present/absent/unknown` 三态；challenge 仍过
   `challenge_adjudication.adjudicate()` 的 5 状态机与 `validate_result()`。
3. **`UNKNOWN` / `UNDECIDABLE` 必须保留**：证据不足只能判"判不了"，不许硬判。
4. **判官输入脱敏**：allowlist 构造（见 §4.2）。禁止出现 `score`、`progression`、
   `label_distribution.ground_truth`、evaluator 写的 `description` / `suggested_fix` 原文。
5. **判官输出闭词表**：非法 JSON / 越界枚举 → 视为 `UNKNOWN`（重试 1 次后放弃），
   绝不把自由文本当结论。
6. **判官失败永不阻断一轮**：超时 / 预算耗尽 / 解析失败 → 降级为 `UNKNOWN`（或 hybrid 下回落机械）。
7. **challenge 不做第二票**：只做"抽查扣分"+ 诊断（一致率、`UNDECIDABLE` 率），不进加法。

---

## 3. 阶段 J0：打通判官调用通路（前置，零行为影响）

### 3.1 方案 A（**推荐**）：判官托管在特权侧的 task broker

broker 已经持有 `proxy_control_token` 与 proxy socket（`task_broker.py` 里
`llm_proxy.request_task_token(...)` 就在用），因此不需要改 bwrap 挂载、不需要改 proxy 授权白名单。

**改什么**

| 文件 | 改动 |
|---|---|
| `gan/framework/task_broker.py` | control channel 新增 `op == "judge"`；内部按调用申请一个**短 TTL + 小 call 预算**的 task 作用域（`scope_id="judge_outer<O>_<genid>"`），发起一次无工具 completion，只回结构化 JSON（不回原文）；用完 `revoke_token` |
| `gan/driver.py` | `_TaskBrokerController` 增加 `judge(kind, payload, timeout)`；同步等待，超时返回 `{"error": ...}` |
| `gan/framework/task_broker.py` | 写 `judge_call` 事件（kind / model / prompt_sha / tokens / 耗时 / 三态），原始响应只留 sha256 |

**预算与超时**

- `judge.max_calls_per_outer`（默认 8），用尽后判官直接返回 `UNKNOWN`；
- TTL = `llm_client_timeout_s`，单次超时不重试第二次调用（避免双倍花费）。

### 3.2 方案 B（**备选，不推荐**）

把 proxy socket 挂进 outer_worker + 在 `_authorize_completion` 的允许集合里加 `judge`。
优点：少一跳；缺点：改安全边界（凭据可达面变大），且要新写客户端/审计/记账。

**决策依据**：若 J0 的方案 A 在 smoke 中出现"loop 拿不到结果"的结构性问题，再评估 B。

### 3.3 验收

- 一个 smoke：loop 发一次 judge 请求 → `events.jsonl` 出现
  `llm_call`(role=task, scope_id=`judge_...`) + `judge_call`；
- `logs/cost_sessions.jsonl` 出现一条 `role="judge"` 行
  （`cost_ledger.append_session_cost` 已支持任意 role/seat，只要
  `(role, seat, outer, genid, attempt)` 唯一）；
- 关闭 `judge.enabled` 时上述产物全部不出现。

---

## 4. 阶段 J1：判官模块（纯新增，不接线）

### 4.1 新文件

`gan/framework/llm_judge.py`（框架侧、冻结语义，因为它产出"真值"）：

```
judge_issue(payload)   -> {"state": "present"|"absent"|"unknown",
                           "evidence_refs": [...], "reason_sha": "..."}
judge_challenge(payload)-> {"parent_present": bool|null, "child_present": bool|null,
                            "actionable": bool, "actionability_basis": enum,
                            "modification_scope": enum, "reason": str}
build_issue_payload(key, parent_facts, child_facts) -> dict     # allowlist
build_challenge_payload(challenge, parent_ep, child_ep)  -> dict # allowlist
```

统一约定：`temperature=0`、限 max_tokens、prompt 版本号 + `prompt_sha`、解析失败重试 1 次。

### 4.2 payload allowlist（**唯一**允许喂给判官的字段）

| 允许 | 禁止 |
|---|---|
| `issue_key` / `defect_class`、`family` | `score`、`benchmark.mean`、`total_correct` |
| `report_summary` 经 `_report_view_for_evaluator()` 过滤后的进程事实（coverage / sample_n_valid / contract_ok / behavior 聚合） | `label_distribution.ground_truth`、`question_points`、任何 per-question 正确性 |
| `cost_tokens` / `budget` 比值、`harness_rc`、`invalid_reason`（枚举化） | evaluator 的 `description` / `suggested_fix` 原文 |
| 单局缺陷原语字段（`distinct_obs_states` / `revisit_share` / `zero_displacement` / `action_counts`） | 单局 `progression` / 是否 solved |
| `patch` **是否存在**（bool）+ `changed_files` 计数 | `patch` 正文、prompt 正文 |

单测断言：构造一个"塞满敏感字段"的 node/episode，payload 序列化后**不含**上述禁词。

### 4.3 新配置

`gan/framework/models.yaml`（两节，可独立替换；默认取与 evaluator 相同模型）：

```yaml
gan:
  issue_judge:      { model: <same-as-evaluator>, reasoning_effort: high }
  challenge_judge:  { model: <same-as-evaluator>, reasoning_effort: high }
```

### 4.4 验收

离线单测（假模型）：正常解析 / 越界枚举 / 裸文本 / 超时 / 预算耗尽，5 种路径全部落到
`UNKNOWN` 或 `UNDECIDABLE`，且 `judge_call` 事件齐全。**不改任何 run 行为。**

---

## 5. 阶段 J2：issue 通道接线（`mode: mechanical | hybrid | llm`）

### 5.1 改动

| 文件 | 改动 |
|---|---|
| `gan/framework/issue_checks.py` | 加 `MODE` 与注册表 `register_checker(key, fn)`；新增入口 `judge_pair(key, parent_facts, child_facts, params, mode, judge)`；**13 个 checker 原样不动**，`mechanical` 分支返回值逐位不变 |
| `gan/framework/loop.py` | `_update_issue_ledger` 里的 `pair_truth(...)` 调用点改为按 `issues.check.mode` 分派；`verdict_stability_basis` 写入 `mechanical` / `hybrid` / `llm`（附 `judge_prompt_sha[:8]`）；每次判定写 `issue_judge` 事件 |
| `gan/framework/loop.yaml` | `issues.check.mode: mechanical`、`issues.check.judge: {model_key, max_calls_per_gen, timeout_s}` |
| `gan/framework/cost_ledger.py` | `reconcile()` 增加 `role:judge:*` 归因（新增键，不改旧键） |

### 5.2 三种模式的语义

- `mechanical`：现状，零调用。
- `hybrid`（**建议先跑这个**）：机械先判；只有机械 `UNKNOWN` 才问 LLM；
  两者都 `UNKNOWN` → `UNKNOWN`。一致率写入 supernode 诊断列。
- `llm`：全部问 LLM；机械结论保留在诊断列做对照（`mechanical_state`）。

### 5.3 验收

1. `mechanical` 下回归全绿且产物逐位不变：
   `test_behaviour_facts` / `test_deadend_revisit` / `test_challenge_adjudication` /
   `test_llm_retry_budget` / `run_tool_regression.py`。
2. `hybrid` 下：`evaluator_stats` 新增 `verdict_llm_*` 诊断字段；
   任何一次判官失败都不影响该轮结算。
3. 关闭 → 与 J1 前完全一致（diff 为空）。

---

## 6. 阶段 J3：challenge 通道接线 + 非对称记账

### 6.1 J3a 判官适配器

新增 `domains/<域>/challenge_adjudication_llm.py`（或框架侧薄适配器）：

```
adjudicate(challenge, parent_ev, child_ev) -> dict   # 内部调 llm_judge.judge_challenge
```

- 注册方式：`register_adjudicator(domain, fn)`（已存在，框架零改动）；
- 输入：**只给单局缺陷事实**（`build_challenge_payload`），**不给** `progression`；
- 输出：过 `challenge_adjudication.validate_result()`，非法 → `UNDECIDABLE`。

### 6.2 J3b 台账留痕

`gan/framework/challenge_ledger.py` 每条 settlement 增加：

- `adjudication_basis: "mechanical" | "llm"`；
- `judge_prompt_sha`、`judge_model`（仅在 llm 时出现）。

### 6.3 J3c 非对称混合（核心的"只计一次票"）

`gan/framework/challenge_metrics.py` 的 `blend_verdict_stability` 增加 `mode`：

| mode | 公式 | 语义 |
|---|---|---|
| `symmetric`（现状，默认） | $v' = (1-w)\,v + w\,\text{claim}$ | 判对加分、判错扣分 |
| `penalty_only`（新增） | $v' = \max\left(0,\ v - w\,(1-\text{claim})\right)$ | **判对不加分、判错扣分** |

其中 $w = w_{max}\cdot\frac{n}{n+n_0}$ 与现有退火一致，闸门（`n`、`outer_count ≥ 3`、
`determinate_rate ≥ 0.8`）不变。`claim=1` 时 $v'=v$（逐位相等），
所以"只有做对我们的判据"与"完全不动"同义 —— 这正是要的。

`loop.yaml` 增 `challenge.metrics.fitness.mode: symmetric`（默认，保证历史可比）。

### 6.4 验收

1. 三种口径离线回放同一批归档 run：`mechanical / symmetric / penalty_only`
   的 `F_e` 排序变化表（人审）；
2. 关闭 challenge 的 run 仍与历史逐位一致（`symmetric` 的既有硬门不受影响）；
3. `test_challenge_adjudication.py`（39）+ `test_challenge_ledger.py`（40）全绿。

---

## 7. 阶段 J4：记账 / 审计 / 离线分析

| 项 | 内容 |
|---|---|
| 判官回执 | 新 `runs/<genid>/judge_receipt.json`：kind、model、prompt_sha、三态、tokens、耗时、响应 sha256（**不含原文**） |
| 真值口径 | `evaluator_stats.verdict_stability_basis` ∈ `mechanical` / `hybrid` / `llm`；台账 `adjudication_basis` |
| 成本 | `cost_sessions.jsonl` 的 `role="judge"` 行；成本陈述里单列一行 "judge" |
| 离线工具 | `analysis/gan_scores_extract.py` / `gan_lineage_graph.py` 读到非 mechanical 口径时，在该 run 的 `REPORT.md` 标注「真值不可重放」 |
| 回归 | 新增 `scripts/local/test_llm_judge_payload.py`（脱敏断言）、`test_issue_judge_modes.py`（三模式等价性）、`test_claim_penalty.py`（公式/闸门/逐位相等） |

---

## 8. 阶段 J5（可选后续）：域扩展到 imo / polyglot

与 LLM 判官解耦，可作为独立批次。要点（沿用第一轮结论）：

| 需要 | polyglot | imo_proof |
|---|---|---|
| `challenge_space.py`（新题物化 + 难度档） | 从同难度未用池抽 | 无生成器；难 |
| `challenge_adjudication.py`（机械缺陷谓词） | 可做（编译/测试/超时/空 patch） | **做不出**（得分是 LLM grader 给的） |
| question 形态的挑战注入 | 需实现 `select_seeded_positions(challenge_ids=...)`（docs/21 §8.3 预留未实现）+ `fixed_episode_launch_plan` 的 question 分支 | 同 |
| 证据映射 | `progression → score` | 同上 |

> imo_proof 若走 LLM 判官（J1/J3），才有意义；但要注意判官看"官方解"是否算作弊，
> 需要单独评审。**顺序：polyglot 先，imo 后。**

---

## 9. 风险与对策

| 风险 | 对策 |
|---|---|
| 判官看到答案 → 真值变成"看着答案判" | payload allowlist + 单测禁词断言；challenge 侧判完才揭示分数 |
| 同模型、重叠样本 → 误差相关 | 不做加法；challenge 只做抽查扣分；记录一致率 |
| 不可复现 | 机械仍是默认；`*_basis` 字段；离线工具标注不可重放 |
| 成本失控 | 每 outer 硬预算；耗尽即 `UNKNOWN`；单次超时不重试 |
| 判官挂掉拖垮一轮 | 全路径 fail-open（hybrid 回落机械 / llm 回落 `UNKNOWN`） |
| prompt 注入（evaluator 的文字进了 payload） | 只给数字与枚举；引用只保留 id |
| 冻结模块被"顺手改语义" | 先加模式、再接线；`mechanical` 逐位不变作为 CI 硬门 |

---

## 10. 工作量与建议顺序

| 阶段 | 内容 | 估时 | 是否阻塞后续 |
|---|---|---|---|
| J0 | 通路 + 记账 + smoke | ~1 天 | 是 |
| J1 | 判官模块 + payload + 单测 | ~1 天 | 是 |
| J2 | issue 接线（先 hybrid） | ~1.5 天 | — |
| J3 | challenge 接线 + 非对称口径 + 回放 | ~2 天 | — |
| J4 | 审计 / 离线 / 回归 | ~1 天 | — |
| J5 | 域扩展 | ~3–5 天/域 | 否（独立批次） |

建议先做 **J0+J1+J2(hybrid)**，跑 3 个 outer 观察一致率，再决定 J3 是否开 `penalty_only`。

---

## 11. 验收总清单

- [ ] `judge.enabled: false` 时，全部产物与改动前逐位一致（diff 为空）
- [ ] 判官 payload 不含任何敏感键（单测断言）
- [ ] 判官异常路径 5 种全部落到 `UNKNOWN` / `UNDECIDABLE`，不抛、不阻断
- [ ] `mechanical` 下 5 套回归全绿（含 31 代 / stage-4 回放）
- [ ] `hybrid` 下 `verdict_stability_basis` / `mechanical_state` 诊断可读
- [ ] `penalty_only` 下 `claim=1` 时数值与未混合**逐位相等**
- [ ] `cost_sessions.jsonl` 有 `role="judge"` 行，成本陈述可对账
- [ ] 离线工具能区分并标注"不可重放"的 run

---

## 12. 明确不做（边界）

- 不删除任何机械 checker / 不改 5 状态机 / 不改 `issue_keys` 闭词表；
- 不让 LLM 参与**准入**（A/B 层：K 预算、family 合法性、难度档）；
- 不让 LLM 选 seed / 选题目 / 写 repair_criterion；
- 不把 challenge 变成"第二票"（只抽查扣分）；
- 不改变 `verdict_stability` 的定义（仍是 per-issue 命中率）。
