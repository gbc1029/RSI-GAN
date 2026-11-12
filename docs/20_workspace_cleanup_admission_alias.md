# 20. Workspace 清理、评估准入/计分拆分、工具参数别名

日期：2026-11-11
状态：已实现（1/2/3）；3.A 明确延后，未实现；第 6 项（issue board / 撤回 / 误报聚合）见 §6，同日追加；§7（patch 字段主语/二义、`accepted` 语义）随后追加。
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
