# 20. Workspace 清理、评估准入/计分拆分、工具参数别名

日期：2026-11-11
状态：已实现（1/2/3）；§9 evaluate 席位工具调用预算统一（一处声明、零派生）；3.A 明确延后，未实现；第 6 项（issue board / 撤回 / 误报聚合）见 §6，同日追加；§7（patch 字段主语/二义、`accepted` 语义）随后追加；§8 为 split layout 两批：§8.1-§8.6 修「权威根 vs 派生视图」（第一批），§8.7 落地 P0-A（角色运行时投影按 owner 装配）、**默认布局切 split**、启动参数与 manifest 守卫、outer-select 的 design–code 对齐、离线分析器适配（第二批）。split 的端到端冒烟仍是未验证项（§8.7.8）。
范围：本文件是新开的第 20 号文档，不修改既有文档正文。第 6 项按约定追加在本文件（不另开 21 号）。

---

## 0. 本轮范围

本轮实现三组互相独立、但都影响实验有效性的修改：

1. **父侧 workspace 清理硬化**
   - 父侧是唯一 owner；
   - 清理失败 quarantine；
   - grants / trajectory scopes 在任何结果下都撤销；
   - 修正目录 ACL mask，避免 role 能读不能删。

2. **工具参数别名与失败提示**
   - 信封协议冻结；
   - 工具参数别名跟随工具；
   - schema 驱动的缺参/近义 key/enum 提示；
   - 兼容 `input_schema` 与 `params_schema` 两种声明。

3. **“是否交予 evaluate”与“是否计分”拆分**
   - admission：normal / process_only / skip_infra；
   - benchmark_score 与 fitness_score 分离；
   - coverage=0 不再产生伪 benchmark 0；
   - 框架失败不进入正常 evaluator。

**3.A 不在本轮范围**：planner 的修改导致 task agent 无法正常运行的“回归审查”
（regression_review / planner fault owner）仅在本文件记录为后续项，不实现。

---

## 1. 父侧 workspace 清理

### 1.1 决策

- 删除角色子进程里的 `_purge_role_workspace()` 调用；workspace 生命周期由
  `gan/framework/role_process.py:RoleProcess.call` 的
  `finally: broker.end_session()` 统一负责。
- `AccessBroker._reset_session()` / `clear_workspace()` 在 purge 失败时
  把整棵 instance/role 目录 **rename** 到
  `workspaces/_quarantine/<role>/...`。
  rename 只需要父侧对上级目录有写权限，不需要进入 role-owned 的 `0700`
  子树。
- 任何清理结果都必须撤销：
  - `grants`
  - `_trajectory_scopes`
- `_grant_concrete()` 完成后统一把 workspace 目录 chmod 为 `0770`，
  修正 `copytree` 保留 0755 导致的 ACL mask `r-x`（role 能读不能 unlink）。
- quarantine 是失败证据，不参与任何读取；其清理/保留策略后续单独定义。
- `workspaces/_backup/` 是设计内备份，不属于 workspace 清理失败；本轮不改变其保留策略。

### 1.2 代码

| 文件 | 改动 |
|---|---|
| `gan/framework/role_process.py` | 删除 child purge；保留父侧 end_session |
| `gan/framework/access.py` | quarantine、grants/scopes 保证、目录 0770 |
| `gan/framework/loop.py` | 清理失败事件仍由 broker 记录；outer refresh 不再依赖 stale tree |

### 1.3 结果

正常结束：

```text
src/ 下无普通文件
.gan_base 不存在
grants 为空
trajectory_scopes 为空
```

异常结束：

```text
workspace_cleanup_failed 事件
quarantine_path 记录
旧树 rename 到 _quarantine
新 workspace 为空
```

不再出现 gen2 的：

```text
PermissionError: [Errno 13] Permission denied: 'bash.py'
```

---

## 2. 工具参数别名与失败提示

### 2.1 三层边界

```text
冻结协议层：tool_input / input / arguments / args / 顶层参数
可进化层：各工具自己的 param_aliases
可选兼容层：旧工具别名（本轮不扩大中央表）
```

- `input` / `arguments` / `args` / 顶层参数是 **信封**，不是工具参数；
  由 `agent/llm_withtools.py` 归一化，并记录 `input_source`。
- `param_aliases` 写在工具自己的 `tool_info()` 中；agent 改工具参数时
  同一次 patch 更新别名。
- 不再维护“框架知道所有工具参数名”的中央表。

### 2.2 schema 适配

工具存在两种声明：

- `input_schema`（JSON Schema）
- `params_schema`（映射 + function signature 提供 required/default）

`_entry_schema()` 统一两者；`params_schema` 的 required 由函数签名推导
（有默认值的参数不算 required）。没有 schema / malformed schema 时保持
历史 P-b 契约：不做 presence 检查，交给 TypeError 回退。

### 2.3 诊断行为

- 已声明的 `param_aliases`：自动映射，记录 `param_alias_used`；
- 未声明的近义 key：报错 + `Hint: received "..."; did you mean "..."?`；
- enum 值错误：附允许值（advisory，不改变 dispatch 是否执行）；
- 不猜测 `content` / `path` / `feedback` 等自由文本；
- 不回显 content；
- 所有提示有长度上限。

### 2.4 已加别名

| 工具 | 别名 |
|---|---|
| `write_file` | `file_path`/`filename` -> `path`；`text` -> `content` |
| `bash` | `cmd`/`script` -> `command` |
| `edit_source` | `file_path` -> `path`；`old_string` -> `old_str`；`new_string` -> `new_str` |
| `editor` | 同上 |

### 2.5 校验

`agent/tools/__init__.py::_schema_issue` 现在：

- 支持 `params_schema`；
- 校验 `param_aliases`：
  - target 必须是已声明 property；
  - source 不能已是 property；
  - 不能使用信封保留键；
  - 最多 8 条；
  - 只允许一跳。

非法 alias 会让工具 LOAD/commit 明确失败，不静默降级。

### 2.6 审计

新增 trajectory 事件：

```text
tool_call.input_source = input | arguments | args | top_level
tool_param_alias_used
tool_arg_hint
```

---

## 3. 评估准入与计分拆分

### 3.1 两个独立决策

```text
A. admission: 是否把这个 generation 交给 evaluator
B. scoring:   是否有 benchmark score / fitness
```

### 3.2 admission

| admission | 含义 | evaluator |
|---|---|---|
| `normal` | 有有效样本 | 正常评估 + 计分 |
| `process_only` | 无有效样本，但失败可归因于 task agent | 只评估过程，无 benchmark |
| `skip_infra` | 框架/基础设施失败 | 不进入正常 evaluator |

### 3.3 计分

```text
score_status = ok | partial | task_failed | invalid | failed
benchmark_score = 0..1 | None
fitness_score   = 0..1 | None
```

规则：

- `coverage == 0` 时 **benchmark_score 必须为 None**，不能是 0.0；
- `task_failed`：benchmark=None，fitness=0，valid_parent=False；
- `invalid`：benchmark=None，fitness=None，不进入 stagnation / val；
- `partial` 只在 coverage > 0 时成立；
- `val_mean` 只在 val coverage > 0 时写。

### 3.4 框架失败如何识别

新增 polyglot delivery audit：

```json
{
  "rows": 16,
  "nonempty": 16,
  "diff": 0,
  "blank": 0
}
```

判定：

- `nonempty > 0` 且 `diff == 0`：父侧交付链把 workspace 变成了 prose
  → `skip_infra / framework / delivery`；
- `nonempty == 0`：task agent 没产出 → `process_only / task_agent / task_run`；
- `diff > 0`：artifact 到达 gate，全 rejected → `process_only / task_agent / delivery`；
- 无 report / harness rc != 0 → `skip_infra / framework / harness`；
- 无法归因 → `skip_infra / framework / unknown`。

### 3.5 行为

- `skip_infra`：
  - 记录 `eval_skipped_infra` + `run_degraded`；
  - 不调用 evaluator；
  - `_finalize_invalid_node(..., "framework_infra")`；
  - 不产生 task-agent issue。
- `process_only`：
  - 调用 evaluator（blind；无 benchmark reveal）；
  - run_summary 携带 admission / fault_owner / failure_stage / delivery_audit；
  - 不产生 benchmark score；
  - 节点不可作为 parent。
- `normal` / `partial`：原路径。

### 3.6 明确延后

**3.A planner-caused task agent 无法运行**：

- 本轮不实现 `regression_review`；
- 不做 planner fault owner 分类；
- 不把 bootstrap regression 转为 planner 反馈；
- 若后续出现，先记录为待办，不在本实现中猜测归属。

---

## 4. 验证

已运行：

