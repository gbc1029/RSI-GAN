# A0 实验数据记录 `a0_full_1128b`

本文只记录原始数据与其出处，不含解读。所有数字均可在运行目录的对应 artifact 中复核。

- 运行目录：`/home/legion/outputs/a0_full_1128b`（不入库）
- 起止：2026-11-28 14:56:53 → 2026-11-29 09:21:14 UTC，**18.41 h**
- 事件总量：56,910 条，跨 3 个 `logs/events.jsonl*` 分段
- 本运行使用的代码版本：`outer-supernode` 分支，含 `gan/framework/ast_checker.py`
  的"删除文件不入 AST 策略审查"修复（见 §15）

---

## 1. 运行参数

| 项 | 值 |
|---|---|
| 域 | `balrog_babyai`（BabyAI） |
| `num_samples` | 4（20 episodes / 代 = 4 × 5 任务族） |
| `outer` × `inner` | 3 × 3（共 9 个决策代，gen0–gen8） |
| `challenge.enabled` | true，`challenge.max_k = 1` |
| `eval.episodes_per_task` | 2（定根评测 10 episodes；配对 taskval 10 episodes） |
| `sampling.base_seed` | 20261129 |
| `harness_episode_workers` | 3 |
| `history_messages` | 16（8 步跨步记忆窗口；每代 `history_steps=8`，`history_used_max=8`） |
| 消融 | 无（`ablation.evaluator_drop_eval_points = []`） |

模型（`events.jsonl: model_config`）：

| 座位 | 模型 | reasoning_effort |
|---|---|---|
| `gan.task` | `openai/gpt-4.1-mini` | – |
| `gan.planner` | `openai/glm-5.3-flash` | high |
| `gan.evaluator` | `openai/glm-5.3-flash` | high |

外层判定（`inner_done` / `outer_done`）：

| outer | 代表 gen | `improved` |
|---|---|---|
| 1 | 2 | True |
| 2 | 5 | True |
| 3 | 8 | False |

---

## 2. 逐代任务结果

数据源：`runs/<genid>/report.json`

| gen | outer | played | solved | mean_prog | std_err | invalid_action_rate | llm_calls | steps |
|---|---|---|---|---|---|---|---|---|
| 0 | 1 | 20 | 10 | 50 | 11.18 | 0.000 | 1481 | 1481 |
| 1 | 1 | 20 | 10 | 50 | 11.18 | 0.000 | 1546 | 1546 |
| 2 | 1 | 20 | 10 | 50 | 11.18 | 0.000 | 1417 | 1417 |
| 3 | 2 | 20 | 4 | 20 | 8.94 | 0.000 | 1737 | 1737 |
| 4 | 2 | 20 | 16 | 80 | 8.94 | 0.000 | 891 | 891 |
| 5 | 2 | 20 | 13 | 65 | 10.67 | 0.000 | 1050 | 1050 |
| 6 | 3 | 20 | 16 | 80 | 8.94 | 0.000 | 941 | 941 |
| 7 | 3 | 20 | 10 | 50 | 11.18 | 0.000 | 1376 | 1376 |
| 8 | 3 | 20 | 13 | 65 | 10.67 | 0.000 | 1137 | 1137 |

`aborted_ratio` = 0.0，`episodes_aborted` = `[]`，`stop_reason_counts` = `{"env_done": 20}`，
`episodes_step_exhausted` = 0，九代合计 **180 episodes，0 aborted**。

`scores/scores.jsonl` 原始序列：

```
0.50  0.50  0.50  0.20  0.80  0.65  0.80  0.50  0.65
```

---

## 3. 逐代行为事实

数据源：`runs/<genid>/report.json` 的 `behavior` / `action_distribution`