```text
scripts/local/test_workspace_cleanup.py        11/11
scripts/local/test_admission_scoring.py        12/12
scripts/local/test_tool_arg_hints.py           18/18
scripts/local/test_polyglot_delivery_chain.py  12/12
scripts/local/test_polyglot_empty_patch_repair.py 20/20
scripts/local/test_polyglot_patch_builder.py   14/14
scripts/local/test_polyglot_patch_repair.py    10/10
scripts/local/test_polyglot_gate_wiring.py     all checks
scripts/local/test_polyglot_sandbox_write.py   all checks
scripts/local/test_projection_hygiene.py       7/7
scripts/local/test_task_env_mirror.py          all checks
scripts/local/test_cm_eval_seat.py             35/35
scripts/local/test_acl_reclaim_race.py         7/7
scripts/local/test_stage0_eval_sanity.py       PASS
scripts/local/run_tool_regression.py           7/7 suites
```

已知既有失败：`scripts/local/test_resume_offline.py` 在干净 HEAD 上同样失败
（P1/P2 genid 断言），不是本轮引入。

---

## 5. 未做的事

- 未改 eval 轮的代码/配置继承（当前仍从 initial 开始）；属另一条工作线。
- 未实现 planner-caused bootstrap regression 的回归审查（3.A）。
- 未改 `workspaces/_backup` 的保留策略。
- 未把 issue_id 自动分配/语义合并纳入本轮。

---

## 6. Issue 可见性 / 可修改性 / 撤回与误报聚合（追加，同日）

本节按约定追加在第 20 号文档内（不另开 21 号），内容与前五节独立。

### 6.0 问题与范围

原先 evaluator 的 issue 只有一条写入通道（`report_issue` 追加），而"看到已有 issue"
完全依赖对话历史：blind 阶段由指令注入上一轮的清单，reveal 阶段只能从
`msg_history` 里回溯——**CM 的 slice/compact 一旦裁掉那些 tool result，"可见"就成了
概率事件**。同时 `report_issue` 不能改、不能撤，一条盲评期的错误发现会一路进
planner，白烧一轮 `respond_issue` 预算。

本轮做（只做这四件事）：

1. **issue board**：两阶段各有明确视图（J / C / R）；
2. **可修改**：`amend_issue`；
3. **可撤回**：`retract_issue` + 单点过滤缝 + 审计留痕；
4. **可观测**：`judge_fix` 改为最终值，并把"报告卫生"聚合注入 evaluator 的
   self-improve。

不做：签名/去重/merge、verdict 的 phase 戳、`carried_over` 可判、
`out_of_scope` 细分、`concede_issue`、补 checker（见 §6.9）。

### 6.1 board：三个集合，两个视图，一份存储

集合定义：

| 集合 | 内容 | 来源 |
|---|---|---|
| **J** | 上一轮的 issues（带限定 `issue_id`） | `parent_feedback["issues"]` |
| **C** | 跨 outer 的病史投影（无 id、无处方） | `issue_ledger.carried_over` |
| **R** | 本轮 issues | `EvalContext.issues` |

视图：

| 集合 | blind | reveal |
|---|---|---|
| J | 全量 + "逐条 `judge_fix`" | 全量 + "把判决做完"：列出仍未判的 id；**再判可覆盖，交付最终值** |
| C | 全量 + "context only，不要 `judge_fix`" | **不注入** |
| R | 空（本轮由它自己写） | 全量 + `amend_issue` / `retract_issue` 说明 + 已撤回列表 |

三条设计约束：

- **J 在 reveal 只显示"有没有判过"，不显示判成什么**。否则第二次看会被第一次的结论
  锚定，"补完"退化为"确认"。
- **C 不进 reveal**：它是跨 outer 病史，因果链已断，从来不是合法的 `judge_fix` 目标；
  在 reveal 再给一遍只会挤占上下文。
- **不新建第二个 store**：board 是渲染层，数据仍在 `EvalContext` + 调用方传入的
  J/C 投影里。两阶段共享同一个 `EvalContext`，因此"同一判决者的两阶段"是结构事实。

实现：`gan/roles/evaluator.py:_issue_board(phase, parent_feedback, carried_over, ctx)`，
`_blind_instruction` 与 `_reveal_instruction` 各自调用一次（后者签名新增
`parent_feedback` / `ctx`）。

### 6.2 reveal 的定性：同一判决者的"补完 + 精修"

历史依据（这也是本轮所有取舍的前提）：

| 证据 | 内容 |
|---|---|
| 初版指令（首提交 `6028260`） | `Do a deep evaluation: compare with your blind prediction, refine issues, run the remaining eval points` —— 对照 / 精修 / 补做，三件事都不是"重判" |
| 检查步骤时序（`docs/archive/4_v1实现和v2改动.md` §7.3） | `judge_fix` 的设计位置是**下一轮的 blind**（issue 清单只在 blind 注入），reveal 用它是"补位" |
| 预测闸门（docs/17 §16.1） | reveal 阶段录 `predicted_score` 被判为 "post-hoc value masquerading as a blind prediction"，直接关闸门——框架对"声称是盲评的信号"零容忍 |
| 座位预算 | blind 15 / reveal 6：主体工作在 blind，reveal 是收尾 |
| 隔离设计（`docs/9` §5.3） | reveal 是"分数进入的时点"，被定义成隔离边界，不是第二次评审 |

因此：

> **reveal 不是独立重判**（同一会话、同一上下文、更小预算）；**也不只是修正结论**
> （它还独占剩余 eval points 与 source access）。它是**同一判决者在知情条件下的收敛
> 阶段**。

推论：`judge_fix` 在 reveal 可用是符合定性的；但要按"最终值"理解，不能假装那是
一次独立复核。

### 6.3 最终值语义（judge_fix 与 issue）

- `EvalContext.add_fix_verdict` 改为 **按 `issue_id` upsert**：命中则原地替换，未命中
  才追加。返回 `recorded` / `updated`，工具据此告知模型"覆盖了前一次"。
- 这条同时修掉一个实测缺陷：ledger 的 `judged` / `judged_fixed` / `verified` / `hits`
  按 observation 逐条累加且无去重，同一个 issue 在 blind 与 reveal 各判一次就会被折叠
  两次（本 run 实测 `other.new` raised=1 却 judged=2 / judged_fixed=2；`runs/4` 的
  `g3/i-2` 甚至出现 blind=True → reveal=False 的一对自相矛盾判决）。
- **不再加 phase 戳**：判决是"最终结论"，不是"两个独立样本"；需要在离线区分盲评准确率
  与后见准确率的诉求，本轮明确放弃（代价已记录在 §6.9）。
- **不改 `verdict_stability_basis`**。该字段编码的是**真值来源**
  （`"issue_key_checks"` = 逐 issue、机械 checker 比对父/子节点事实），而本轮的改动只
  改变"进入统计的判决集合"，没有改变真值怎么算。换值会变成 mislabel（把一个未变的
  定义写成一个新定义），而且它没有运行时读者，收益为零。

### 6.4 撤回（retract_issue）

语义：**evaluator 承认自己报错了，在交付前撤回**。

- **pre-delivery 是结构保证**：撤回发生在 `evaluate()` 内，而 planner 只读取
  `make_feedback` 的产物，所以撤回的条目永远不会被投递、不会被 `judge_fix`、
  不会被记为 `raised`。
- **单点过滤缝**：`gan/framework/loop.py:_delivered_issues(ctx)`，只在
  `child.meta["feedback"] = make_feedback(issues=_delivered_issues(ctx), ...)` 这一处
  使用。五个下游消费端因此自动一致：planner 注入、下一轮判定集、ledger `raised`、
  feedback digest、supernode 的 `issues_per_task` / severity 分布。
- **审计留痕不依赖过滤缝**：`runs/<genid>/eval.json` 在更早的 `_write_eval` 里写的是
  **完整** `ctx.issues`（含 `retracted` / `retract_reason`），所以撤回永不被擦除，只是
  不投递。另记一条 `issue_retracted` 事件（只含 id / key / reason 长度）。
- **理由强制**（≥10 字符）：没有理由的撤回不可审计，而留痕正是这个操作的唯一价值。
- **边界**：只能撤**本轮**的 issue（上一轮已冻结，只能 `judge_fix`）；只能撤未撤回的
  （幂等）；撤回后不可再 `amend`（发现是真的就作为新 issue 重报）。
- **ledger**：新增 `retracted` 观测（5 种 kind 之一）与 `retracted` 计数；它**不参与**
  `status` 推导，也**不**算 `raised`。`carried_over` 新增守卫
  `raised <= 0 -> skip`：否则"只被撤回、从未被 raise"的 key 会以 `open` 身份泄漏回
  小抄，等于把一次自我纠错变成"仍未结案"。

### 6.5 修改（amend_issue）

- 可改：`description` / `severity` / `evidence` / `suggested_fix`。
- `issue_key`：**仅当当前值还是 `other.new`**（escape hatch 误键的唯一出口）；已定型的
  key 属于身份，不允许改。
- 不可改：`issue_id`（框架所有权）、`retracted` / `retract_reason`。
- 目标必须是**本轮** issue；错误信息要可行动（列出本轮可用的 id）。
- **冻结不需要新机制**：`EvalContext` 的生命周期就是一次 `evaluate()`，`eval.json` 在其
  返回后立刻写，所以"阶段结束后不可改"是结构性成立的——真正需要的只是"不要在 blind
  结束就冻结"。

### 6.6 误报聚合（注入 evaluator 的 self-improve）

两条信号必须分开，因为偏差方向相反：

| 信号 | 谁产生 | 偏差方向 | 含义 |
|---|---|---|---|
| `retracted` | evaluator 自己 | **低估**（沉默比撤回便宜） | 自纠，承认性证据 |
| `disputed` | planner | **高估**（推掉工作量比承认便宜） | 第三方指控 |

两者在同一条 issue 上**互斥**（撤回的条目不会到达 planner），所以是**分区**而不是交集。

桶定义（互斥、完备，`reported == Σ buckets`）：

| 桶 | 条件 |
|---|---|
| `retracted` | `eval.json.issues[].retracted == true` |
| `disputed` | 未撤回 ∧ `accepted=false` ∧ stance=`disputed` |
| `declined` | 未撤回 ∧ `accepted=false` ∧ stance=`out_of_scope` |
| `deferred` | stance=`deferred` |
| `absorbed` | `accepted=true`（且非 deferred） |
| `ignored` | 无 response，或 `accepted=false` 且无 stance |

正交的**判定轴**（不属于误报）：`judged_fixed` / `judged_unfixed` / `unjudged`。
`judged_unfixed` 是"问题有效但没修好"，`unjudged` 是"该判没判"，都不是报告缺陷。

只报**两条率**：`retract = retracted/reported`、`dispute = disputed/reported`。
**绝不合成一个"误报率"**——两个方向偏差相加没有可解释含义。

**不做 `out_of_scope` 细分**（本轮明确裁决）：

- `owner_of(key)` 是可靠的静态路由表，但它是**类别到归属的提示**，不是**单实例归属
  真值**：key 由模型选择，且非法/不确定的键会被 `normalize_issue_key` 折叠到
  `other.new`（owner=planner）；同一个 key（如 `cost.tokens`）在不同实例里也可能确实
  属于框架侧（harness 重试导致的 token 爆炸）。用它给"某一次拒绝"定性，精度上限就是
  "e 选键准确率 × 类别—归属一致性"，而这两者都无真值可校验（本轮不补 checker）。
- 基率为 0：本 run 五个 outer、69 次 raise 中 `disputed` / `out_of_scope` / `deferred`
  **各 0 次**（全是 `acted` / `acted_differently`）。细分桶全空，n=0 下任何误判都是 100%。
- 残余不可区分：要区分"真逃避"与"e 选错键"，需要 planner 声明"应为哪个 key"，那是新
  协议字段（且会给 stance 引入可说服通道）。本轮不做 → 登记为风险。

因此 `out_of_scope` 与 `deferred` 一样只作计数，**不进入误报口径**。

**红线**：`issue_hygiene` 不接 `F_e`、不进 supernode 的 fitness 输入、不加奖惩。一旦
"误报"能影响分数，最优策略就是"不撤回、少报告"，误报从可见退化为沉默。

数据源与口径（实现：`loop._issue_hygiene(outer_genids)`）：

- 分母 = `eval.json` 的**完整** issues（含撤回）——不能用 `meta["feedback"]["issues"]`
  （已过滤），否则分子分母同时缩水，两条率双双虚高；
- p 侧信号 = child 节点的 `records[op=respond_issue]`（projected，无自由文本），
  按 `issue_id` join（id 已由 `_qualify_issue_ids` 盖成 `g<genid>/i-N`，跨轮唯一）；
- 只统计"planner 轮次已经发生"的 round，其余记 `pending_rounds`，保证分区精确；
- 注入位置：`recent["issue_hygiene"]` → `Evaluator.self_improve` 新增
  `## Your reporting hygiene` 一节；同时记一条 `issue_hygiene` 事件。

### 6.7 代码改动

| 文件 | 改动 |
|---|---|
| `gan/framework/context.py` | `add_fix_verdict` upsert（最终值）；新增 `find_issue` / `amend_issue` / `retract_issue`；白名单与理由长度常量 |
| `gan/roles/evaluator.py` | 新增 `_issue_board`（J/C/R × blind/reveal）；`_blind_instruction` / `_reveal_instruction` 接入（reveal 新增 `parent_feedback` / `ctx` 参数）；self-improve 新增 reporting-hygiene 一节 |
| `gan/tools/work/evaluator/amend_issue.py` | 新增（always-on 自动发现，无需改 registry） |
| `gan/tools/work/evaluator/retract_issue.py` | 新增 |
| `gan/tools/work/evaluator/judge_fix.py` | 最终值语义；返回 `recorded`/`updated` |
| `gan/tools/work/evaluator/report_issue.py` | 文档：本轮可 amend / retract |
| `gan/framework/loop.py` | `_delivered_issues` 过滤缝（唯一）；`issue_retracted` 事件；`_read_eval_record` / `_read_eval_issues`；ledger 的 `retracted` 观测；`_issue_hygiene` + `issue_hygiene` 事件；`_fill_self_improve_payloads` 新增 `outer_genids` |
| `gan/framework/issue_ledger.py` | `retracted` kind + 计数 + `_blank` 字段 + `carried_over` 的 `raised<=0` 守卫；`summary()` 暴露 `retracted` 总数 |
| `gan/design/seeds/planner.md` | `out_of_scope` 的适用边界（只有 framework/evaluator owner 合法；其余请用 `disputed` 并指出应为哪个 key） |
| `gan/design/seeds/evaluator.md` | 落点解释修正（`disputed` 才是"不认同"，`out_of_scope` 不构成误报）；说明可 amend/retract 与 `judge_fix` 最终值 |

### 6.11 冒烟后修复（同日第二批）

| 文件 | 改动 |
|---|---|
| `gan/framework/loop.py` | `_issue_hygiene` 改为 **stance 优先**分类（`disputed`/`out_of_scope`/`deferred` 由 stance 决定；`acted`/`acted_differently` → absorbed；只有无 stance 时才看 `accepted`）。依据见 §6.10：planner 一律填 `accepted=true`，把 `out_of_scope` 误记成 `absorbed` |
| `gan/roles/evaluator.py` | 新增 `unjudged_parent_issues(parent_feedback, ctx)`；**reveal 调用点按未判条数追加预算**（每条 +1 次调用）。依据见 §6.10：g3 的 reveal 把 6 次预算花在自省+amend 上，两条判决未补完 |
| `scripts/local/test_issue_board.py` | 新增 E9（stance 优先）、H1–H3（未判集合/预算余量），共 47 条断言 |

### 6.8 验证（离线）

```text
scripts/local/test_issue_board.py   43/43  （A 板面 / B 最终值 / C 撤回 / D 修改 / E 聚合 / F ledger / G 指令装配）
scripts/local/run_tool_regression.py  7/7 suites（deep 188 / batch6 57 / batch8 75 /
                                      c-dispatch 17 / dynamic-keys 77 / ledger 21 / session-universe 16）
scripts/local/test_blind_reveal_gate.py   all passed（evaluate 四形态 + IPC 精确键集）
scripts/local/test_projection_hygiene.py  7/7
scripts/local/test_admission_scoring.py   12/12
scripts/local/test_workspace_cleanup.py   11/11
scripts/local/test_cm_eval_seat.py        35/35
scripts/local/test_polyglot_val_eval.py   25/25
scripts/local/test_polyglot_gate_wiring.py all checks
scripts/local/test_stage0_eval_sanity.py  PASSED
scripts/local/test_frozen.py              PASSED
```

`test_issue_board.py` 的关键回归断言：

- E1/E2：分母取完整 `eval.json`，`reported == Σ buckets`；
- E4/E5：判定轴与报告轴分离，`reported - retracted == Σ verdicts`；
- E7：未发生 planner 轮次的 round 记 pending，不污染分区；
- F3：只被撤回、从未 raise 的 key 不进 `carried_over`；
- F6：同一 issue 被重复判 → ctx 只有一条 → ledger 只折叠一次（针对上面的双计缺陷）。

### 6.9 未做 / 已知取舍

1. **补 checker（本轮不做，仅登记）**。`verdict_stability` 的分子/分母来自
   `gan/framework/issue_checks.py`：18 个 key 中 8 个有单代 checker、1 个配对 checker，
   其余 10 个永远 `UNKNOWN`（不计 miss，但也不提供任何真值）。本 run 实测
   `design.contract-format`（raised 25 / judged 13 / verified 0）、
   `process.dead-end`（16 / 5 / 0）——"补 checker"= **判据 + 事实**两件事同时成立：

   | key | 需要的事实 | 判据方向 | 优先级 |
   |---|---|---|---|
   | `design.contract-format`（polyglot） | 已有 `report_summary.delivery_audit`（`rows/nonempty/diff/blank`） | `diff_rows < rows` 或 `evaluated_coverage==0` → PRESENT | 低（只改 checker 的域分派：label 域仍用 `contract_ok`） |
   | `calibration.under/over-prediction` | 已有 supernode `bias` | 配对：`predicted-actual` 的符号与幅度 | 低 |
   | `process.dead-end` | **缺**：每样本最大连续相同工具调用次数 / repeat-break 计数 | 超阈值 → PRESENT | 中（要加任务侧统计） |
   | `design.prompt-ineffective` | **缺**：prompt 变更事实挂到节点 + 行为分布 | 配对：prompt 变了但行为签名不变 | 中高 |
   | `generalization.overfit` | anchor / 非 anchor 拆分 + 足够样本 | 需要 `min_samples` 级 | 高，暂缓 |
   | `policy.under-discrimination` | 需要"显式 reject 信号"标注 | 现有事实无法判定 | 暂缓 |