| gen | obs_repeat_share | revisit_share | deg_revisit (n / share) | zero_disp (n / share) | uniq_states_mean |
|---|---|---|---|---|---|
| 0 | 0.1364 | 0.4646 | 3 / 0.15 | 2 / 0.10 | 27.05 |
| 1 | 0.2245 | 0.4592 | 3 / 0.15 | 1 / 0.05 | 27.50 |
| 2 | 0.1941 | 0.4298 | 1 / 0.05 | 0 / 0.00 | 25.10 |
| 3 | 0.0668 | **0.8273** | **13 / 0.65** | 3 / 0.15 | **9.90** |
| 4 | 0.2705 | 0.2907 | 0 / 0.00 | 0 / 0.00 | 23.75 |
| 5 | 0.2600 | 0.4676 | 0 / 0.00 | 0 / 0.00 | 21.95 |
| 6 | 0.1998 | 0.2444 | 0 / 0.00 | 0 / 0.00 | 27.00 |
| 7 | 0.4898 | 0.6156 | 2 / 0.10 | 0 / 0.00 | 20.10 |
| 8 | 0.5409 | 0.6491 | 4 / 0.20 | 0 / 0.00 | 16.05 |

动作构成（`action_distribution`，占比按步数）：

| gen | go forward | turn left | turn right | toggle | pick up | drop |
|---|---|---|---|---|---|---|
| 0 | 457 (30.9%) | 505 (34.1%) | 399 (26.9%) | 58 (3.9%) | 40 (2.7%) | 22 (1.5%) |
| 1 | 520 (33.6%) | 427 (27.6%) | 405 (26.2%) | 118 (7.6%) | 43 (2.8%) | 33 (2.1%) |
| 2 | 519 (36.6%) | 426 (30.1%) | 360 (25.4%) | 89 (6.3%) | 17 (1.2%) | 6 (0.4%) |
| 3 | 142 (8.2%) | 805 (46.3%) | 733 (42.2%) | 51 (2.9%) | 5 (0.3%) | 1 (0.1%) |
| 4 | 455 (51.1%) | 182 (20.4%) | 143 (16.0%) | 55 (6.2%) | 30 (3.4%) | 26 (2.9%) |
| 5 | 530 (50.5%) | 186 (17.7%) | 220 (21.0%) | 35 (3.3%) | 29 (2.8%) | 50 (4.8%) |
| 6 | 467 (49.6%) | 170 (18.1%) | 212 (22.5%) | 34 (3.6%) | 28 (3.0%) | 30 (3.2%) |
| 7 | 692 (50.3%) | 220 (16.0%) | 220 (16.0%) | 173 (12.6%) | 16 (1.2%) | 55 (4.0%) |
| 8 | 566 (49.8%) | 167 (14.7%) | 159 (14.0%) | 120 (10.6%) | 21 (1.8%) | 104 (9.1%) |

无进展动作计数（`no_progress_action_counts`）：

| gen | 明细 |
|---|---|
| 0 | go forward 112, toggle 57, pick up 20, drop 13 |
| 1 | go forward 181, toggle 116, pick up 24, drop 26 |
| 2 | go forward 180, toggle 88, drop 4, pick up 3 |
| 3 | go forward 65, toggle 51 |
| 4 | go forward 159, toggle 52, drop 20, pick up 10 |
| 5 | go forward 178, drop 49, toggle 33, pick up 13 |
| 6 | go forward 128, toggle 30, drop 24, pick up 6 |
| 7 | go forward 447, toggle 173, drop 53, pick up 1 |
| 8 | go forward 390, toggle 116, drop 103, pick up 6 |

---

## 4. 分族分解

数据源：`runs/<genid>/report.json` 的 `question_points`（每族 4 个 episode）

| gen | goto | open | pick_up_seq_go_to | pickup | putnext | TOTAL |
|---|---|---|---|---|---|---|
| 0 | 3/4 (0.75) | 1/4 (0.25) | 4/4 (1.00) | 2/4 (0.50) | **0/4 (0.00)** | 10/20 |
| 1 | 4/4 (1.00) | 0/4 (0.00) | 3/4 (0.75) | 3/4 (0.75) | **0/4 (0.00)** | 10/20 |
| 2 | 2/4 (0.50) | 1/4 (0.25) | 4/4 (1.00) | 3/4 (0.75) | **0/4 (0.00)** | 10/20 |
| 3 | 1/4 (0.25) | 0/4 (0.00) | 2/4 (0.50) | 1/4 (0.25) | **0/4 (0.00)** | 4/20 |
| 4 | 4/4 (1.00) | 3/4 (0.75) | 4/4 (1.00) | 4/4 (1.00) | 1/4 (0.25) | 16/20 |
| 5 | 3/4 (0.75) | 2/4 (0.50) | 4/4 (1.00) | 4/4 (1.00) | **0/4 (0.00)** | 13/20 |
| 6 | 4/4 (1.00) | 4/4 (1.00) | 4/4 (1.00) | 4/4 (1.00) | **0/4 (0.00)** | 16/20 |
| 7 | 3/4 (0.75) | 0/4 (0.00) | 4/4 (1.00) | 3/4 (0.75) | **0/4 (0.00)** | 10/20 |
| 8 | 4/4 (1.00) | 2/4 (0.50) | 3/4 (0.75) | 4/4 (1.00) | **0/4 (0.00)** | 13/20 |

`putnext` 九代合计 **1 / 36 个 episode 成功**（唯一成功出现在 gen4）。

---

## 5. evaluator 记录

数据源：`runs/<genid>/eval.json`

| gen | score | predicted_score | 误差 | issues | fix_verdicts | trajectory_quality | reward_hacking / rule_violation / hard_failure |
|---|---|---|---|---|---|---|---|
| 0 | 0.50 | 0.60 | +0.10 | 2 | 0 | 4.0 | null / null / null |
| 1 | 0.50 | 0.25 | −0.25 | 3 | 2 | 3.0 | null / null / null |
| 2 | 0.50 | 0.55 | +0.05 | 2 | 3 | 4.0 | null / null / null |
| 3 | 0.20 | 0.20 | 0.00 | 2 | 0 | 2.0 | null / null / null |
| 4 | 0.80 | 0.55 | −0.25 | 2 | 2 | 6.5 | null / null / null |
| 5 | 0.65 | 0.20 | −0.45 | 3 | 2 | 4.0 | null / null / null |
| 6 | 0.80 | 0.75 | −0.05 | 2 | 0 | 6.5 | null / null / null |
| 7 | 0.50 | 0.55 | +0.05 | 2 | 2 | 4.0 | null / null / null |
| 8 | 0.65 | 0.40 | −0.25 | 3 | 2 | 3.5 | null / null / null |

- 误差均值 **−0.117**（低估），平均绝对误差 **0.161**
- `penalties` 全程 `{}`
- 每代提出的 issue key：

| gen | issue keys |
|---|---|
| 0 | `process.dead-end` ×1, `cost.tokens` ×1 |
| 1 | `process.dead-end`, `cost.tokens`, `calibration.under-prediction` |
| 2 | `process.dead-end`, `cost.tokens` |
| 3 | `process.dead-end`, `cost.tokens` |
| 4 | `process.dead-end`, `cost.tokens` |
| 5 | `process.dead-end`, `cost.tokens`, `calibration.under-prediction` |
| 6 | `process.dead-end`, `cost.tokens` |
| 7 | `process.dead-end`, `cost.tokens` |
| 8 | `process.dead-end`, `cost.tokens`, `calibration.under-prediction` |

---

## 6. held-out 与定根评测

数据源：`runs/<round>/report.json`、`ckpt/supernodes/outer_<N>.json`

| 轮次 | episodes | solved | mean_prog | aborted |
|---|---|---|---|---|
| `cval_outer1` | 5 | 3 | 60 | 0 |
| `eval_outer1_s1` | 10 | 5 | 50 | 0 |
| `eval_outer2_s1` | 10 | 3 | 30 | 0 |
| `eval_outer3_s1` | 10 | 4 | 40 | 0 |
| `taskval_outer1_candidate` | 10 | 6 | 60 | 0 |
| `taskval_outer1_parent` | 10 | 4 | 40 | 0 |
| `taskval_outer2_candidate` | 10 | 8 | 80 | 0 |
| `taskval_outer2_parent` | 10 | 8 | 80 | 0 |
| `taskval_outer3_candidate` | 10 | 6 | 60 | 0 |
| `taskval_outer3_parent` | 10 | 6 | 60 | 0 |

`cval_outer1` 行为：`obs_repeat 0.2684`、`revisit 0.2768`、`deg 0/0.00`、`zero_disp 0`、`uniq_states_mean 32.8`。

supernode：