2. **不做去重/合并**：planner 侧按 `issue_key` 仍是 1:N（同一缺陷多条），
   `evaluator_stats.issues_per_task` 偏高。这是有意的范围裁剪——身份由 `issue_key` +
   框架分配的 `g<genid>/i-N` 承担，去重只影响"卫生"与计数美观。
3. **无 verdict phase 戳**：因此 `verdict_stability` 的语义从"盲评判决准确率"变成
   "最终判决准确率"，且离线无法把两者拆开。已确认接受。
4. **`concede_issue` 未实现**：`disputed` 永远不能被 evaluator 认账，所以"双方一致认定
   误报"这一格在结构上不可表达。schema 未预留字段。
5. **`out_of_scope` 的既有漏洞（登记，不改）**：
   - 对 planner-owned 键，`out_of_scope` 在结构上没有指称对象（只有 p 能改 t），但
     `issue_ledger._classify` 把它与 `disputed` 一样计入 `declined`：连续 2 次 + 0 次确认
     修复 → `not_actionable` → 该 key 不再进小抄。于是 p 可以用两次"不归我"抹掉一条
     真实缺陷的跨轮记忆（重新上报也不会复活 `status`，除非某一轮真的被修好）。
   - 本轮不按 `owner` 拆分 `declined`（理由见 §6.6：owner 不是单实例真值，且基率为 0）。
     若后续要修，最小改动是：`declined = disputed + (out_of_scope if owner != planner else 0)`，
     并把 planner-owned 的 `out_of_scope` 记为独立的 `p_evaded` 计数、不改 `status`。
   - 种子文案已提示 p 不要滥用（§6.7），但这只是软约束。
6. **board 体积**：J 3000 / R 3000 / C 1200 字符级截断（沿用旧上限）；行数不设上限。

### 6.10 冒烟实测（2026-11-12，真实 API，polyglot）

**配置**：`/opt/rsi-gan/runs/polyglot/smoke6_1112_0145`，`--subset small --num_samples 2
--outer 2 --inner 2 --eval-subset val --eval-anchor-k 2 --eval-samples 1
--base-seed 20261112 --anchor-k 2`，模型 `openai/glm-5.3-flash`，预算取 loop.yaml 默认
（plan 20 / evaluate 15 / self-improve 15），single layout。总耗时 ≈ 68 min
（outer1 17:45–18:11，outer2 18:14–18:47，两届 val 评估 + 归档到 18:53）。

#### 结果一：交付链/准入拆分（§2/§3 的修改）确实生效

| 轮次 | 覆盖率 | patch gate | delivery_audit | admission | score |
|---|---|---|---|---|---|
| g0 | 1.0 | ok=2 rejected=0 no_pred=0 | rows=2 nonempty=2 diff=2 | normal | 0.0 |
| g1 | 1.0 | ok=2 rejected=0 no_pred=0 | rows=2 nonempty=2 diff=2 | normal | 0.5 |
| g2 | 1.0 | ok=2 rejected=0 no_pred=0 | rows=2 nonempty=2 diff=2 | normal | 0.5 |
| g3 | 1.0 | ok=2 rejected=0 no_pred=0 | rows=2 nonempty=2 diff=2 | normal | 0.0 |

对照上一轮（`evo_1110_2007_s1`，修复前）：320 行里 **319 rejected + 1 no_prediction，
coverage 恒 0，全部分数被钉在 0**。本轮 4/4 全部 `admission=normal`、`coverage=1.0`、
交付全是 diff，分数出现真实差异（0/0.5/0.5/0）。这是"prose 当交付"这条链修好的直接证据。

#### 结果二：issue board 按预期工作

| 轮次 | blind 注入 | reveal 注入 | 实际动作 |
|---|---|---|---|
| g0（本轮首轮） | J 空、C 空、**无 R** | J 空 + **R**（"This round's issues" / "The list freezes"） | blind: report_issue×2；reveal: **amend_issue×1** + report_issue×1（新增 i-3） |
| g1（同 outer） | **J 全量**（判 3 条） | J（"finalize the verdicts"）+ R | blind: **judge_fix×3**；reveal: **0 次 judge_fix**（板子提示"全部已判，只在有更强证据时重判"→ 无空转） |
| g2（跨 outer） | **C（carried_over）** + 无 J | J 空 + R | blind: report_issue×4；reveal: amend×1 + report×1 |
| g3（同 outer） | J 全量 | J（"Still unjudged: g2/i-4, g2/i-5"）+ R | blind: **judge_fix×3**；reveal: 6 次调用全是 read_session_trajectory×5 + amend×1，**两条仍未被判** |

- `carried_over` 在 g2 只以"病史"形态出现（`issue_key` + `owner`，无 id/无处方），并且
  evaluator **按提示用同一 key 重新检出**：`process.dead-end` 的 g2 版本描述里写着
  "Carried over from outer 1, still mildly present in gen 2"。
- `amend_issue` 被自然使用了 3 次（g0/i-1、g2/i-2、g3/i-2），全部发生在 reveal 阶段——
  与"最终值交付"的语义一致。
- `retract_issue` 本轮 **0 次使用**（撤回路径只有离线单测覆盖）。
- verdict 折叠无重复：每轮 `fix_verdicts` 的 `issue_id` 集合唯一；ledger 的 `judged`
  计数与"被判定过的轮次数"一致（`harness.infra` raised=4 / judged=2 = 两轮各判一次），
  上一轮那种 `raised=1 / judged=2` 的双计没有再出现。

#### 结果三：`issue_hygiene` 按口径产出（并暴露一个口径 bug）

实际事件（运行时口径）：

```json
outer1: reported=3  buckets={retracted:0, disputed:0, declined:0, deferred:0, absorbed:3, ignored:0}
        verdicts={judged_fixed:1, judged_unfixed:2, unjudged:0}  rates={retract:0.0, dispute:0.0}
outer2: reported=5  buckets={retracted:0, disputed:0, declined:0, deferred:0, absorbed:4, ignored:1}
        verdicts={judged_fixed:1, judged_unfixed:2, unjudged:2}  rates={retract:0.0, dispute:0.0}
```

两条不变量成立：`reported == Σbuckets`，`reported − retracted == Σverdicts`。

但 `declined=0` 是**错的**：本轮 planner 第一次真正用上了 `out_of_scope`
（`harness.infra` ×3 + `calibration.over-prediction` ×1，全部落在 framework/evaluator
owned 键上——种子的 owner 约束生效了），而它同时把 `accepted` 一律填 `true`。
原实现"先看 accepted"就把这些算成了 `absorbed`。**已修正为 stance 优先**（见 §6.11）：

```text
按 stance 重算：outer1 declined=2 absorbed=1；outer2 declined=1 absorbed=3 ignored=1
```

#### 结果四：本轮发现并修复的两个问题

1. **bucket 口径 bug**（上面那条）：`accepted` 是 planner 的默认值，`response_kind`
   才是具体主张；分类必须 stance 优先，`accepted` 只在无 stance 时兜底。
2. **reveal 预算不足以完成判决**：g3 的 reveal 阶段上限是
   `max(6, blind//3)=6`，模型把 6 次调用全花在 `read_session_trajectory×5 + amend×1`，
   尽管板子明确写了 "Still unjudged: g2/i-4, g2/i-5"，仍留下 2 条未判。
   修复：reveal 调用点按"仍未判的条数"追加预算（每条 1 次），把"补完判决"从
   "看模型心情"变成"有预算保证"。

#### 结果五：登记但本轮不修的三点

1. **`meta.patch_applied` 名义歧义 → 反复误报**：本轮 4 次 `harness.infra` 全部基于
   "`patch_applied=false, task_patch_files=[]` 所以 solution 没被应用"——但该字段是
   **planner 的代码补丁**是否落到 task agent 上，与"每题的 solution diff 是否被 harness
   应用"是两件事（`solution_patch_summary.ok=2`、`delivery_audit.diff=2` 已证明交付成功）。
   机械检查器其实已识破：两届 `outer_stats` 都是 `unsupported=1`（父代该缺陷本来就 ABSENT）。
   建议：投影层改名为 `task_agent_code_patch_applied`（或补一个 solution 侧事实），
   否则这个误报会一直占着 high severity 和 `carried_over` 名额。