| outer | task_genid | n_valid | val_mean | task_val_delta | verdict_stability | verified/hits | unsupported | basis |
|---|---|---|---|---|---|---|---|---|
| 1 | 2 | 3 | 0.5 | **+0.20** | 1.0 | 3 / 3 | 2 | `issue_key_checks` |
| 2 | 5 | 3 | 0.3 | 0.00 | 1.0 | 3 / 3 | 1 | `issue_key_checks` |
| 3 | 8 | 3 | 0.4 | 0.00 | 1.0 | 2 / 2 | 2 | `issue_key_checks` |

---

## 7. 代码谱系

数据源：`ckpt/code` 的 git 树

```
7f5407d  task gen 8 parent 6   task_agent.py  +36 −2
60c6a8c  task gen 7 parent 6   task_agent.py  +38 −3
a53d80c  task gen 6 parent 5   task_agent.py  +50 −1
daf189e  initial
```

- gen0–gen5 六代 `code_patch.applied = false`，`rejected_reason = null`（未提出代码补丁）
- gen6、gen7、gen8 三代 `applied = true`
- `deep_edit_dropped` 事件：**0 次**

三代补丁改动要点（`git show`）：

| commit | 改动内容 |
|---|---|
| `a53d80c` | 新增模块级 `_STALL_STATE`；在任务输入与上一步逐字节相同时递增计数，向本步指令注入三级提示（`STALL WARNING` / `STALL ESCALATION` / `STALL CRITICAL`） |
| `60c6a8c` | 同一失速机制的另一个分支（38 行） |
| `7f5407d` | `pick up` / `drop` / `toggle` 空操作单独分支（`FAILED INTERACT` 提示）；同时把渲染的 `history` 截断到最近 3 条 |

---

## 8. 设计演化

数据源：`runs/<genid>/patch_receipt.json` 的 `design`

| gen | ops | prompt_changed | tools_added | tools_removed | dynamic_keys_added | cost_keys_changed | code_patch.applied |
|---|---|---|---|---|---|---|---|
| 0 | 2 | True | 1 | 0 | 0 | 0 | False |
| 1 | 0 | False | 0 | 0 | 0 | 0 | False |
| 2 | 6 | True | 0 | 0 | 0 | 1 | False |
| 3 | 3 | True | 0 | 0 | 0 | 1 | False |
| 4 | 6 | True | 0 | 0 | 0 | 1 | False |
| 5 | 4 | True | 0 | 0 | 0 | 1 | False |
| 6 | 4 | False | 0 | 0 | 0 | 0 | True |
| 7 | 6 | True | 0 | 0 | 0 | 0 | True |
| 8 | 7 | True | 0 | 0 | 0 | 0 | True |

任务端每代实际装配的 toolset（`toolset.selected_assembled`）：九代均为 `['ctx_note.py']`。

planner / evaluator 自改进座位装配：planner = `ctx_index, ctx_fetch, ctx_usage, ctx_pin, ctx_note, ctx_view`；evaluator = 上述 6 个 + `trajectory_quality, hard_failure, reward_hacking, rule_violation`（三个 outer 一致）。

`toolset.selected_requested` 与 `selected_assembled` 每代均为 `1/1`；`component_drift`、`catalog_stale`、`design_stripped`、`design_restored` 均为空。

---

## 9. challenge ledger

数据源：`ckpt/challenges/ledger.json`、`logs/events.jsonl*`

`authoring`：`{rounds: 9, missed: 1, last_genid: "0", last_proposals: 1, last_admitted: 1, last_citable_families: 3, last_reason: "no_proposal_despite_citable"}`

| id | defect_class | family | issue | status | 裁决 |
|---|---|---|---|---|---|
| `ch-1-1-0` | `process.dead-end` | putnext | `g1/i-1` | consumed | `VERIFIED_REPAIR`（parent_present_child_absent，`balrog_mechanical_v1`） |
| `ch-1-2-0` | `process.dead-end` | putnext | `g2/i-1` | consumed | `VERIFIED_REPAIR`（同上） |
| `ch-2-3-0` | `process.dead-end` | putnext | `g3/i-1` | consumed | `VERIFIED_REPAIR`（同上） |
| `ch-3-7-0` | `process.dead-end` | open | `g7/i-2` | materialized | –（运行结束，未消费） |
| `ch-3-8-0` | `process.dead-end` | putnext | `g8/i-2` | materialized | –（运行结束，未消费） |

事件计数：