2. **`harness.infra` 已进入 `not_actionable`**（2 次 `out_of_scope` + 0 次确认修复）。
   对 framework-owned 键这算合理（没人能修），但它也从此不再进小抄——"真实框架缺陷
   的提醒"会消失。与 §6.9-5 登记的是同一个机制，本轮按 owner 不拆分的裁决不做处理。
3. **evaluator 读不到 task 的产物目录**：`request_source_access` 对
   `work/<genid>/repo/...` 被拒绝（"outside your role's surface"）。它想核对
   "solution 是否真的被应用"，却只能靠 `meta.patch_applied` 猜——这正是第 1 点的成因。
   是否给 eval 席位一个只读的 solution 视图，是独立的一项权限决策。

---

# 7. 术语消歧：`agent_code_patch` 与 `accepted`

日期：2026-11-12（紧接 §6 冒烟实测）
范围：**只改 evaluator 可见的字段命名与语义说明 + cell 文案；零判定逻辑改动。**
动机：§6.10 结果五登记的两点——`meta.patch_applied` 的名义歧义（4 次 `harness.infra` 误报
的直接成因）与 planner `accepted` 的定义缺失（8/8 恒为 `true`，无区分力）。

## 7.0 问题一：`patch_applied` 的两个缺陷

`smoke6_1112_0145` 的 blind payload 里同时存在：

```json
"harness_rc": 0, "invalid_reason": null, "score_status": "ok",
"delivery_audit": {"rows": 2, "nonempty": 2, "diff": 2, "blank": 0},
"solution_patch_summary": {"ok": 2, "rejected": 0, "no_prediction": 0, "gated_patches": 2},
"patch_applied": false, "task_patch_files": [],
"task_code_commit": "4ca5d7a…", "base_commit": "4ca5d7a…"
```

四代 evaluator 全部据此报 `harness.infra`（其中两代还在自己的描述里引用了
`solution_patch_summary.ok=2`，紧接着写 "but never applied"）。缺陷不在数据缺失，而在字段：

| 缺陷 | 说明 |
|---|---|
| **主语缺失** | `patch_applied` 没说"谁的补丁"。它指 **planner 的 deep patch 是否落到 task agent 自己的代码上**，与"每题的 solution/prediction 是否被 harness 应用并计分"是**两条互不蕴含的管线** |
| **`false` 二义** | "没提补丁"（正常）与"提了被拒"都是 `false`；二者只能靠 `task_code_commit == base_commit` 这个**源码约定**区分（`task_patch_rejection` 的 docstring 明写 "never via this field"） |

## 7.1 修法：一个自解释对象替换三个标量（投影层）

`gan/framework/task_runner.py` 新增纯函数 `agent_code_patch_facts(...)`，node meta 增写：

```json
"agent_code_patch": {"outcome": "applied|rejected|no_patch",
                     "files": [...], "commit": "...", "base": "..."}
```

`outcome` 由既有三个局部量一次推导（`applied` ← `patch_applied`；`rejected` ←
`task_patch_rejected` 非空；否则 `no_patch`），无新增计算、无分支改动。函数是**全函数**：
`code_repo` 关闭的代既无 commit 也无 base，同样不抛异常。

`gan/framework/loop.py:_EVALUATOR_META_KEYS`：**移除** `patch_applied` /
`task_patch_files` / `task_patch_rejected`，**加入** `agent_code_patch`。

**三个标量仍留在 node meta 上**（框架侧 6 处读取：`loop` 的 rejection 判定、
`deep_probe_patch_applied`、workspace resync、lineage 事件载荷），只是不再出现在
evaluator 的投影里。默认拒绝原则因此收紧而非放宽：evaluator 可见的补丁键从 4 个
（其中 3 个可误读）降到 **1 个自解释对象**。

**为什么不做改名**（`patch_applied → agent_patch_applied` 等）：改名要动 node meta 的写入、
6 处读取、receipt 入参与 lineage 事件载荷，风险面更大，且**不消除** `false` 的二义。
"从投影里移除"比"改标签"更省事也更彻底。

**kept**：`task_code_commit` / `code_commit` / `base_commit` 仍在投影里（它们本身无歧义，
且 `code_commit` 是 lineage 事实）；`harness_rc` / `invalid_reason` / `score_status` /
`delivery_audit` 也全部保留——**证伪这次误报所需的正面事实必须继续可见**，否则等于把
一处盲点换成另一处。

## 7.2 `accepted` 的语义定稿

**定义**：`accepted` = planner 对这条 issue 的**承认**——"我承认这个发现成立"。
它是**利益相关方的声明**，不是框架的裁定，与"缺陷是否真的存在"（由 `issue_checks` 的机械
事实 + evaluator 的 `judge_fix` 决定）是两件事。字段名因此保留 `accepted`，不改 `valid`
（`valid` 会暗示客观确认）。

| stance | `accepted` | 叠加含义 |
|---|---|---|
| `acted` / `acted_differently` | **true** | 承认成立，且我处理了 |
| `deferred` | **true** | 承认成立，但不在本轮 |
| `out_of_scope` | **true** | **承认成立，但不归我修**（framework / evaluator owned） |
| `disputed` | **false** | 我认为这条发现不成立 |
| 无回应 | — | `rejected_no_feedback`（不是声明，而是缺省） |

于是"`accepted` 与 `response_kind` 冲突"从"允许但奇怪"变成**可判定的违规**。
本轮实测的 8/8 `accepted=true`（其中 4 条 `out_of_scope`）在新定义下全部合法——它此前
看起来像噪声，只是因为**没有定义**。

**落点（全部是说明/文案，无校验、无逻辑）**：

1. `gan/tools/work/planner/respond_issue.py`：`accepted` 从裸 `{"type":"boolean"}` 变为带
   description（"YOUR claim, not a framework ruling"；四stance 需 true、`disputed` 需 false）；
   `response_kind` 的 `out_of_scope` 文案由 "declined, outside this agent's scope" 改为
   "**acknowledged, but not yours to fix**"；`disputed` 标注为唯一与 `accepted=false` 搭配的 stance。
2. `gan/design/seeds/planner.md`：加一条 `accepted` 与 `response_kind` 的一致性规则。
3. `gan/design/seeds/evaluator.md`：改写落点矩阵读法。**净简化**——旧文案要给
   `out_of_scope` 在 `rejected_*` 分支开特例（"对 framework owner 的键是正确回应"），
   新语义下 `out_of_scope` 自然落进 `accepted_unfixed`，特例消失。
4. `gan/framework/reward/evaluator_reward.py:_LABEL_TEXT`：`rejected_with_feedback` →
   "**denied** by planner (a finding he does not accept)"；`accepted_unfixed` → "accepted
   **as real**, but NOT fixed this round"。**cell 名不变**（`accepted_fixed` /
   `accepted_unfixed` / `rejected_with_feedback` / `rejected_no_feedback` / `unjudged`），
   `classify_issue` 的映射**完全未改**——语义澄清不该动度量。

**不加一致性校验**是有意的：硬校验只会逼模型把 `accepted` 改成"正确"的值，而不是让它说真话。

## 7.3 两条管线的读法（evaluator seed 新增段落）

```
- 代码补丁管线 meta.agent_code_patch：outcome ∈ applied|rejected|no_patch，只关于 task agent 自己的代码；
  no_patch 是正常状态，不是交付失败。
- 交付管线 report_summary.solution_patch_summary / delivery_audit：每题的答案/solution 是否被应用计分。
- 两条互不蕴含：no_patch 绝不能推断交付没落地；判 harness.infra 先看 harness_rc / invalid_reason。
```

## 7.4 未做的事（明确划界）

| 不做 | 理由 |
|---|---|
| **intake 闸门**（`report_issue` 处用 `issue_checks` 拒掉"事实已排除"的 key） | 性质不同（让指控不可表达），且会引入"真问题被误封"的风险；独立项 |
| node meta 改名 `patch_applied → agent_patch_applied` | 风险面大且不消除 `false` 二义 |
| receipt 的 `code_patch` | 它带 `proposed`（本就可判），且那是**父轮**滞后事实（`receipt.round` 已标注） |
| 动 `issue_hygiene` / `verdict_stability` / `classify_issue` | 语义澄清不碰度量（hygiene 是 stance 优先，`accepted` 只在无 stance 时兜底） |
| `agent_code_patch.files` 对 rejected 也填"将会改哪些文件" | 可选增强，不属于最小集合 |

## 7.5 收益的诚实边界

`agent_code_patch` 是**信息等价的重编码**（旧三键可还原新对象，反之亦然），模态也没变
（都是结构化 JSON）。它买到的是三件认知层的事：去掉一条**源码里才知道的约定**、把
"布尔 false"换成**命名的非动作状态** `no_patch`、把 evaluator 可见的补丁键从 4 降到 1。
它**降低**再次误读的概率，但不保证不发生——本轮误报的真正成因是 evaluator 对"谁应用
solution"有错误模型，那需要 §7.4 的 intake 闸门或 solution 侧的结构对称才能从源头消除。