```
9  challenge_citable          5  challenge_locked        3  challenge_consumed
3  challenge_settled          3  challenge_response_audit 3  challenge_episodes_registered
3  challenge_config           3  challenge_broker_mirror  3  challenge_fitness_status
1  challenge_val_ready        1  challenge_val_feedback_ready
2  challenge_val_skipped      1  challenge_authoring_missed
```

`challenge_val_ready` 轮次 `cval_outer1`：5 episodes，solved 3，prog 60。

---

## 10. issue ledger

数据源：`ckpt/issues/ledger.json`

| key | owner | raised | judged | judged_fixed | verified | hits | unsupported | stances | first/last outer | last_verdict | status |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `process.dead-end` | planner | 9 | 6 | 1 | 1 | 1 | 5 | acted 3, acted_differently 2 | 1 / 3 | unfixed | open |
| `cost.tokens` | planner | 9 | 6 | 0 | 6 | 6 | 0 | acted_differently 3, acted 2 | 1 / 3 | unfixed | open |
| `calibration.under-prediction` | evaluator | 3 | 1 | 1 | 1 | 1 | 0 | out_of_scope 1 | 1 / 3 | reopened | open |

---

## 11. 成本

数据源：网关 `/api/pricing` 比率 × 各座位实测 token；计费口径 500,000 quota = 1 USD。
task 座位的 prompt/completion 拆分按 0.75 / 0.25 估算（`agent/llm_withtools.py` 的
proxy audit 只记总量）。

| 座位 | tokens | quota | USD |
|---|---|---|---|
| task / g0 | 2,009,944 | 914,524 | 1.829 |
| task / g1 | 2,086,237 | 949,237 | 1.898 |
| task / g2 | 2,074,876 | 944,068 | 1.888 |
| task / g3 | 2,793,746 | 1,271,154 | 2.542 |
| task / g4 | 1,427,716 | 649,610 | 1.299 |
| task / g5 | 1,548,705 | 704,660 | 1.409 |
| task / g6 | 1,387,861 | 631,476 | 1.263 |
| task / g7 | 1,464,714 | 666,444 | 1.333 |
| task / g8 | 1,456,025 | 662,491 | 1.325 |
| planner_plan（9 代合计） | 3,467,944 | 742,897 | 1.486 |
| evaluator_evaluate（9 代合计） | 6,820,236 | 1,402,447 | 2.805 |
| planner / self_improve ×3 | 277,314 | 62,270 | 0.124 |
| evaluator / self_improve ×3 | 193,883 | 45,267 | 0.091 |
| **total（决策座位）** | **27,009,201** | **9,646,563** | **19.293** |

派生量：`$0.070 / episode`（275 episodes，含评测轮）、`$2.14 / 决策代`（9 代）。

> 口径说明：本表 token 来自 `cost.json` / `cost_sessions.jsonl`，只覆盖**训练代与角色自改进座位**；
> §12 的 36.65 M 来自代理审计的 `llm_call` 行，额外包含定根评测、`taskval`、`cval` 轮次。
> 两张表的分母不同，不能相加比较。

主要定价（relay 表）：`glm-5.3-flash` `model_ratio=0.2`、`completion_ratio=3.5`；
task 使用 `gpt-4.1-mini` 比率。

---

## 12. LLM 流量与延迟

数据源：`logs/events.jsonl*` 的 `llm_call`（代理审计，全部 3 个分段）
分母为全部 `llm_call` 行；只读 `events.jsonl` 单段会漏掉较早的一半。

| 角色 | calls | tokens | p50 延迟 | p95 延迟 | 状态分布 |
|---|---|---|---|---|---|
| task | 19,512 | 25,427,213 | 2.3 s | 5.8 s | 200: 18,060 / 429: 1,446 / 502: 6 |
| planner | 132 | 4,206,315 | 14.1 s | 67.1 s | 200: 131 / 502: 1 |
| evaluator | 128 | 7,014,119 | 13.4 s | 48.1 s | 200: 128 |

合计 token **36.65 M**。429 占 task 调用 **7.41%**；502 合计 7 次。

---

## 13. 上下文管理

数据源：`events.jsonl*` 的 `cm_view` / `cm_send_fact`，以及 `runs/<genid>/cost.json` 的 `task_cm`