## 7.6 校验

- 新增 `scripts/local/test_patch_outcome_label.py`：**33 断言**（三态推导 / 全函数性 /
  无共享默认 / 投影增删 / 证伪事实仍在 / `no_patch` 不改变 `harness.infra` 判定 /
  `UNKNOWN` 不猜 / 两条文案 / 五个 cell 名稳定 / `classify_issue` 五格回归 /
  schema 与两份 seed 的文本确实落到位）。
- 回归：`run_tool_regression.py` 7/7（含更新后的 batch8 B11 fixture：新增"三个旧标量不再
  投影"的断言）、`test_issue_board.py` 47/47、`test_blind_reveal_gate.py`、
  `test_projection_hygiene.py` 7/7、`test_cm_eval_seat.py` 35/35。
- 代码净增约 20 行（含注释）；**判定逻辑零改动**：`classify_issue` / `issue_hygiene` /
  `verdict_stability` / `issue_checks` 全部未动。

---

# 8. split layout 的「权威根 vs 派生视图」修正（第一批）

日期：2026-11-12
范围：为「默认切 split + outer-select 的 design/code 对齐」扫清障碍的**第一批**改动。
**默认布局本批不改**（仍为 `loop.yaml: loop.code_layout: single`），因为 split 目前**仍不可用**
（见 §8.5 未决项）。

## 8.0 结论速览

| 项 | 状态 |
|---|---|
| **P0-B** `check_patch` 在派生视图上跑 git → `RepoIntegrityError`（致命） | ✅ 本批已修 |
| **P1-C** `_resync_workspace` 从派生视图刷新 grant 副本（陈旧即静默 revert） | ✅ 本批已修 |
| **P0-A** `_copy_runtime_projection` 拒绝 symlink → role seat 起不来 | ⛔ **未修，等裁决**（§8.5） |
| 默认改 split / `--layout` / 迁移守卫 / resume 护栏 | ⛔ 未开始（等 P0-A） |
| outer-select 的 design–code 对齐 | ⛔ 未开始 |
| 离线分析器适配 | ⛔ 未开始 |

**一句话**：split 的根本病灶只有一条——**「派生视图（`ckpt/code/composed`）」被当成了权威根**。
本批修掉了其中两处（写/校验侧），还剩一处（读取侧的角色运行时投影）。

## 8.1 病灶

`gan/framework/compose.py` 把 base+task+roles 覆盖成 `ckpt/code/composed`，即 split 下的
`code_root`（`build.py:255`、`driver.py:915`）。它是**并集读视图**：文件齐全、**没有 `.git`**、
由 `_rebuild_composed_view` 全树重建。它有三个合法用途（任务子进程的 `prepare_run_dir` 拷贝、
`preflight_tools` 的注册表读、CM 源码读——都只做 `open()`，解引用即可），但**不能**用于
git 级校验、写入定位、补丁 a-side 定位。

## 8.2 P0-B：`check_patch` 的落点错（实测）

RPC 链路：角色子进程 → `role_process._dispatch_broker`（父进程侧）→

```python
code_repo.check_patch(broker.repo_root, …)      # 旧代码
```

`broker.repo_root` = composed 视图；`check_patch` 第一件事是
`prev = current_commit(code_root)`（`code_repo.py:778`）。实测：

```
check_patch RAISED: RepoIntegrityError cannot read HEAD of the code tree …:
  git rev-parse HEAD failed rc=128: fatal: not a git repository
```

而 `RepoIntegrityError` 在 `_apply_self_patch` 里是**故意致命**的（`loop.py:3273-3276`：树状态
未定义不得继续），所以 split 下**第一次 plan/self-improve 的提交前校验就会终止整轮**——而且
启动阶段看不出来，要跑到第一次 patch 才炸。

**修法**：`AccessBroker.check_patch(patch, *, role, seat)`（`access.py`）

```python
files = code_repo.changed_files(patch)
owners = {self.repo_dir(rel) for rel in files}          # RepoRoots.repo_dir = owner 仓库
if len(owners) > 1:                                      # frozen.SEAT_WRITE 已禁止，防御性
    return False, "patch spans repository owners: …"
return code_repo.check_patch(owners.pop(), patch, role=role, seat=seat)
```

`role_process._dispatch_broker` 改为调用它（保留 `code_repo.check_patch(broker.repo_root, …)`
兜底，供没有该方法的假 broker 使用）。单布局下 `repo_dir(rel) == repo_root`，**逐位等价于旧行为**。

## 8.3 P1-C：`_resync_workspace` 的读源错

`loop._resync_workspace` 原先 `s = os.path.join(self.broker.repo_root, rel)`：切 base / 应用 task
补丁后刷新 grant 副本时，源是**派生视图**。视图新鲜时内容正确（symlink 解引用），但把正确性
押在「重建一定跑过」上——一旦 overlay 陈旧，刷新会把旧内容写回 workspace，提交时变成**静默
revert diff**（正是 AGENTS.md「Deep-write recovery」第 3 层要防的那一类）。

**修法**：逐文件 `broker.repo_dir(rel)`（owner 仓库）刷新；broker 没有该方法时退回 `repo_root`
（老测试用的假 broker 不会崩）。

**顺带更正一条早期结论**：`gan/build.py:405` 其实**已经**把 `roots=roots` 传给 `AccessBroker`，
所以 `AccessBroker.repo_dir()` / `patch.build_patch_from_workspace` 的 a-side 一直是按 owner
解析的——本批**不需要**补这一处（早前判断为「未接线」是误读，已核实）。

## 8.4 校验

新增 `scripts/local/test_split_authority.py`（**14 断言**，不入库）：

- A0-A1 派生视图是并集、且确实**没有 `.git`**；
- A2-A3 `repo_dir` 把角色文件路由到 roles 仓库、task 文件路由到 task 仓库；
- A4-A5 self_improve 补丁对 roles 仓库校验通过、plan 补丁对 task 仓库校验通过（无 `RepoIntegrityError`）；
- A6-A7 跨两个 owner 的补丁被**拒绝**且拒绝文本点名两个仓库；
- A8 **反向断言**：直接对 composed 调 `code_repo.check_patch` 仍抛 `RepoIntegrityError`（证明这个守卫不是空转）；
- A9-A10 单布局控制组：`repo_dir == repo_root`，同一补丁照旧通过；
- B1-B2 resync 从 owner 仓库取值（假 broker：`repo_root` 里放陈旧字节、owner 里放新字节 → 副本必须是新字节）；
- B3 没有 `repo_dir` 的老 broker 退化为 `repo_root`，不崩。

回归：`run_tool_regression.py` 7/7、`test_frozen.py`、`test_issue_board.py`、
`test_patch_outcome_label.py`、`test_projection_hygiene.py` 7/7 全绿。

## 8.5 未决：P0-A（角色运行时投影）——停在这里等裁决

`role_broker._copy_runtime_projection(code_root, role)` 对输入**硬拒绝 symlink**（两处
`raise`）。split 下 `code_root` 是 link farm，实测：

```
compose: {'files': 3, 'linked': 3, 'copied': 0}
is_symlink(composed/agent/x.py) = True
projection FAILED: RuntimeError role runtime input contains a symlink: agent
```

⇒ **split 下角色 seat 起不来**，所以本批不动默认值。

两条候选修法，**二者取一的决定权交给用户**，原因是实施时发现了一个原方案没算到的事实：

> `materialize_split` 先把**整棵源码树**复制进 base，再把 owner 文件复制进 task/roles。
> 因此 base 里**保存着全树快照（含初始版 `gan/roles/*.py`、`gan/design/schema_ext/*.json`、
> `gan/registries/*.json`）**，`owner_repo()` 表达的是「谁写」，不是「base 里没有」。
> 后续 self-improve 对 `gan/design/schema_ext/planner.json` 的提交只落在 roles 仓库，
> base 永远是初始版。

- **方案 A（按 owner 取源）**：每个投影 rel 用 `RepoRoots.repo_dir(rel)` 选真实仓库。
  结构最干净，但 `gan/design` 这个目录整体归 base（`owner_repo("gan/design") == "base"`），
  于是子进程会拿到 **base 里的初始版 `schema_ext/<role>.json`** ——动态键（`add_config_key`）
  在 roles 仓库里的演进就读不到，角色的 `set_config` 校验会失配。要修就得再补一条
  「`gan/design/schema_ext/<role>.json` 从 roles 覆盖」的特例清单，且今后每加一个跨层目录
  都要记得补——脆弱。
- **方案 B（受控解引用）**：保留单一来源（派生视图），把两处 symlink 守卫从「一律 raises」
  改成「**必须解析到 base/task/roles 三者之内**，然后 `copytree(symlinks=False)` 解引用」。
  `roots` 为空（单布局）时行为完全不变（本来就是 fail-closed）。约 25 行，无特例清单，
  不改变投影内容（今天单布局下投影就是从同一棵树的同样这些路径来的）。

**当前倾向 B**（更小、无跨层特例、单布局零差异），但这属于「改哪一侧」的方向性选择，
按约定不自行决定。

## 8.6 本批之后仍未做（顺序即依赖）

1. P0-A 落地 + 一次 **split 冒烟**（验收：三仓 + composed、`code.roles_commit`、roles 仓库有
   self-improve 提交而 task 仓库没有、无 `role_worker_launch_failed`）。
2. 默认改 split + `scripts/run_gan.py --layout` + manifest 冲突守卫（禁止静默迁移老 run）。
3. resume 护栏（`roles_commit` 只写了没有读者 → 至少留事件；恢复本体延后）。
4. outer-select 的 design–code 对齐（supernode 补 `code_commits.roles` + 钩子 + 自证断言）。
5. 离线分析器按 manifest 选根（`analysis/gan_lineage_graph.py` 写死 `ckpt/code` 且要求 `.git`）。

---

## 8.7 第二批落地：P0-A（方案 A）、默认切 split、outer-select 对齐

日期：2026-11-12（紧接 §8.1-§8.6）
**本节取代 §8.0 表格中 P0-A / 默认布局 / outer-select / 离线分析器四行的状态**（§8.0-§8.6
保持为第一批的历史记录，不改写）。

### 8.7.1 P0-A：角色运行时投影按 owner 装配（选方案 A）

§8.5 的两案裁决为 **A**（按 owner 取源）。理由不是"更干净"，而是 **B 只修崩溃、不修陈旧**：
B 让角色运行时继续读派生视图，于是"视图陈旧 ⇒ 子进程拿到旧代码"这一类风险原样保留——那正是
§8.3 刚在 `_resync_workspace` 上修掉的同一类问题，也与 `AGENTS.md` 新增的原则（"权威 = owner
仓库"）相冲突。

实现（`gan/framework/role_broker.py`）：

- `_projection_roots(config)`：从 broker config 的 `repo_roots`（driver 传入的三个路径字符串，
  纯路径推导、在仓库物化之前即可算）构造 `RepoRoots(layout="split")`；缺任一根或单布局为 `None`。
- `_copy_runtime_projection(code_root, role, roots=None)`：新增 `source_of(rel)`，`roots` 存在时
  每个 rel 用 `RepoRoots.repo_dir(rel)` 解析到 owner 仓库，`None` 时行为与原来**逐位相同**。
- **跨层例外（唯一的）**：`gan/design` 目录本身归 base，但 `gan/design/schema_ext/<role>.json`
  归角色。目录级 `copy_tree("gan/design")` 从 base 拷完后，再从 owner 仓库**覆盖**
  `gan/design/schema_ext/{<role>,task}.json`。不补这一步的后果不是报错而是**静默丢演化**：
  子进程读不到早先 outer 声明的动态键（`add_config_key` / `set_config` 都只传 `overlay_root`，
  `_schema_path` 回落到投影内的模块相对路径），进而用那份陈旧目录覆盖写回，
  把之前的声明整份抹掉，最后由 `heal_design_keys` 把设计里的对应键剥掉。
- symlink 守卫**保持 fail-closed 不变**（owner 仓库内本无链接，它因此成为真正的兜底）。

### 8.7.2 默认布局改为 split + 启动参数 + manifest 守卫

| 落点 | 改动 |
|---|---|
| `gan/framework/loop.yaml` | `loop.code_layout: split`（注释重写：新 run 默认 split，manifest 对该 run 有最终发言权） |
| `scripts/run_gan.py` | 新增 `--layout {single,split}`（缺省 None=跟随配置）与 `--migrate-layout`；`--layout` 走既有 `_knobs` 通道写 `loop.code_layout`，并显式传 `layout=`/`migrate_layout=` 给 driver（用于区分"显式"与"推断"） |
| `gan/driver.py` | `run_gan_driver(..., layout=None, migrate_layout=False)`；新增 `_guard_layout()`，在 `_validate_run_paths` 之后、`_materialize_run_roots` **之前**执行 |

`_guard_layout` 的三态（这是本批最容易被忽略的一条，缺了它"改默认值"会**静默迁移**所有老 run）：

| 情形 | 行为 |
|---|---|
| manifest 缺失（新 run） | 放行 |
| manifest 与请求一致 | 放行 |
| manifest 不一致 + **推断**（未传 `--layout`） | **报错**，提示 `--layout <manifest>` 保持原布局，或显式 + `--migrate-layout` 转换 |
| manifest 不一致 + **显式** `--layout` 但无 `--migrate-layout` | **报错**，提示加 `--migrate-layout` |
| manifest 不一致 + 显式 + `--migrate-layout` | 放行（`ensure_roots` 走一次性迁移，git 历史保留） |

### 8.7.3 resume 护栏（恢复本体仍未做）

`driver.py` 的 resume 分支只恢复 task commit。新增：split 下若 checkpoint 的
`code.roles_commit` 与 roles 仓库 HEAD 不同，记 `resume_roles_commit_not_restored
{checkpoint, head, hint}`（HEAD 读失败另记 `resume_roles_head_unknown`）。
**不拒绝续跑**（拒绝会让所有崩溃重启失效），但再也不会假装 checkpoint 被完整遵从。

### 8.7.4 outer-select 的 design–code 对齐

| 落点 | 改动 |
|---|---|
| `loop._record_supernode` | `code_commits` 增 `roles`（该 outer 结束时的 roles HEAD，split 下有效；单布局为 `None`）——supernode 从此记录**一对自洽的 (design, role code)** |
| `outer_select.select_and_restore` | 新增两个可选钩子：`apply_candidate(sn, outer) -> bool`（heal **之前**调用，契约：原子，False=该候选的代码不可用、什么都没改）、`rollback_candidate()`；"已应用"状态由本地 `applied["code"]` 跟踪，**一个候选最多回滚一次**，未应用则从不回滚 |
| `loop._select_outer_parent` | 闭包 `apply_candidate`：取 `sn.code_commits.roles` → 存 prev → `checkout(roles_root, sha)` → `_rebuild_composed_view()` → 把 `_role_commits` 重指到该 sha（否则 checkpoint 会记一个不在 HEAD 上的 tip）；闭包 `rollback_candidate`：反向 checkout + rebuild + 恢复 `_role_commits` 快照 |
| 失败分级 | **提交不存在/字段缺失** = 候选问题（跳过候选，`code_unavailable`/`code_error`）；**git 层完整性失败** = `RepoIntegrityError` 上抛（树状态未定义，不得续跑） |
| 自证 `_verify_outer_pair` | 恢复后校验 `current_commit(roles) == sn.code_commits.roles`，且（**仅在该角色本轮没有被 heal 剥过**时）`_design_hash(role) == sn[<role>_design_hash]`；不符记 `outer_parent_pair_inconsistent{design_ok, code_ok}`。heal 合法改写设计不算不一致——那是 `stripped` 非空的正常情形 |
| 单布局降级 | `code_commits.roles` 为 `None` ⇒ 钩子记 `outer_parent_roles_missing` 并返回 True，行为回到"只恢复设计"（合法但降级，且留痕） |

事件族：`outer_parent_roles_restored` / `_rolled_back` / `_failed` / `_missing` /
`_rollback_failed` / `outer_parent_pair_inconsistent` / `outer_parent_pair_unverified`。

### 8.7.5 离线分析器

`analysis/gan_lineage_graph.py:git_audit` 改为按 `ckpt/code.json` 的 layout 选根：
split → `ckpt/code/task`，单布局 → `ckpt/code`；两处不再是"写死 + 无 `.git` 就静默跳过"。
真正没有代码树时向 stderr 打一行（带 layout 与实际路径）说明为何跳过；审计行改为
`git code root（<layout> 布局）`。

### 8.7.6 本地测试脚本改正

`scripts/local/test_domain_entry.py`（**在 HEAD 上就已经失败**，与本批无关）：
① 补 `eval.anchor_k: 2`（driver 拒绝 `anchor_k > num_samples` 的截断组合）；
② 显式传 `layout="single"`（该 fixture 用 `ensure_code_root` 造单树，默认改为 split 后必须显式）；
③ 其 E 段需要 `SUDO_UID/SUDO_GID`（沙箱驱动身份），无该身份时**显式 SKIP** 而不是报错。

### 8.7.7 校验