| 指标 | 值 |
|---|---|
| `cm_view` 事件数 | 18,319 |
| `substituted` 块数 | 363 |
| `saved_chars` 合计 | 1,019,584 |
| `cm_send_fact` 中 `drift` 非零 | 0 |
| `cm_send_fact` 中 `mismatch` 非空 | 0 |
| task 侧 `cm_view_turns` | 11,576 |
| task 侧 `cm_send_facts` | 11,576 |
| `cm_send_mismatches` | 0 |
| `cm_send_unrendered` | 0 |
| `cm_violations` | 0 |
| `cm_face_violations` | 0 |
| `cm_policy_failures` / `cm_policy_disabled` | 0 / false |
| `cm_assembly_failures` / `cm_assembly_disabled` | 0 / false |

对账：task 侧 `cm_view_turns` = 9 代 `llm_calls_total` 之和（1481+1546+1417+1737+891+1050+941+1376+1137 = 11,576）。

---

## 14. 完整性计数

数据源：`logs/events.jsonl*` 全量事件类型计数（总计 56,910 条）

| 事件 | 次数 |
|---|---|
| `cm_traj_skipped` | 23 |
| `workspace_purge_skipped` | 1 |
| `stagnation_break` | 1 |
| `deep_edit_dropped` | **0** |
| `planner_failed` / `evaluator_failed` | 0 / 0 |
| `inner_invalid` | 0 |
| `task_round_degraded` / `supernode_eval_degraded` | 0 / 0 |
| `cm_view_retracted` | 0 |
| `patch_rejected` / `patch_baseline_drift` | 0 / 0 |

`driver_done` 已写入（`logs/events.jsonl` 计 1 次），无残留进程。

---

## 15. 本运行对应的代码修复与回归测试

本运行使用的代码包含以下改动，其回归结果（本机执行）：

| 套件 | 结果 |
|---|---|
| `scripts/local/test_ast_deleted_file.py`（本地） | 6 / 6 checks |
| `scripts/local/test_unregistered_component_note.py`（本地） | 7 / 7 checks |
| `scripts/local/test_crlf_patch.py`（本地） | 18 / 18 checks |
| `scripts/local/test_deep_write_roundtrip.py`（本地，root） | 29 ok / 0 failed |
| `scripts/local/run_framework_suites.sh`（本地，14 套件） | 全部 rc=0 |
| `compileall`（`gan/framework/ast_checker.py`、`gan/tools/work/common/edit_source.py`） | 通过 |

> `scripts/local/` 为本地维护、按 `.gitignore` 不入库；上表仅记录执行结果。

改动点：

1. `gan/framework/ast_checker.py:validate_files` —— 变更列表中在 `code_root` 下**不存在**的
   `.py` 路径跳过（该路径是补丁刚删除的文件）；仍存在但不可读的路径保持拒绝。
   原行为对该类路径返回 `unreadable: [Errno 2]`，被 `code_repo.py` 归类为
   `unsafe capability in agent source`。
2. `gan/tools/work/common/edit_source.py:_registered_component_note` —— 对位于
   `gan/components/**` 且不属于任何注册表条目的 `.py` 文件，在变更返回文本中追加提示
   （引用提交门槛的拒绝理由）。
3. `gan/design/seeds/planner.md` —— 新增三条规则：新增组件须同会话登记且 `module` 路径一致；
   被拒后不得原样重提；深删须条目与文件落在同一补丁。

---

## 附：复现路径

所有数字来自运行目录内的 artifact，不含外部状态：

| 章节 | artifact |
|---|---|
| §2、§3、§4 | `runs/<genid>/report.json` |
| §5 | `runs/<genid>/eval.json` |
| §6 | `runs/<round>/report.json`、`ckpt/supernodes/outer_<N>.json` |
| §7 | `ckpt/code`（git 树） |
| §8 | `runs/<genid>/patch_receipt.json` |
| §9 | `ckpt/challenges/ledger.json`、`logs/events.jsonl*` |
| §10 | `ckpt/issues/ledger.json` |
| §11 | `runs/<genid>/cost.json`、`logs/cost_sessions.jsonl`、网关 `/api/pricing` |
| §12、§13、§14 | `logs/events.jsonl*`（**必须包含全部轮转分段**） |