| 套件 | 结果 |
|---|---|
| 新增 `scripts/local/test_split_authority.py` | **31/31**：A 段 patch 校验按 owner 路由（含 A8 反向断言）、B 段 resync 按 owner 取源、C 段投影按 owner 装配（**C6 = 跨层例外：`schema_ext` 必须是演化后的 roles 版本，不是 base 的初始快照**）、C0 单布局仍 fail-closed、D 段 manifest 守卫三态 |
| 新增 `scripts/local/test_outer_roles_restore.py` | **25/25**：钩子顺序（apply 先于 heal）、可用性跳过、跨仓回滚、真实 git 仓库的 checkout/回滚、`_verify_outer_pair` 四例（含"被 heal 剥过不算不一致"）、supernode 锚点与事件存在 |
| 回归 | `run_tool_regression` 7/7、`test_frozen`、`test_issue_board`、`test_patch_outcome_label`、`test_projection_hygiene` 7/7、`test_blind_reveal_gate`、`test_cm_eval_seat` 35/35、`test_split_authority`、`test_outer_roles_restore`、`test_domain_entry`（E 段 SKIP） |

### 8.7.8 仍未做（按依赖排序）

1. **一次 split 冒烟**（唯一未验证的环节：本批之前 split 从未跑通过）。验收项：
   三仓 + composed 就位；无 `role_worker_launch_failed`；`code.roles_commit` 存在；
   roles 仓库有 self-improve 提交而 task 仓库没有；离线 `lineage_audit.md` 的根指向
   `ckpt/code/task`；若开 `outer_select`：`outer_parent_roles_restored` 出现且
   `outer_parent_pair_inconsistent` 不出现；最后 **resume 一次**确认
   `resume_roles_commit_not_restored` 按预期出现。
2. resume 恢复 `roles_commit`（本体）。
3. `heal_tool_overlap` 阈值重标：对齐之后 `stripped` 预期≈0，阈值应退化为 tripwire。
4. 组合视图新鲜度 tripwire（若仍要保留"任何路径读派生视图"的写法）。

### 8.7.9 补丁：resume 恢复 roles_commit（取代 §8.7.3 的"仅告警"与 §8.7.8-2 的待办）

`resume` 原先只恢复 task commit（§8.7.3 只加了 `resume_roles_commit_not_restored` 事件）。
补上本体：

- `driver._restore_roles_commit(output_dir, roots, code_root, code)`：split 下读 checkpoint 的
  `code.roles_commit` → `checkout(roles_root, 该提交)` → **重建 composed 视图**（角色子进程读的是
  视图，不重建会拿到旧模块）。返回 `{restored, from, to, reason}`，`reason ∈ no_record |
  same | failed`（分别为旧 checkpoint 无该字段 / 已一致 / git 拒绝）。
- 事件：成功 → `code_roles_restored{from,to}`；失败 → `code_roles_restore_failed
  {checkpoint, head, error, hint}` 并**继续**在 HEAD 上跑（git 层拒绝不该让一次崩溃恢复直接
  失效，但也不再假装 checkpoint 被遵从）。
- 单布局不受影响（无 `roles_commit` → `no_record`，无动作）。

为什么必须恢复而不是"以 HEAD 为准"：resume 恢复的是 **checkpoint 那一刻**的设计与 supernode，
若 role code 停在更新的 HEAD，就重新制造了 §8.7.4 要消灭的"旧设计 + 新代码"错配。

断言（`test_outer_roles_restore.py` E 段，6 条）：无字段→no-op；已一致→no-op；不一致→恢复且
HEAD 落到该提交；恢复后 composed 视图存在；未知提交→`failed` 且带 error；失败时 HEAD 不变。

---

## 9. evaluate 席位工具调用预算：一处声明、零派生

### 9.1 病灶（实测）

同一个预算散落在 5 个文件 / 8 个位置，其中 **3 个数字默认 + 2 个隐藏派生**：

| 位置 | 内容 | 问题 |
|---|---|---|
| `gan/framework/loop.yaml` | `evaluate_max_tool_calls: 15`（注释里写着 reveal 回退 `max(6, blind//3)`） | 公式被写进注释，成为事实规范 |
| `gan/framework/loop.py` | `int(cfg.get(..., 30))` | 代码默认 30 ≠ yaml 15 |
| `gan/framework/loop.py` | 合成 `"evaluate_reveal_max_tool_calls": None` | 把决定权悄悄交给角色 |
| `gan/framework/loop.py` | `max_tool_calls=(blind or self.evaluate_max_tool_calls)` | 二次 `or` 兜底（传 0 会被吞） |
| `gan/framework/cost_keys.py` | 两个保留键，consumer 文案写 `max(6, blind//3)` | 规范存在于字符串 |
| `gan/roles/evaluator.py` | `blind_cap = ... else 30` | 第三个数字默认 |
| `gan/roles/evaluator.py` | `reveal_cap = ... else max(6, blind_cap // 3)` | 隐藏派生：改 blind 会连带改 reveal |
| `gan/roles/evaluator.py` | `+ len(unjudged_parent_issues(...))` | 隐藏加额：生效值 ≠ 声明值 |
| `gan/roles/evaluator.py` | 模块常量 `BLIND_RETRY_MAX_TOOL_CALLS = 3` | 第三类预算完全未声明 |

后果（run `split9_1113_0004`）：`evaluate` 席每届 1.2–2.0M prompt tokens，5/6 会话把
`--evaluate-max-tool-calls 10` 顶满；reveal 在旧上限 6 下实测用量 0–7，且 13 条可判 issue
只判了 8 条、两轮**零判决**（`verdict_stability = None`）。也就是说"压 reveal 省小钱、
毁反馈回路"，而生效上限是多少，事件里看不出来。

### 9.2 决策

1. **数字只许存在于 `gan/framework/loop.yaml`**，且三个阶段的预算各自独立声明，互不派生：
   - `loop.evaluate_max_tool_calls: 15`（盲评：调研 + 提 issue + 记录盲预测）
   - `loop.evaluate_reveal_max_tool_calls: 8`（结算：判上一轮 issue / 修撤本轮 / 校准）
   - `loop.evaluate_blind_retry_max_tool_calls: 3`（无预测时的有界救援轮，原为模块常量）
2. **角色不持有任何默认值**。`Evaluator.evaluate` 三个 cap 全部必传；缺任一个直接
   `ValueError`（不是静默 30、不是 `blind//3`、不是 `max(6, …)`）。
3. **`_evaluate_caps(cfg)` 是唯一的读取点**：cfg 缺键时**继承 loop.yaml 的声明值**（而不是在
   代码里另立一个数），因此手工构造的部分 cfg（测试、嵌入方）仍然工作；只有**loop.yaml 本身
   缺键**才拒绝运行——声明即是契约。
4. **删除隐藏加额**：`+ len(unjudged_parent_issues(...))` 移除，reveal 只用声明值。
   `unjudged_parent_issues()` 保留，但只用于 reveal 看板**点名**未判项，不再参与预算算术。
5. **截断可见**：`cost_keys_applied` 事件新增 `evaluate_caps{blind, reveal, blind_retry,
   declared{...}}`（纯数据，无计算），最终值与声明值并排出现；其他席位事件形状不变。
6. **角色覆盖通道保留**：`cost.evaluate_blind_max_tool_calls` /
   `evaluate_reveal_max_tool_calls` / `evaluate_blind_retry_max_tool_calls` 仍是保留键，
   但"未设"的语义明确为"用 loop.yaml 同名键"，`cost_keys.py` 不再出现任何公式文本。
7. CLI 补一个对称旋钮 `--evaluate-reveal-max-tool-calls`（第三个 cap 可用
   `--set loop.evaluate_blind_retry_max_tool_calls=N` 调，不新增 CLI 面）。

数值依据：blind 15（10 在 5/6 会话顶满）；reveal 8（实测最坏 4 条待判用 7 次，8 覆盖）；
retry 3（强制记录一次 + 一次重读余量，刻意不等于 blind，避免变成第二个盲评阶段）。

### 9.3 已知边界

`role_process` 的子进程侧会按真实方法签名过滤 kwargs（为兼容被 resume 的旧代码树）。
因此**旧代码树的 run 被新 driver resume 时**，新增的 `blind_retry_max_tool_calls`/
`reveal_max_tool_calls` 会被过滤掉，旧角色仍用它自己的旧规则。这是"旧代码树"的兼容路径，
不是新代码的隐藏默认；新 run 的角色代码与本 driver 同源。

### 9.4 校验

新增 `scripts/local/test_eval_caps_declared.py`（28 条，离线、无 LLM）：声明存在且互不派生；
空 cfg 继承声明值、显式值优先、0/负值拒绝；角色缺任一 cap 抛 `ValueError`；三段实际收到的
数字与声明一致（盲评 15 / 结算 8 / 救援 3）；静态扫描四处源码不得再出现 `else 30`、`// 3`、
`max(6,`、`+ len(unjudged_parent_issues`、`or self.evaluate_max_tool_calls`；`cost_keys_applied`
携带 `evaluate_caps` 且 effective == declared，其他席位不带该字段。

回归：`test_blind_reveal_gate`（改为显式传三个 cap）、`test_cost_keys`（保留键集合新增一项）、
`run_tool_regression`（7 套，含 batch8 的"空 cfg 构造 GanLoop"用例）、`test_cm_eval_seat` 35、
`test_budget_timeout` 27、`test_projection_hygiene` 7、`test_frozen`、`test_issue_board` 全绿。
