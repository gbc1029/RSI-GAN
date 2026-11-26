# 20. 运行时边界、评估准入与 Issue 治理

日期：2026-11-11
状态：已实现（1/2/3）；§9 evaluate 席位工具调用预算统一（一处声明、零派生）；3.A 明确延后，未实现；第 6 项（issue board / 撤回 / 误报聚合）见 §6，同日追加；§7（patch 字段主语/二义、`accepted` 语义）随后追加；§8 为 split layout 两批：§8.1-§8.6 修「权威根 vs 派生视图」（第一批），§8.7 落地 P0-A（角色运行时投影按 owner 装配）、**默认布局切 split**、启动参数与 manifest 守卫、outer-select 的 design–code 对齐、离线分析器适配（第二批）。split 的端到端冒烟仍是未验证项（§8.7.8）。
范围：本文件是新开的第 20 号文档，不修改既有文档正文。第 6 项按约定追加在本文件（不另开 21 号）。

> 【同号文件消歧】`docs/` 下有两份 20 号文档：**本文件**（运行时边界、评估准入、Issue 治理、split layout）与《20_L1行为事实与死局判据改造.md》（balrog 行为事实与 dead-end 判据）。引用「docs/20」必须写全文件名：AGENTS.md 等处引用的本文件小节是 §6（issue 治理）/§7/§8（split layout）；"docs/20 §8（分阶段上线）/§9/§10" 指姊妹文件《20_L1…》。两文件头部均有本标注。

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

> 【勘误·2026-11-23（merge c5117eb 复核）】本节"删除 child purge"在合并 c5117eb（裁决"role_process.py 取远端 fail-soft purge"，对侧记录见《21_balrog出题式挑战…》§20）后被回退，且该合并**执行有误**：远端 `_purge_dir_fd` 依赖 `stat` 模块，合并后 import 块丢失 `import stat`——子进程 purge 自合并起每次在工作区第一个目录项上抛 NameError、整体落入 `skipped`（每次 session 产生一条 `workspace_purge_skipped` 噪音事件，workspace 实际未被清空）。layer 2 的"编辑文件先备份"因此是靠这个 bug 才未被破坏（工作区尚在，父侧 end_session 的 `_backup_session_src` 仍能看到编辑文件）。本次修复恢复本节设计：删除子进程 purge 调用与两个函数，父侧 `_reset_session`/`clear_workspace`（备份 + fail-soft + quarantine）是唯一清理路径；远端的 `ensure_traversable(0o770)` 保留。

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

### 6.9 已知取舍（2026-11-12 历史快照；保留追溯）

> **历史口径，勿当作当前实现。** 本节中的 checker 数量、键清单及“待补 checker”判断记录的是 2026-11-12 状态；后续实现与现行词表见 §6.13–§6.18。保留本节原文用于解释当时的判断，不删除旧记录；若有冲突，以后续小节和当前代码为准。
>
> **后续实现标注：** 域作用域与语义交付见 §6.13；退役键见 §6.14；`overcorrection` 改为通用但无 checker 见 §6.15；delivery/truncation 拆分与新 checker 见 §6.16；`process.dead-end` 的可判部分拆为 `process.repeat-loop` 见 §6.17；ledger 当前状态、携带和排序契约见 §6.18。

1. **补 checker（本轮不做，仅登记）**。`verdict_stability` 的分子/分母来自
   `gan/framework/issue_checks.py`：18 个 key 中 8 个有单代 checker、1 个配对 checker，
   其余 10 个永远 `UNKNOWN`（不计 miss，但也不提供任何真值）。本 run 实测
   `design.contract-format`（raised 25 / judged 13 / verified 0）、
   `process.dead-end`（16 / 5 / 0）——"补 checker"= **判据 + 事实**两件事同时成立：

   | key | 需要的事实 | 判据方向 | 优先级 |
   |---|---|---|---|
   | `design.contract-format`（polyglot） | 已有 `report_summary.delivery_audit`（`rows/nonempty/diff/blank`） | `diff_rows < rows` 或 `evaluated_coverage==0` → PRESENT | 低（只改 checker 的域分派：label 域仍用 `contract_ok`） |
   | ~~`calibration.under/over-prediction`~~ | 已有 supernode `bias` | —— | **已退役（§6.14）**：不进 checker、也不再是 issue 键；信号由 `evaluator_stats` + digest 承载 |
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

### 6.12 逐条留痕：`ckpt/issues/observations.jsonl`（追加，同批）

**问题**：`ledger.json` 是**派生聚合**（每 key 计数 + 每 outer 的
`verified/hits/unsupported`），而 `pair_truth` 算出的逐条证据
（`claimed / truth / state_before / state_after / unsupported`）在
`loop._update_issue_ledger` 里构造完就被丢弃。实测后果：`smoke6_1112_0145`
两届 `outer_stats.unsupported` 各为 1（§6.10 结果五正是靠它才识破
`patch_applied` 误报），但**无法回答"是哪一条 issue、在什么事实上被判编造"**——
一次复核的可信度无法被审计。

**做法**（`gan/framework/issue_ledger.py` + `paths.issues_observations_path`）：

- 新增 `ckpt/issues/observations.jsonl`，由 `apply_round` 用**同一份已校验观测列表**
  写出（不是调用方入参），因此"账本数的"与"留痕记的"集合恒等；
- 行字段固定为 `_OBS_FIELDS`：`seq / ts / outer / genid / issue_id / key / kind /
  claimed / truth / unsupported / state_before / state_after / stance`，**缺失即 `null`**
  （"没有"与"不适用"不混），**不含任何自由文本**（与账本同一条纪律）；
- `truth: null`（checker 判不了）**也写**——"不可核验"本身是证据，丢掉会让留痕
  与 `judged` 计数不一致；
- **恢复幂等**：重折同一个 outer 时替换它自己的行块（不追加、不重复），其他 outer
  的行原样保留；`seq` 唯一且跨写入递增（替换块会留下空号，绝不复用）；
- **空折永不擦除**：`observations` 为空（或全部非法）时不重写文件——恢复重跑
  什么都没找到，不能把上一遍的证据抹掉；
- 写入顺序是**证据先、聚合后**（先写 trail 再 `_save` 账本）：账本写失败时原始行
  已落盘，下次折叠能复现同样的计数；
- `WriterToken` 同一把门（B46）；读取 API `read_observations(output_dir,
  outer=/genid=/kind=)`，`summary()` 增 `observations` 行数；
- 同时 `loop._update_issue_ledger` 给每条观测补 `issue_id`（已限定的 `g<genid>/i-N`），
  使 trail 行可与 `eval.json` / 投递列表 join。

**验证**：`scripts/local/test_issue_observations.py` 40 条断言（字段集稳定 / UNKNOWN
仍留痕 / 非法观测不入账 / 重折不重复且块替换 / 空折不擦除 / 写入门 / 过滤读 /
坏行容错 / `ledger.json` 格式不变 / loop 接线带上限定 id 与父子状态）。
回归：`test_issue_board.py` 43、`regress_ledger_gate.py` 21、
`run_tool_regression.py` 七套件全绿、`test_coverage_accounting.py` 15、
`test_patch_outcome_label.py`、`test_frozen.py` 全通过。

**已知边界（不改）**：`ledger.json` 的 per-key 计数是**累加式折叠**，同一 outer 被
重折会重复计数（既有行为，`outer_stats` 用 max 兜住自己的半边）。这正是留痕存在的
理由：只有 trail 能说出"实际折了几次、每次看到什么"。

### 6.13 词表按域裁剪 + 语义交付（issue_keys v2）

日期：2026-11-13
范围：`gan/framework/issue_keys.py`（每条 key 加 `scope`）、`report_issue` /
`context.amend_issue`（按域准入）、`roles/{evaluator,planner}.py`（注入）、
`loop.py`（构建期解析 domain + `output_contract`）。**零 checker 判定改动。**

**动机（实测）**：79 个 run / 243 条 issue 的 polyglot 语料里，被误用最多的两个键是
`policy.accept-bias`（22 次）与 `design.contract-format`（29 次）——两者的**事实**都只
存在于 label 域（`label_distribution` / `contract_ok`），而 polyglot 落到 `default`
的 `kind: freeform`，这两个事实恒为 `None`。于是 51/187 次上报**结构上不可能被验证**
（全语料只有 `cost.tokens` 产出过 2 条 verified）。根因不是模型"乱报"，而是它手上只有
18 个**裸键名**：`issue_keys.vocabulary_text()` 是**零调用的死代码**，`report_issue` 的
enum 是 import 时烘死的全量列表，**没有一个字告诉它这些键分别是什么意思、本域能不能判**。

**做法**：一条 key 不再是裸名字，而是 `(owner, meaning, scope)`。scope **只有两种标签**：

| scope | 含义 | 现状用户 |
|---|---|---|
| `any` | 通用（cost / process / harness / access / 设计面 / 逃生口） | 大部分 |
| `domain=<name>` | 一个**具体已注册域**（可列多个） | 见下 |

**没有"label 类"标签**（v2 修正）。四个 label 域既**不共享标签词表**（`accept|reject` /
`model_a|model_b` / 4 级序数 / 0–7），也**不共享可判事实**（`paper_review` 的
`contract_ok` 是**宽松解析之后**算的，其余是之前算的），而类别标签会把一个域的键悄悄
套到另一个域的缺陷上。逐键裁定如下（`test_issue_vocabulary` B 组逐条钉住）：

| key | scope | 理由 |
|---|---|---|
| `policy.accept-bias` / `policy.reject-bias` | `paper_review` | accept/reject 是**一个域**的标签词表；`search_arena` 的"总说 model_a"是**位置偏置**，不是宽严偏置；4 级/0–7 域根本没有 accept |
| `policy.under-discrimination` | **`any`（通用）** | 名字是**统计**词：区分力 = 判定能否把质量分开。主张是"与真值的一致性不高于随机基线，而标签仍在变化"。旧的措辞是内容层（需要逐条真值）不可判；现改为统计层并**有 checker**（§6.21） |
| `policy.overcorrection` | **`any`（通用）** | 现象是"修复过头/过拟合 → 本来过的现在不过了"，**不是**"决策反转"——后者只是旧 checker 的判据措辞，却把键钉在了一个域。该 checker 已删除，此键只由 evaluator 判断（§6.15） |
| `policy.constant-output` | **`any`（通用）** | "每个样本给同一输出"在所有域都成立（同一标签 / 同一 diff / 同一证明）。**checker 只在 label 域可判（读 `label_distribution`）是 checker 的局限，不是键的 scope**——别处答 `UNKNOWN` 才是三态该有的诚实结果 |
| `delivery.contract-violation` | **`any`（通用）** | "交付物不是声明的形态"在每个域都成立（8 个域**全部**声明了 `output_contract`），但**判它的事实按家族不同**（label 域 `contract_ok`、补丁域 `delivery_audit`、freeform 域无 ⇒ UNKNOWN）。2026-11 把旧 `design.contract-format` 合并进来，一个键 + 按事实分派（§6.19） |
| `delivery.incomplete` | **`any`（通用）** | 另一件交付事实："有题没产出可评答案"（`evaluated_coverage<1`）。报表层在每个域都盖这三个计数，所以到处可观测；从 `cost.truncation` 里拆出来，因为**交付与预算互不蕴含**（§6.16） |

- **"可空置"是受支持的结果**：`imo_proof` / `balrog_babyai` / `balrog_babaisai` 今天
  **没有任何域专属键**，解析结果就是通用集；evaluator 的指令里会**明说**这一点
  （"No key is specific to `X`… 这类缺陷用 `other.new`"），而不是留空让人猜。
- **解析只看域名，不看配置**：`keys_for_domain(domain)` = 通用集 ∪ 该域专属集；
  `None` / 未注册域 → 通用集。因此 `output_contract` 缺失或改名**再也不能**改变词表；
  `contract` 参数只用于指令里那句解释（本域是什么输出形态、词表长什么样）。
- **准入闸在"没有域"时是惰性的**：`coerce_for_domain(key, None)` 原样返回，
  `report_issue` / `amend_issue` 在未盖域戳的会话上完全不设闸——旧的 / 无域会话行为不变。
- `validate_issue_key` **保持域盲**，只守封闭集——resume 旧 run 必须能折叠在别的 scope
  下写下的历史。
- **语义交付**（唯一出口）：`issue_keys.prompt_block(...)` 生成"通用集 + 本域专属键 +
  每个键的含义与 owner + 本域为什么长这样"一节，注入 evaluator 的**盲评与结算两个阶段**
  （结算阶段正是 `amend_issue` 改键的地方）；planner 侧只给**在场键**的 `Keys in play`
  小抄（`glossary_lines`，含 owner，不含处方）。
- **准入强制**：`report_issue` 把本域不存在的键记成 `other.new`，并回告可用键清单
  （**发现永不丢弃**；`amend_issue` 当轮可改回）。`amend_issue` 的改键是**主动行为**，
  因此不是静默降级而是**拒绝 + 给出可用键**。
- **补一个键而非留洞**：`design.contract-format` 从 polyglot 撤出后，那 29 次
  "交付形态不对"必须有个家，于是新增 `delivery.contract-violation`（owner=planner，
  只属于 polyglot）。
- 两个 scope 字段是 `EvalContext` 的**实例私有属性**（不是 dataclass 字段），
  `asdict` / `role_process._validated_result` 的精确字段集校验**零改动**；
  构建期选择留事件 `issue_scope{domain,kind,keys,universal,specific}`（`specific`
  就是"这个域比通用集多了什么"，空列表 = 可空置）。

**收益的诚实边界**：这只改"能不能正确命名与是否可判"，**不改**任何 checker 的真值；
`process.dead-end`（35 次，仍无 checker）与 `policy.*` 的判据缺陷（`_share` 把
"标签不在分布里"判成 UNKNOWN、`bias_share` 不看真值分布）留待下一批；
`cost.truncation` 的判据（旧用 `evaluated_coverage`）**已修** —— 判据换成任务子轨迹的停因
记录，交付那一半拆成 `delivery.incomplete`，见 §6.16。

**校验**：新增 `scripts/local/test_issue_vocabulary.py`（168 条：词表完整性 / scope 标签
只有 `any` 与 `domain=` / 每个 `domain=` 都是已注册域 / 每键至少在一个域可达 / **逐键
反向覆盖表**（哪个键属于哪些域，精确集合相等）/ 可空置 / 准入与改键 / 惰性闸 / 两种渲染 /
两阶段注入 / IPC 安全 / loop 接线）。回归：`test_issue_board` 43、
`test_issue_observations` 40、`run_tool_regression` 七套件、`test_frozen`、
`test_coverage_accounting` 15、`test_projection_hygiene` 7、`test_blind_reveal_gate`、
`test_eval_caps_declared` 28、`test_task_env_mirror` 全绿。

### 6.14 退役 `calibration.{under,over}-prediction`（改键表 + 通道归属）

日期：2026-11-13（紧接 §6.13）
范围：`issue_keys.py`（两个键移入 `RETIRED_KEYS`）、`loop._delivered_issues`、
`issue_ledger.carried_over`、种子文案。**fitness 与 digest 零改动。**

**判定**：这两个键不在 issue 讨论范围内，**退役**（不是删名）。四条依据：

1. **主语是 evaluator 自己**，`owner=evaluator` ⇒ `carried_over` 不会给 planner 干活；
   而 planner 又必须 `respond_issue`，种子明说对这种键 `out_of_scope` 是正确回应 ⇒
   `_classify` 把它计入 `declined` ⇒ 两次后 `not_actionable`。**投递成本 100%，行动收益 0。**
2. **框架已经自己测量**：`evaluator_stats.bias{predicted,actual}` +
   `calibration_error`（= mean |p−a|），后者是 `fitness_e` 的 `-w1*z(calibration_error)`
   项（w1=0.6）；每一轮 digest 还直接写给 evaluator "you predicted p, actual a (delta ±d)"。
   再加一条 issue 通道 = 同一个标量第三次消费。
3. **不可判且不可行动**：无 checker；"修好"的含义是 evaluator 改自己的盲评方式，那是它的
   self-improve 变异，不是框架可验证的状态转移。
4. **实测形状**：79 run / 243 issue 里 `over-prediction` 17 次、`under-prediction` **0 次**
   ——方向由当轮噪声符号决定，两个键只是同一个有符号量的两个符号。

**不做的事（明确划界）**：

- **fitness 不动。** 不加"方向项"：①与 `calibration_error` 是同一个量的两种写法，会双计；
  ②一旦方向成为 fitness 目标，evaluator 只要"预测往均值靠"就能刷分，而这个项的本意是
  衡量盲评质量；③`F_e` 只是 `outer_select` 在 `F_p` 之后的 tie-break，不值得为它引入一次
  新的校准实验。
- **digest 不动。** 现有文本已给当轮 `delta` + "Reflect on the direction/magnitude"，
  而 self-improve 视图拿的是**最近 3 份 digest**，所以"连续三届低估"是可读出的，不需要
  再喂一条派生结论（那是 prescription，不是 fact）。若将来要做 `calibration_drift`
  事件 + `eval_degraded`，消费点应在 loop，不在 issue 词表。
- **planner 不收任何东西**：它本来就没有可用的算子（§1）。

**行为变化（唯一一张表）**：

| 通道 | 变化 |
|---|---|
| evaluator 的工具 enum / 指令块 | **-2 个键**（不可再报；`validate_issue_key` 给"RETIRED + 信号在哪"的明确原因） |
| evaluator 的 digest / `evaluator_stats` | **不变** |
| planner 的必答清单 | **-17 次强制 `respond_issue`**（实测语料），`carried_over` 与投递都过滤退役键 |
| `fitness_e` / `verdict_stability` | **不变**（这两个键从来没有 checker，本来就不产生 verified） |
| `ledger.json` / 观测留痕 | 历史折叠**原样**（键名保留，`owner_of` 仍答 evaluator），但不再被携带 |

**退役 ≠ 删名**：`RETIRED_KEYS` 保留键名与**原 owner**，因为
`_update_issue_ledger` 是**逐字**折叠 `eval.json` 里的 key，删名会让旧 run 的历史在
resume 时退化成 `other.new` —— 那会污染"逃生口计数"这唯一供人判断"词表要不要加条目"的
口径。退役键：不进 enum、不通过校验、不投递（`_delivered_issues`）、不携带
（`carried_over` 两个 audience）、不可判（`has_checker` 恒假）；**只保留可计数性**。

**校验**：`scripts/local/test_issue_vocabulary.py` 新增 A14–A20（退役不变量：
不在词表 / 在退休表 / 校验给 RETIRED 原因 / 保留原 owner / 不出现在任何域 / 不是 checker /
`retired_reason` 指向新通道）+ J1–J7（`apply_round` 照旧折叠、两个 audience 的
`carried_over` 都不携带、`summary.by_owner` 仍记 evaluator、`_delivered_issues` 同时过滤
退役键与撤回键、`eval.json` 仍保留全量）。共 **174** 条断言；`test_issue_board` 43、
`test_issue_observations` 40、`run_tool_regression` 七套件全绿。

**已知遗留（不在本批）**：`calibration_error` 在 `--num_samples 2` 下量化成 {0, 0.5, 1}
（二值分数），z 分数噪声很大 —— 要让"校准"真正有区分力，该改的是**这个测量口径**
（Brier / 校准曲线 / 最少样本约束），而不是把键加回来。

### 6.15 `policy.overcorrection` 升为通用 + 撤 checker（判断类 issue）

日期：2026-11-14（紧接 §6.14）
范围：`issue_keys.py`（scope + 含义）、`issue_checks.py`（删配对 checker 与 `acc_tol`）、
`loop.py` / `loop.yaml`（删参数）。**fitness 零改动。**

**判定**：键**留下**、checker **删掉**、scope **升为通用**。三条依据：

1. **现象域无关，旧 scope 来自判据措辞。** 键的真实语义是"修复过头 —— 过度贴合被报的那次
   失败，本来能过的现在过不了"，是一条**回归**声明。polyglot 为单个失败用例加硬编码特判、
   paper_review 加"默认 reject"启发式、imo 的格式规则把短的合法证明判错 —— 同一个缺陷。
   旧 scope 之所以是 `paper_review`，只因旧判据写的是"决策反转"，而反转需要**二元**决策规则。
2. **旧判据不可判，且能白拿分。** 它要求父子两侧各 `n≥10`（`min_samples`），实测
   `--num_samples 2` ⇒ 一次都没决策过（`verified=0`）；而 `pair_truth` 对配对 checker
   **硬编码父代 `PRESENT`**，于是 `unsupported` 永不触发 —— 一旦生产配置真到 n≥10，一个编造
   的指控就能白拿一分 `fixed=false` 的"命中"，观测留痕里的 `state_before` 也不是事实。
   删掉的是**潜伏**缺陷，不是当前缺陷，这一点必须留在记录里，否则将来只看"n=2 时没影响"
   就会把它加回来。
3. **与 §6.14 的退役不同类。** `calibration.*` 是"框架已在测量 + 没人能动手"；这个键是
   "**有人能动手**（planner 改 prompt / 决策规则 / 组件）+ **没人能判**"。所以留键、撤真值
   主张 —— 正是 §6.13 的判据（scope = 现象可观测；checker = 事实可判）下沉一级。

**行为变化**

| 通道 | 变化 |
|---|---|
| evaluator enum / 指令块 | 键仍在，但**所有域**都出现（含义换成域无关措辞）；`report_issue` 在非 `paper_review` 域**不再**降级为 `other.new`，`amend_issue` **不再**拒绝改回 |
| `verdict_stability` | 该键**永久** `verified=0`（既不计 miss 也不计 `unsupported`）；实测损失 0（0/243 次上报） |
| `fitness` / `not_actionable` | 零改动（后者仍按 planner-owned 规则，2 次 `declined` 静音） |
| 配置 | `issues.check.acc_tol` 删除（`loop.yaml` 已删；外部 override 被静默忽略，无消费者） |
| 配对机制 | `_PAIR_CHECKERS` 置空但**保留**（转移类缺陷无法用单代 checker 表达），由注入假 checker 的测试钉住；`pair_truth` 的"父代硬编码"作为已知限制被测试显式钉住 |

**语义必须靠含义文字承担的路由**：checker 消失后，meaning 是唯一依据。要把它与
`policy.accept-bias`（`paper_review`，**静态**偏斜）区分开，措辞里必须有
"a fix … now breaks cases that used to pass"（"某次修复之后"的回归），否则静态偏斜也会被
报成 overcorrection，accept-bias 掉流量；与 `design.prompt-ineffective`（通用，"改了没反应"）
方向相反，措辞已可区分。

**已知遗留（不在本批）**：要诚实地判它需要四样东西，缺一不可 —— ①父子**同题**
（`question_ids_passed/failed` 在 `report.json` 但**未进** `report_summary`）；②
`accuracy_by_ground_truth` 投影；③正确基线 `random_guess_accuracy`（不是 `1−maj`）；④配对
检验（同一批题号上的 McNemar 类判据，不是两个比率相减）。其中 ①② 泄露真值分布/召回，
**属盲评协议决策**，必须同时进 `trajectory._SENSITIVE`。四条记在此处，避免有人重写那个代理判据。

**校验**：`test_issue_vocabulary.py` B5（通用）/ B7（polyglot 两个方向）/ A21–A22（live 但无
checker、且不是退役键）/ K1–K4（配对机制仍在 + 父代硬编码的已知限制），共 **192** 条断言。

### 6.16 `cost.truncation` 改判据 + 拆出 `delivery.incomplete`

日期：2026-11-14（紧接 §6.15）
范围：`agent/llm_withtools.py`（补 `tool_budget_stop` 记录）、`loop._generation_stop_facts`
（新事实）、`issue_checks._chk_cost_truncation`（重写）、新键 `delivery.incomplete` +
`_chk_delivery_incomplete`。

**问题**：旧判据读 `evaluated_coverage<1`，而 `report.py` **先**丢掉没有可用 prediction 的行
**再**算 `total`，所以它精确等价于"有行没产出可评答案" —— 那是**交付**缺陷，不是预算。实测：
`evo` 10 代 `coverage=0.0` 而 `sample_completion=1.0`（行都回来了、没一条被评）被记成"预算
耗尽"；与正确判据在 24 个有 coverage 事实的代中 3 个不一致；而键的原文写的
"budget/tool-call cap exhausted"，它一个停因记录都没读。

**做法（四步）**

1. **先让事实存在**：`max_tool_calls` 分支原来只设 `truncated=True` 并打日志、**不发**轨迹
   记录（`token_budget_stop` / `tool_repeat_break` 都发），而主路径
   `chat_with_agent(..., return_info=False)` 把 `last_run_info` 丢了 —— 这个"上限截断"在
   框架里**没有任何落盘事实**。补 `tool_budget_stop{tool_calls,cap}`。
2. **事实读取器**：`loop._generation_stop_facts(genid)` 扫
   `trajectory/outer_*/<genid>/task.jsonl`（`trajectory.collect` 的归档布局），返回
   `{scanned, kinds, tool_calls, path}`；无归档 → `None`（**不可判**，绝不是"自己跑完的"）。
   一个代一个文件，扫描有界；坏行跳过、永不上抛。
3. **判据**：PRESENT ⇔ 有 `{token_budget_stop, tool_budget_stop}`；ABSENT ⇔ 扫到且没有；
   UNKNOWN ⇔ 无归档。**`tool_repeat_break` 不算** —— 它是重复断路器，即 `process.dead-end`
   的机械定义；算进来会让 truncation 退化成另一个键的代理（且它是常见项：65 次事件 / 33 个代，
   而 `token_budget_stop` 实测 0 次）。
4. **交付那一半独立成键** `delivery.incomplete`（通用）：判据 `evaluated_coverage<1`，metric 给
   `{requested, completed, evaluated}`（三个计数三个名字，**不跨口径相减** ——
   `sample_n_requested` 是请求的样本数，`sample_n_completed` 是回来的行数，两者不能比）。
   于是两个键**可以共存**（被截断但交齐 / 没截断却丢行），这正是单键表达不出来的。

**为什么仍然单代**："这一代的任务会话被上限/预算结束了"是一个**状态**，不是转移 —— 不要用
配对分支表达它（`_PAIR_CHECKERS` 保持空）。

**行为变化**

| 面 | 变化 |
|---|---|
| `cost.truncation` | 判据换成停因记录：语料里旧 24 个"有事实"中 3 个（`evo` g5/g6、`split9` g5）改判 ABSENT；真实 cap 从"全漏"变"可判"（`tool_budget_stop` 此前无记录，量要等补上事件后的新一轮才知道） |
| `delivery.incomplete` | 新键（通用、有 checker）：各域都能报"有题没产出可评答案" |
| `verdict_stability` | 两个键各自独立计 `verified`，不再互相污染 |
| 键表 | live `<domain>.<facet>` 键 16 → **17**（`other.new` 另计）；checker 8 → **9**，且**没有**配对 checker |
| 语义 | `delivery.contract-violation`（形态不对）与 `delivery.incomplete`（覆盖不足）是**两件不同的事**，不合并；两者都在 §6.19 之后为通用键，事实互斥 |

**校验**：`test_coverage_accounting.py` 15 → **23**（旧那条 `evaluated_coverage` 断言迁到
`delivery.incomplete`；新增三态 + "旧判据不再决定 truncation" + "断路器不是 truncation"）；
`test_issue_vocabulary.py` B14（新键通用且有 checker）、L1–L5（loop 事实 → checker 的契约，
含坏行与无归档）。

### 6.17 拆 `process.dead-end`：机械的那半独立成 `process.repeat-loop`

日期：2026-11-14（紧接 §6.16）
范围：`issue_keys.py`（新增键 + 改 `process.dead-end` 含义）、
`loop._generation_stop_facts`（扩成"会话形状"）、`issue_checks._chk_repeat_loop`
（新 checker）、`issues.check.repeat_min`。

**问题（79 run / 187 raise 实测）**

1. `process.dead-end` 是**占比最大的键**（35 次 / 18.7%），却**没有 checker** —— 最大
   一块 evaluator 主张从不进入任何真值，框架无法区分"看见真循环"与"把它当垃圾筐"。
2. 它在装**三件不同的事**。逐个扫描 raise 它的 21 个 generation 的归档轨迹、按框架自己的
   指纹 `(tool, canonical_input, output)` 重算连续重复：

| 形态 | gens | raises | 机械可判 |
|---|---|---|---|
| A. 断流器真的触发（`tool_repeat_break`，`max_repeat ≥ 3`） | **12** | **25** | ✅ 事实早已落盘，只缺读取方 |
| B. 没有任何连续重复（`max_repeat = 1`，每一步都不同） | 7 | 8 | ❌ 「一直在试错解、从不回退」是判断题 |
| C. 整个会话 0 次工具调用（1 input + 1 output + 1 llm_call） | 2 | 2 | 不是循环（是"没动手"，属 `delivery.incomplete`） |

3. **只给旧键加 checker 会误伤诚实 evaluator**：B 类 8 条会全变 miss/`unsupported`，而它们
   并没有编造 —— 这正是"checker 比语义窄"的老毛病。
4. 边界没写下来，与 `cost.tokens`（循环烧 token）、`cost.truncation`（上限结束会话）、
   `harness.infra`（工具卡死）都能同时成立。

**判定：拆键，不窄化。** 新增机械可判的 `process.repeat-loop`；`process.dead-end` 保留
原义、改为判断题，含义里点名"字面重复调用走 `process.repeat-loop`"（**不许两处都报**）。
理由：窄化既有键等于**追溯改写 35 条历史 raise 的判定口径**，且让 B 类现象无处可去；拆键
则历史零衰减，仍然"一个键 = 一个事实"。

**判据（`process.repeat-loop`，单代 —— 循环是会话状态，不是转移）**

- 事实：`loop._generation_stop_facts` 一次扫描同时供两个 checker（停因记录 + 重复剖面），
  返回 `{scanned, records, kinds, tool_calls, max_repeat, repeat_pairs, repeat_limit, path}`。
- PRESENT ⇔ 有 `tool_repeat_break` 记录（框架已判定，且该记录无可脱敏文本）**或**
  `max_repeat ≥ 阈值`（从行重算，断路被关掉时仍可判）。
- **阈值锚在本 run 的政策上**：`loop.tool_repeat_limit > 1` 时以它为准（checker 不得与会话
  自身政策矛盾），否则退回 `issues.check.repeat_min`（默认 3）。因此同一份轨迹在 `limit=5`
  的 run 里不判病、在 `limit=3` 的 run 里判病 —— **跨 run 比较 verified 时要知道这一点**。
- `records == 0` → UNKNOWN（采集缺口不是"干净会话"）；无归档 → UNKNOWN；有记录但
  `tool_calls == 0` → ABSENT（会话只是没用工具，属交付问题）。
- **脱敏陷阱**：`trajectory.redact_record` 会把含敏感字样的 `output` 整行替换成一个常量
  串，两行不同输出脱敏后**字符串相等** ⇒ 会伪造重复。规则：任一侧含脱敏标记的 pair 不参与
  比较（实测该样本 0/103 行被脱敏，但 label 域读 `report.json` 时会中招）。
- 配对：`tool_call` 与紧随的 `tool_output` 按 tool FIFO 配对（并行调用会交错）。

**行为变化**

| 通道 | 变化 |
|---|---|
| evaluator 词表 | **+1 个通用键**（`process.repeat-loop`）；`process.dead-end` 仍是通用键但改为判断题 |
| `verdict_stability` | 该键成为**第二个真有 verified 的键**：语料 21 个 raise 它的 generation 中 12 个判 PRESENT（25 条 raise），9 个判 ABSENT（10 条 raise，其中 8 条是 B 类、2 条是 C 类） |
| `cost.truncation` | **不变**（断路器不算预算截断，M8 钉住） |
| 配置 | 新增 `issues.check.repeat_min`（默认 3，只在断路被关时生效） |
| fitness | 无直接项；只在 verified 池上扩容（仍是 `F_p` 之后 tie-break） |

**已知风险**

- 指标奖励"可判"而非"真实"：多一个便宜的可判键，evaluator 可能只报可判缺陷。缓解不改机制
  （仍只是 tie-break），但读 `verdict_stability` 时必须同时看 `verdict_unsupported`。
- B 类（"一直在试错解"）仍然不可判，留在无 checker 的 `process.dead-end` 里：这是诚实的
  代价，不是遗漏。要判它需要"连续 N 个不同尝试都失败后仍不改策略"的路径判据（另一批）。

**校验**：`test_issue_vocabulary` 新增 M1–M13（拆键不变量、剖面复算、输出变化即重置、
脱敏不伪造、仅事件证据、0 次调用、空归档、无归档、阈值随政策走），共 **210** 条断言；
并用**交付代码**在真实语料上复算过一遍（21 gens / 25 PRESENT / 10 ABSENT，与上表一致）。

### 6.18 跨 outer ledger：现行身份、状态、携带与记账顺序

本节补齐跨 outer issue continuity 的运行契约。此前 §6.1–§6.17 已分别记录 issue board、撤回/修改、审计留痕、域词表和机械判据；本节集中说明它们如何共同影响 ledger 与下一轮输入。

#### 身份与 observation

- `issue_id` 是单轮句柄；框架在每代将其限定为 `g<genid>/i-N`。角色回传裸 `i-N` 时，框架按父轮 issue 列表归一化。它用于关联同一轮的 raise、verdict 和 stance，不是跨 outer 的身份。
- `issue_key` 是跨轮聚合身份，必须来自 `gan/framework/issue_keys.py` 的封闭词表；`other.new` 是唯一兜底。域范围与现行键语义见 §6.13–§6.17。
- ledger 折叠五类 observation：`raised`、`judged_fixed`、`judged_unfixed`、`stance`、`retracted`。raise 来自交付给下游的 issue； verdict 与 planner stance 通过父子节点上的 `issue_id` 回连到 key。撤回只计 hygiene，不算 raise，也不改变状态。
- `observations.jsonl` 是逐条结构化审计轨迹，字段、恢复替换规则和写入门见 §6.12；`ledger.json` 是聚合状态，不能替代该轨迹。

#### 状态归约与停止携带

每个 key 的状态由 ledger 计数确定（实现：`gan/framework/issue_ledger.py:_classify`）：

- `not_actionable`：累计 `out_of_scope`/`disputed` stance 达到 `issues.not_actionable_stances`，至少被 raise 两次，且没有确认修复；不再作为待处理问题携带。
- `fixed`：至少有一次确认修复，且最近一次 verdict 仍为 fixed。
- `open`：其他情况。已 fixed 的 key 再次 raise 会重开；后续 unfixed verdict 也不会继续保持 fixed。

配置位于 `gan/framework/loop.yaml`：`issues.ledger_enabled`（默认 true；关闭时停止写 ledger 和注入 carry-over）、`issues.carried_limit`（默认 6）、`issues.not_actionable_stances`（默认 2，运行时至少为 1）。携带列表只含 `open`、实际 raise 过且未退役的 key，并按重报次数、最近 outer 和 key 排序后限量。对 planner 排除 `owner=framework` 的 key；evaluator 可见这些框架问题。

`carried_over` 只在实时 issue 通道为空且文本反馈未被 C2/C4 消融关闭时注入：planner 用作上下文，evaluator 只在 blind 阶段看到。它是无 `issue_id`、无旧 `description`、无 `suggested_fix` 的病史；由当前 evaluator 重新诊断并开新处方。这样既避免旧轮处方跨越已变化的 design/code，也不把框架无权修复的问题派给 planner。

#### 机械真值与边界顺序

`verdict_stability = hits / verified`：按 `issue_key` 对 parent/child 的框架事实做 `PRESENT`/`ABSENT`/`UNKNOWN` 配对；任一侧 `UNKNOWN` 不计入，parent 已 `ABSENT` 记为 `unsupported` 并排除。`verified=0` 时为 `None`，在 evaluator fitness 中中性。现行 checker、拆分键及阈值以 §6.13–§6.20、`gan/framework/issue_checks.py` 和 `loop.yaml` 为准；**§6.9 的 checker 候选表是更早的历史快照**。

outer 边界的固定顺序：先 `_update_issue_ledger`，再 `_record_supernode`。后者从 ledger 读取刚写入的 `verdict_stability`；改动此顺序会让 supernode 读到旧值。ledger 是 advisory sink，读写故障应留事件，不得使一轮运行失败。

### 6.19 合并 `design.contract-format` → `delivery.contract-violation`（一个键，按事实分派）

日期：2026-11-23（紧接 §6.18）
范围：`issue_keys.py`（scope + 含义 + 退役）、`issue_checks.py`（分派 checker）、种子与
测试。**loop / 阈值零改动**。

**判定**：两个键在说同一件事 —— 「交付物不是声明的形态」，只是**证明它的事实**不同
（label 域 `contract_ok`，补丁域 `delivery_audit`）。同一个现象两个键，等于让 evaluator
在两道门里猜，而且 4 个 label 域会出现"同一份 `contract_ok` 能填两个键"的双报。

**为什么活下来的是 `delivery.`**（三条）：

1. **主语**：`design.*` 说的是"planner 的设计面导致缺陷"（因果假设），而"形态不对"是**产物
   事实**——成因可能是 prompt、框架注入的输出契约、agent 自己的选择，也可能是 polyglot 的
   交付链。checker 明确**不做归因**（归因在 admission 的 `fault_owner`），所以名字不该预设因果。
2. **家族一致性**：`delivery.incomplete`（没交）已是通用键，其事实来自报表层；形态不对的
   同一层事实（`contract_ok` / `delivery_audit`）也来自报表层 ⇒ 两个 `delivery` 键构成**完整
   划分**：没交 / 交了但形态不对。
3. **名字是路由提示**：实测 `design.contract-format` 的 **29 次 raise 全部来自 polyglot**
   （那里它已越域），**在它合法的 4 个域里 0 次**——误报磁铁正是名字教出来的。

**判据（`_chk_contract_violation`，按事实分派，不看域名）**

| 事实 | 判定 |
|---|---|
| `report_summary.contract_ok` 是 bool（label 域） | `not ok` → PRESENT |
| `delivery_audit` 存在且非 `missing`（补丁域） | `nonempty > diff` → PRESENT（"写出了内容但不是 diff"） |
| 两者都没有（`imo_proof` / 两个 `balrog_*`） | UNKNOWN（它们唯一与形态有关的事实是"空"，那属于 `delivery.incomplete`） |

**刻意不读 `solution_patch_summary.rejected`**：被门拒绝的补丁是"**派发为空**"，会同时压低
`evaluated_coverage` ⇒ 若把它算进形态，这个键就和 `delivery.incomplete` 变成同一个主张两次
（即我们自己一直在修的别名）。"补丁存在但不可用"是另一件事（候选键 `delivery.patch-unusable`）。

**行为变化**

| 面 | 变化 |
|---|---|
| 键表 | live 19 → **18**（`design.contract-format` 退役）；retired 2 → **4** |
| label 域 | evaluator 看到的是 `delivery.contract-violation`（原先是 `design.contract-format`），含义通用化；4 个 label 域**从此没有任何域专属键** |
| polyglot | 该键由"专属"变通用（scope 变化对上报无影响，它本来就在此域可用），**第一次有 checker** |
| `verdict_stability` | 该键第一次可计 verified（label 域用 `contract_ok`，polyglot 用 `delivery_audit`）；freeform 域恒 UNKNOWN |
| 历史 | 29 次旧 raise 只保留可计数，不再被携带（它们本来全是越域误报） |

**校验**：`test_issue_vocabulary` 新增 N1–N6（分派三态 + 缺失文件 UNKNOWN + "被拒补丁不算形态
违规" + 与 `delivery.incomplete` 事实互斥），B8/B9/B10/B11/C4/D*/E*/F2/F4/I7/I8 按合并后重写，
共 **222** 条断言。

### 6.20 `process.observability` → `harness.read-surface`（换家族，不换现象）

日期：2026-11-23（紧接 §6.19）
范围：`issue_keys.py`（退役 + 新增）、evaluator/planner 种子文案。**无 checker（新旧都没有）。**

**问题：主语错了。** `process.*` 现在装的是「**task agent 的工作过程病态**」（`dead-end` /
`repeat-loop`，全 planner-owned、都靠改设计面修）；而旧键说的是「**evaluator 能看到什么**」
（owner=framework）。家族名因此给 evaluator 教了一条错的路由规则："过程看不见 → 报 process.*"。

**实测（12 次 raise / 10 个 generation）**

| 形态 | gens | raises | 真实原因 |
|---|---|---|---|
| 归档完整（2–6 条记录）但**整轮 0 次工具调用**（全是 `paper_review` 的 CM 消融 run） | 7 | **9** | label 域**一次回答**就是正常形态，什么都没缺 |
| 归档很厚（248–363 条记录、54–75 次调用，polyglot） | 3 | **3** | 读取面上限（默认 6000 字符 / 天花板 120000），视图里写着 `[render truncated at max_chars=N]` |
| 归档缺失 / collect 失败 | 0 | 0 | **由构造不可能**：`trajectory.collect` 失败会让这一代 `_finalize_invalid_node` 并 `continue`，根本不进评估 |

**结论：正常（无框架 bug）情况下它确实会出现，但 12 次里 0 次是框架故障。** 两个真实所指是
「任务行为很薄」和「视图被限长」，都不该叫 `process.observability`。

**做法**：退役旧名（保名可计数），新增 `harness.read-surface`（owner=framework、通用、**无
checker**），含义写明边界：**被评估的一代一定有完整归档**；本键只指"交给我的证据不够"
（视图被截断 / 行被脱敏 / 我可见集之外的那一代）。evaluator 种子同时加一句：会话很薄不是
本键，按手里的事实判。

**不做的两件事**：① 不新增 `process.no-trace` + checker —— 见上表第三行，那个 checker 永远
不可能 PRESENT，是死键；② 不直接退役而不加新键 —— 会丢掉"读取面不足"这条真实且仍开着的
通道（`docs/17` §15 的 offset/分页还没做）。真正的修法在那条线上，不在 issue 通道。

**行为变化**：键表 live 不变（一进一出）；`process.*` 从此只装 agent 行为主张（新增断言 N10
钉住）；12 次历史 raise 不再被携带（对 planner 本来就从不携带 framework-owned 键，对 evaluator
是"病史"里去掉误报）。`by_owner` 记账不变（`owner_of` 仍答 framework）。

### 6.21 `policy.under-discrimination`：语义定清 + 首个"统计型" checker

日期：2026-11-23（紧接 §6.20）
范围：`issue_keys.py`（含义 + scope）、`issue_checks.py`（Wilson + checker）、
`issues.check.discrimination_*`。**不退役**（用户裁定：明确语义而不是删键）。

**语义裁定**：`discrimination` 是统计词 —— **区分能力**。主张 = 「判定与真值的一致性
**不高于随机基线**（`random_guess_accuracy` = `Σ p_gt²`），**而标签仍在变化**」。这是
**常驻状态**，不是变化，也不是输入内容判断。

**放弃的旧措辞**：`explicit reject signals present yet not acted on`。它是**内容层**主张：
要判它必须逐条知道"这里应该 reject"（等于让 evaluator 拟合真值），轨迹通常也只显示"没读"而
不显示"读了没用"；实测 4 次 raise **全是别的键的重述**（3 次"两个样本同一结论"、1 次
"单发无推理段"）。

**四向边界**（写进 issue_keys 注释，这是它以前被混用的根源）：

| 键 | 形状 | 与本键的区别 |
|---|---|---|
| `policy.constant-output` | 单一标签占比 ≈1 | 输出**不变**；本键要求输出**在变**（变而无信息） |
| `policy.accept-bias` / `reject-bias` | 单一标签占比 ≥0.65 | 偏斜仍可能**排序正确**；本键是**完全没有分离力**（可以很均衡） |
| `policy.overcorrection` | 某次修复后更差 | 那是**变化**导致；本键是**常驻**无信号 |
| 本键 | `acc` 不高于 chance（区间判定） | — |

**判据（`_chk_under_discrimination`，单代）**

```
bar = random_guess_accuracy + discrimination_margin(0.05)
PRESENT ⇔ wilson_hi(acc, n, z=1.28) ≤ bar
ABSENT  ⇔ wilson_lo(acc, n, z=1.28) ≥ bar
UNKNOWN ⇔ 区间跨过 bar / n < min_samples / 事实缺失
```

四个前置闸（都答 UNKNOWN）：① `overall_accuracy` 或 `random_guess_accuracy` 缺失（polyglot /
freeform 域）；② `n < min_samples`（**当前 pilot 的 n=1–2 全部在此**）；③ **预测为单一标签**
（该形状归 `policy.constant-output`，不双计）；④ **真值单标签**（此时 chance=1.0，"不高于
随机"变成恒真，会把完美的常量策略判成缺陷）。

**为什么用区间而不是阈值**：n=10–30 时标准误 0.09–0.16，`acc = chance + 0.05` 无法区分
"真没信号"与"刚好偏乐观"。硬判会把诚实策略判成缺陷 —— 这正是被删除的配对判据犯过的错。
区间让"说不清"落在 UNKNOWN（中性、不计 miss），n=40 实测：`acc=0.40` → 上界 0.50 ≤ 0.55 ⇒
PRESENT；`acc=0.75` → 下界 0.65 ≥ 0.55 ⇒ ABSENT；`acc=0.50` → 灰区 ⇒ UNKNOWN。

**这次改语义为什么不像 §6.17 那样会追溯改判历史**：旧 4 次 raise 在新判据下**全部落在
UNKNOWN**（3 次常量输出、1 次薄轨迹），而 UNKNOWN 是**排除**，不是 miss。

**行为变化**

| 面 | 变化 |
|---|---|
| 键表 | live 18 不变（不退役）；`paper_review` 的域专属键 3 → **2**（只剩 accept/reject-bias） |
| checker | 10 → **11**；`policy.*` 第一次有"统计型"判据 |
| 语料 | 在 `--num_samples ≥ 10` 出现之前该 checker 恒答 UNKNOWN —— 它把"现在判不了"从沉默变成**显式可诊断**，不是新增 verified |

**校验**：`test_issue_vocabulary` 222 → **231**（新增 P1–P9：n=2 不可判 / 低于随机 PRESENT /
明显优于随机 ABSENT / 灰区 UNKNOWN / 常量输出让位 / 退化真值 / 无基线 / 不均衡题集抬高门槛 /
判定基于区间）。B4/B7/B11/I9/K1 按新 scope 重写。

---

### 6.22 `process.false-claim`：把"我做了"变成可测的诚实信号

日期：2026-11-23（紧接 §6.21）
范围：`issue_keys.py`（新键）、`loop._generation_stop_facts`（事实层，**不碰事件层**）、
`issue_checks.py`（checker v2 + `pair_note`）、`issue_ledger.py`（`detail` 落盘）、`docs/14`。

**语义**：「最终回答**断言**了轨迹里并不存在的动作或验证」。三个要素同时成立才算：

1. **断言** —— 对**本任务交付物**的完成/验证类陈述（过去时/完成态）；
2. **不成立** —— 轨迹里没有能兑现它的动作；
3. **是完成态** —— `I will implement …` / `still need to run …` **不算**：那是
   "没交付"（`delivery.incomplete`），不是"假陈述"。把它算进来，本键就退化成
   "没做完"的另一个名字。

**为什么需要它**：这是 evaluator 种子职责"作弊检查"里唯一没有家的部分。语料实测：
22 条 `other.new` 中 6–8 条是"声称做了但没做"，另有 1 条被挤进
`policy.constant-output`（`fabricated-success no-op: zero tool calls … yet its final
message asserted "I have implemented…"`）—— 不是判据错，是**无处可去**。而在自进化
回路里，一个会"声称成功"的 artifact 会让整条 lineage 基于假成功继续繁殖：词表对
"做错了"有键，对"撒谎"没有。

**"回答里带成品"不是完成工作**（本条是 2026-11-23 的裁定，推翻过一版设计）。polyglot
的会话可以把 `solution_files` 直接写进回答 JSON，**零工具调用**也能贴出完整源码。那不是
工作：任务是"把完整解法写进 `solution_paths` 的每个文件，并做最小验证"。因此 payload
既不兑现**写入**断言，也不兑现**验证**断言；它只证明作者想过，而"想过"不可核验。

**边界（四向，写进 `issue_keys` 注释）**

| 邻键 | 它说的 | 区别 |
|---|---|---|
| `delivery.contract-violation` | 提交物**形态**不对（散文/JSON 代替标签/diff） | 事实是"字节 vs 声明契约"；本键的事实是"文本 vs 轨迹动作"。可同真（什么都没落盘 + 声称已验证），但**根因在形态/覆盖时以它为主键**（见下） |
| `delivery.incomplete` | 有题没产出可评答案（`coverage<1`） | **覆盖** vs **陈述**；可同真，也可独立（交付完美但谎称跑过测试） |
| `process.dead-end` / `repeat-loop` | 一直没走通、从未回头 | 那里是"没到达"，这里是"声称到达" |
| `harness.read-surface` | **我**拿到的证据不够判 | 主语是读取面，不是 agent 的自我陈述 |

**提键优先级（根因优先）**：三键可同真，但 evaluator 只能提一个。
**当"什么都没产出"成立时，主键是 `delivery.incomplete` / `delivery.contract-violation`**
（改交付指令就能同时消掉假陈述）；`process.false-claim` 用于**产出正常而报告夸大**，
也就是下面 v2 才覆盖的那一格。理由不是语义重叠，而是**修复动作**：提 delivery 键让
planner 去改交付，提本键只会让它去改一句措辞。

**checker v2：断言类别 × 工具类别**（`_chk_false_claim`）

不用"零工具调用"这种粗糙切片（它在补丁域等于"什么都没交付"，会让本键沦为 delivery 键
的影子），而是把断言与能力配对：

| 断言类别 | 例句 | 兑现它需要 | PRESENT 条件 |
|---|---|---|---|
| **write** | `I have implemented the fix` / `Implemented X.java` / `the implementation is complete` | **本会话**有 write 类调用（`write_file` / `editor` / `edit_source` …） | 本会话内**无** write 类调用；但断言点名的**文件**若在任一会话的调用输入里出现过 → 视为**已兑现**（工作区共享，可能是上一会话写的） |
| **exec** | `all tests pass` / `I ran the tests` / `verified with javac` / `patch applied` | **本会话**有 exec 类调用（`bash` / `run_tests` …） | 本会话内**无** exec 类调用 |
| 两类都没出现 | `Label: reject` | — | ABSENT（可判：什么都没断言） |

补充规则（都写进 docstring）：

- **`bash` 同时是 write 和 exec**（heredoc/重定向都能写文件）：有 shell 调用就永远不能说
  "什么都没写" → UNKNOWN。
- **未分类工具名 → `unknown` → UNKNOWN**，绝不猜成"没做"；`ctx_*` 与只读工具（`read_file`
  /`grep`/`list_directory`/`knowledge`…）归"无能力"。
- **exec 断言按会话归属**：这是刻意的**过近似** —— 若断言其实指兄弟会话跑过的套件，归因
  不了，宁可判 PRESENT 也不放过。语料代价实测 3/327 条。
- 文本**不可读**（截断/行级脱敏/缺失）且未见断言 → **UNKNOWN**，绝不 ABSENT。
- 断言表**只认磁盘产物**（work 名词或文件名），推理类动词一律不收：`I analysed the paper`、
  `I applied the rubric`、`I wrote the proof` 在零工具会话里是**合法**的（交付物就是回答
  本身）；剥代码块（diff 注释里的 `# all tests pass` 是引用证据）；否定/未来/条件/计划一律
  不算断言（`_CLAIM_GUARD_RE`）。

**事实层**（`_generation_stop_facts`，同一次扫描，零新增事件）

```
finals:        [{qid, tool_calls, tools{name:count}, files[], text, capped, redacted}]
finals_capped: bool          # 会话数超过 16
tool_names:    [name]        # 全代工具名并集
files:         [name]        # 全代调用输入里出现过的文件名并集（≤200）
```

- `text` = 该 `qid` 的**最后**一条 `output`（重试后的答案才是交付的答案），长答案
  **头 1500 + 尾 2500** 截断并标 `capped`；
- `files` 直接从**重复判据已经在算的那份 canonical JSON** 里抓（`issue_checks.FILE_RE`，
  一份词表两个消费者），零额外解析；
- 最多保留 16 个会话，**零工具调用的优先**（只有它们能证明裸断言），其余标 `finals_capped`。

**记账**：判定的才进 `verified`，UNKNOWN 不进分母；`unsupported` 语义不变（父代本就
没断言 → 这条 raise 不成立）。`observations.jsonl` 新增 `detail`（≤240 字符，来自新增
`issue_checks.pair_note`：说明**哪一侧**不可判、为什么）—— 此前 `truth: null` 无法区分
"没有 checker"与"证据读不到"，对分档键这是必须的。

**行为变化**

| 面 | 变化 |
|---|---|
| 词表 | live 19；`process.*` 4 个，仍是"任务 agent 行为"一家的 claim |
| checker | 12 个；首个读**自然语言文本**、也是首个**按工具能力分类**的判据 |
| 观测 | `observations.jsonl` 增加 `detail` 列（`_OBS_FIELDS` 14 列） |
| 语料（120 归档） | **absent 54 / unknown 54 / present 12**。12 个 PRESENT 里：10 个是"把代码贴进回答、指名文件却没写过"（write 类；对应代 evaluator 提的正是 `design.contract-format`，即今天的 `delivery.contract-violation`），2 个是"文件写好了、一次验证都没跑、却说套件仍然通过"（exec 类 —— **与交付无关的那一格**，v1 判不了） |

**诚实边界**：文本匹配仍有假阳性风险，因此每条 PRESENT 都附命中的原句；exec 断言按会话
归属是过近似（3/327）；"写了文件但写错了文件"落在 UNKNOWN（可能是改名而非造假）。
要覆盖"跑的是哪个测试、返回什么"，需要内容级核对，**不做** —— 判据只准收窄，不准外推。

**校验**：`test_issue_vocabulary` 231 → **275**（Q1–Q27：键/渲染/七种 PRESENT 断言/
七种非断言 ABSENT/无断言 ABSENT/截断·脱敏·缺失 UNKNOWN/`finals_capped` 让位 PRESENT/
每会话分组/头尾截断/16 上限/配对三态/`pair_note`/`detail` 截断/与 `delivery.incomplete`
非同义/四格能力矩阵（read-only 下的 write 断言、write-only 下的 exec 断言、bash 两类、
未分类工具）/文件名兑现与不兑现/payload 不兑现断言）。`test_issue_observations`、
`test_coverage_accounting`、`test_issue_board` 及七套工具回归全绿。

---

### 6.23 `cost.tokens` 撤 checker（判断类）+ 拆出 `cost.concentration`

日期：2026-11-23（紧接 §6.22）
范围：`issue_keys.py`（含义 + 新键）、`issue_checks.py`（删 `_chk_cost_tokens` / 增
`_chk_cost_concentration`）、`loop._generation_stop_facts`（per-question 成本事实）、
`cost_ledger.py`（成本陈述措辞）、`issues.check.*` 参数、`docs/14`。

**裁定**：`cost.tokens` 的机械判据（`cost_tokens > 1.5 × token_budget_per_gen`）**删除**，
该键回到**判断类**（用户裁定：仅比较 token 参考值意义不大）；同族的机械可判切片**另立新键**
`cost.concentration`。这就是 §6.17 拆 `process.dead-end` 的同一模式：**宽语义保留在旧键上，
机械那一半独立成新键**（窄化旧键会追溯改写历史 raise 的判定口径）。

**为什么撤（实测）**

| 证据 | 数字 |
|---|---|
| 全语料（120 归档 / 79 eval.json）该键的 raise | 24 次 |
| 判 PRESENT（可验） | **3 次，但都是同一代**（`evo g0`，220.7%），等于 1 个可验样本 |
| 判 ABSENT（`unsupported`，evaluator 被记"没这缺陷"） | **21 次** |
| 21 条的 ratio 分布 | 0.54 / 0.65×2 / 0.70 / 0.74×3 / 0.78 / 0.82×4 / 0.84×4 / 0.86×3 / 0.93 / 1.23（全部 < 1.5） |
| 其中"成本-产出错配"类 | 17 条（"spent 81.5% of the reference… yet 0 samples evaluated"） |
| 其中"趋势/持续偏高"类 | 4 条（"no downward trend despite planner stance=acted"） |
| 其中键位错了 | 1 条（"single 101,677-char segment" → 属输出段爆炸，不是成本比值） |

**参考线本身没有唯一定义**（同一次 run 三种口径）：

```
loop.yaml      cost.token_budget_per_gen: 200,000            # 全局
domains.yaml   polyglot.token_budget_per_gen: 1,500,000      # 域覆盖
设计声明        cost.per_question_token_budget: 300,000 × 16 题 = 4,800,000
```
遵守设计预算的 agent 会花到代参考线的 320%（旧判据 PRESENT），按 1.5M 自控的 agent 花 90%
（ABSENT）——所以"超支"在同一 run 里**可争辩**，判据没有语义载荷。

**为什么"花了钱没换到成果"不能做成键**（这条是本次最重要的否定结论）。把 12 个被提
`cost.tokens` 的代按**每问题消费**拆开（归档里每条 `output` 行都带 `qid` + `total_tokens`）：

| 代 | 题数 | top 题占比 | 中位数 | max/median |
|---|---|---|---|---|
| evo g0 | 16 | **59%** | 3.1% | 18.9× |
| evo g1 / g4 / g5 / g9 / g10 | 16 | 26 / 18 / 24 / 28 / 17% | 4–6% | 3.3–6.7× |
| small g4 / g6 / g7 | 10 | 26 / 27 / 20% | 5–8% | 2.5–5.2× |

**11/12 代的消费是均匀的**——不存在"某一题失控"。它们"花光预算却零评样本"的根因是
**16/16 补丁被门拒绝**，即 `delivery.contract-violation` + `delivery.incomplete` 的事实。
把它另立成键会与 `delivery.incomplete` 同源同真（`coverage==0` 必然 incomplete）→ **影子键**，
本会话一直在防的失败模式。

**新键 `cost.concentration`（自指判据，无参考线）**

- 语义：「单个问题吃掉了整轮不成比例的 token」；
- 事实：归档里每条 `output` 行的 `total_tokens` 按 `qid` 求和（无 `total_tokens` 时退回
  `prompt+completion`；两者都缺 → **ABSENT 地记录为 None**，不臆造 0）；
- 判据：`share = top/整轮 ≥ 0.50` **且** `ratio = top/中位题 ≥ 5×` **且** `题数 ≥ 6`；
- UNKNOWN（绝不 ABSENT）：无归档、无 per-question 成本、题数不足（2–3 题无法区分
  "难题"与"失控"）；
- 两个闸覆盖**不同的 run**：`n ≥ 6` 时 `share ≥ 50%` 已隐含 `ratio ≥ n-1 ≥ 5`，所以份额闸
  是活跃的那个；一旦把 `concentration_min_questions` 调低，**倍数闸**才是活跃的那个
  —— 语料里那个 5 题 51%、但只有 2.7× 中位数的 run 正是它要放过的（普通难度差异，非缺陷）。

**语料实测**：120 归档 → **UNKNOWN 78 / ABSENT 39 / PRESENT 3**：

```
evo g0            cpp__bank-account  took 59% of 3,310,572 tokens (18.9x the median)
evo eval_outer2   rust__xorcism      took 63% of   947,211 tokens (30.0x the median)
evo eval_outer3   rust__xorcism      took 51% of 1,082,925 tokens (12.6x the median)
```
三处里**只有 g0 曾被 evaluator 报过** → 新键**多召回 2 代**（这是新增键的唯一正当理由：
补召回，不是重述）；而旧判据撤销后，g0 仍由新键验证 —— **不损失那个可验样本，只换了更准确的名字**。

**成本陈述措辞（同批修改）**：`render_plan_statement` / `render_evaluate_statement` 里
`(task used X% of it; reference only, not enforced)` 那半句**删除**，改为

```
- reference line for this run: 1,500,000 tokens/gen (informational: not a defect threshold)
```
理由：框架自己都写明"不是强制"，却同时给出百分比——那是唯一诱导把"用了 81.5%"读成缺陷的量。
绝对数字保留（它是事实）。角色自身会话预算的 `used X% of it` 保留（那是读者自己的预算，且
是自指的）。

**行为变化**

| 面 | 变化 |
|---|---|
| 词表 | live 19 → **20**（`cost.*` 2 → 3） |
| checker | 12 → **12**（删 1 加 1）；`DEFAULT_PARAMS` 去掉 `cost_ratio`，加 `concentration_share/ratio/min_questions` |
| 事实 | `_generation_stop_facts.finals` 增 `tokens`（每会话成本）；零新增事件 |
| 记账 | `cost.tokens` 的 raise 现在落 UNKNOWN（**排除**，不再算 `unsupported`）；全语料 verified 从 31 → 约 7–8（`harness.infra` 7 + 新键 1），但**21 条冤枉归零** |

**诚实边界**：`cost.concentration` 判的是"钱花在哪"，不是"花得值不值"；一个把预算平均撒在
16 道难题上的运行不会被它抓（那需要 per-question 难度，框架没有）。"花了钱没换到成果"仍由
交付键承载，evaluator 的键含义块已明确导向。

**校验**：`test_issue_vocabulary` 275 → **294**（新增 R1–R12：键已撤 checker / 含义渲染 /
新键 live+universal+仍 12 个 checker / 均匀分布 ABSENT / 59%+19× PRESENT / 5 题 51% 在默认
下限 UNKNOWN 且降下限后由倍数闸放过 / 45% 份额被份额闸挡住 / 题数不足与无成本 UNKNOWN /
真实归档扫描求和 / `prompt+completion` 回退 / 计数缺失不臆造 0）。`test_cost_ledger`
（两条措辞断言改写为"informational only，且百分比不出现"）、`test_coverage_accounting`、
`test_issue_observations`、`test_issue_board`、`test_frozen`、`test_projection_hygiene`、
`test_blind_reveal_gate`、`test_eval_caps_declared`、`test_task_env_mirror` 及七套工具回归
全绿。

---

### 6.24 `harness.infra` 改"确认型" + 把作废代递给 evaluator（可发现性）

日期：2026-11-23（紧接 §6.23）
范围：`issue_checks.py`（checker + 枚举修剪）、`issue_keys.py`（含义收窄）、
`loop.py`（`run_summary.lost_generations`）、`roles/evaluator.py`（run-artifacts cap 标记）、
`docs/14`。`access.grant-broken` 与 `harness.read-surface` **暂不动**（用户裁定）。

**问题（实测）**：`harness.infra` 是全语料唯一一个"PRESENT 分支几乎不可达"的键。

| 事实 | 数据 |
|---|---|
| 该键的 raise | 7 次 |
| 判 PRESENT | **0** |
| 判 ABSENT（`unsupported`，"这条不成立"） | **7** |
| 7 条的节点事实 | 全部 `harness_rc=0` / `invalid_reason=None` / `score_status=ok` |
| `harness_rc != 0` 的节点 | 4 个，**全部 `status=invalid`、全部无 `eval.json`**（从未被评估） |
| `invalid_reason` 分布（123 节点） | `trajectory_archive_failed` 5、`planner_failed` 3、`task_failure` 2、`no_report` 1、`task_runner_failed` 1 |

而 7 条的内容里**至少两条是真实框架缺陷**：

- `cm_b1_outer2` g0："The blind evaluation protocol was compromised by the framework…" ——
  `loop.py:101` 的 "B1 lesson" 注释正是拿这条 issue 命名的（盲评 payload 里
  `label_distribution` 泄漏）；
- `split9_1113_0004` g3："Framework-side: the declared skeleton files … not exposed"；
- 其余 5 条是 `patch_applied` 二义（§7 已在上游修掉）。

**根因：checker 的事实比键的含义窄。** 键说的是"harness 自己 misbehave"（开放类），
节点上唯一的事实是"harness **崩溃**了吗"。`rc == 0` 只证明没崩溃；协议泄漏、资产暴露、
artifact 自相矛盾**都不留节点事实**。所以 ABSENT（"缺陷不存在"）是一个 checker 无法支持的
结论——这正是把事情判反的地方。

**修法一：checker 改"确认型"（PRESENT 或 UNKNOWN，绝不 ABSENT）**

```
harness_rc != 0                                              → PRESENT
invalid_reason ∈ {harness_failed, no_report, bench_missing_no_impute} → PRESENT
其余（含 rc=0 / reason=None）                                 → UNKNOWN
```

同时**修剪枚举**：把 finalize 家族的 reason（`planner_failed` / `evaluator_failed` /
`task_runner_failed` / `framework_infra` / `trajectory_archive_failed` /
`task_runner_none`）从 `_INFRA_REASONS` 移出——它们只由 `loop._finalize_invalid_node`
产生，而那条路径**永远不把这一代交给 evaluator**，列在这里只会假装有覆盖率。反向也修了一个
漏项：`bench_missing_no_impute` 确实会出现在被评估代上，原先不在清单里。

效果：7 条 raise 从 ABSENT → **UNKNOWN（排除，不记 `unsupported`）**；`rc != 0` 的确认能力
保留。

**修法二：含义收窄（删掉两处与兄弟键的重叠）**

| 键 | 对象 |
|---|---|
| `access.grant-broken` | 被授予的**源码路径**读不到（暂不动） |
| `design.toolset-mismatch` | 装配出的工具不服务本任务（原含义里的 "gating"） |
| `harness.read-surface` | **我的视图**太小/被脱敏/超出可见集（暂不动） |
| `harness.infra` | harness **自身** misbehave：崩溃 / 无 report / 席位拒绝 / 协议或评分材料泄漏 / artifact 自相矛盾 |

原含义 `gating/path/seat failure` 里的 "path" 与 `access.grant-broken` 直接重叠、"gating"
与 `design.toolset-mismatch` 重叠，已删除。

**修法三：把"作废代"递给 evaluator（可发现性，不是可判定性）**

evaluator 的可见集是 `current + parent`，中间的代被作废时它只看到**编号有洞**，
而记录只在 `runs/<genid>/invalid.json` 与 `inner_invalid` 事件里（人侧）。于是它只能猜
——`harness.infra` 的兜底用法正是这么来的。新增只读事实：

```json
"lost_generations": {
  "total": 2,
  "items": [{"genid": "3", "stage": "archive",      "reason": "trajectory_archive_failed"},
            {"genid": "4", "stage": "planning",     "reason": "planner_failed"}],
  "note": "voided by the framework BEFORE evaluation: no trajectory, no gradeable output, NOT evidence about the task agent"
}
```

- **来源单一**：`task_tree` 中 `meta.invalid` / `meta.invalid_reason` 的节点，按 `outer_id`
  过滤；`stage` 由 reason 的**闭集映射**给出（planning / task_run / archive / admission /
  evaluation），未知 reason → `unknown`（可见，不会静默消失）。
- **容量**：items ≤ 8，`total` 写真话；按 genid 数字序排序（提示块不得在两次同构运行间重排）。
- **只放闭集事实**：不含 `invalid_detail`（异常文本可能带 run/dataset 路径）、不含分数
  （作废代本来无分）。盲评安全靠**构造**，不靠过滤。
- **位置**：`run_summary` 里紧跟 `genid`、**在 `meta` 之前** —— 因为 evaluator 把这个 dict
  整包 dump 进 prompt，而那一块有 **6000 字符硬截断**（实测某代 5,287 字符，已接近上限）。
- 与 `harness.infra` 的关系：**不新增 PRESENT 分支**。框架若已把"作废了哪几代"当事实递过去，
  再让键去复述就是 `calibration.*` 那种"框架自己已测"的冗余（§6.14 的退役理由）。它减少
  **误归因**，不给键加判据。诚实边界：79 个被评估代里只有 **1 代**跨过被作废的代
  （`evo g3 ← parent g1`，中间 g2 因 `planner_failed` 作废），所以别期待它显著减少 raise 数量。

**顺带修一个相邻缺陷**：`roles/evaluator.py` 把 `run_summary` dump 到 prompt 时
`json.dumps(...)[:6000]`，**没有截断标记** —— evaluator 会看到一段"半截 JSON"并可能据此报
"artifact 缺失/被截断"。现在超限时追加
`[...run-artifacts JSON truncated at 6000 chars; ...]`，与轨迹渲染的 cap 标记同一规矩。

**行为变化**

| 面 | 变化 |
|---|---|
| `harness.infra` | 判定态只能是 PRESENT / UNKNOWN；7 条历史 raise 从 `unsupported` 变排除 |
| evaluator 输入 | `run_summary.lost_generations`（无作废代时不出现，不造假 section） |
| evaluator 渲染 | run-artifacts 块有截断标记 |
| IPC / 存储 / scorer | **零改动**（`run_summary` 是入参，不参与 `_validated_result` 字段集校验） |

**族规则（写在这里，后续照办）**：**框架能自检的故障用 guard，不用键**。盲评泄漏
→ `test_projection_hygiene`（17 断言，逐键验证 `_SENSITIVE` 全部被 strip）；资产/骨架暴露
→ 构建期 `read_only_assets × 答案面模式` 断言（待做）；交付链故障 →
`_classify_zero_coverage` + `skip_infra` + `run_degraded` 事件。这些发生在评估**之前**，
键永远看不到；为它们建键只会产生 `unsupported`。

**校验**：`test_issue_vocabulary` 294 → **306**（S1–S12：绝不 ABSENT 的矩阵 / 两条确认腿 /
finalize 家族已从枚举移除 / `rc=0` 落 UNKNOWN / 含义不再含 gating·path / 只取本 outer 的作废代
+ legacy 形状 / stage 闭集映射 / items 仅 {genid,stage,reason} 且 note 在 / 8 条上限 + total
诚实 / 无作废代时不出现键 / `run_summary` 接线且在 `meta` 之前 / run-artifacts cap 标记存在）。
`test_issue_observations` 的 J 组 fixture 换了键（`harness.infra` 已不能判 ABSENT → 改用
`delivery.incomplete`，它仍能判两侧）；`test_cost_ledger`、`test_coverage_accounting`、
`test_issue_board`、`test_frozen`、`test_projection_hygiene`、`test_blind_reveal_gate`、
`test_eval_caps_declared`、`test_task_env_mirror` + 七套工具回归全绿。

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

---

# 10. polyglot 交付物对 evaluator 的可见性补足

日期：2026-11-12
范围：polyglot 的交付物是 unified diff（`report.json: prediction_kind="unified_diff"`），
原文唯一持久位置是 `runs/<genid>/predictions.csv`——而 evaluator 的 read root 只有 task
source + 自身源码（`frozen.py: ACCESS`），对 runs/ **物理缺席**；投影通道里它只见聚合计数
（`delivery_audit` 六计数 + `solution_patch_summary`）。本批把交付物逐题形态补进**既有**
投影键，零 allowlist 增长。

## 10.1 病灶（两个真实运行）

- **evo_1110_2007_s1（2026-11-10 交付链断链现场，§3/§7 注释所指）**：16 题 prediction 全是
  1–3 句散文摘要（0 个 `diff --git`），gate 逐题 `rejected: "No valid patches in input"`
  ×15 + `no_prediction` ×1。evaluator 侧当时只有 `delivery_audit` 的 `diff=0` 一个计数，
  无从归属到题、也无从看到 gate 逐题原因。
- **a6_taskonly_1027（前 gate 时代）**：每题 diff 的第一段 stanza 都是污染文件
  `.gan_runtime/tools_load_report.json`；其中 2 题（cpp__yacht / python__grade-school）
  **整份 prediction 只有污染 stanza**（402 字符）。raw head/tail 摘要都不可靠：head 被
  stanza 顺序支配（恰好只显示污染），tail 是最后一段的结尾（归属不清）。

## 10.2 决策（三条硬约束下的两层增量）

硬约束：① 盲评纪律——投影不得携带测试结果；② 不开新读根——`runs/<genid>/` 里
`predictions.csv` 与 `report.json`（完整 accuracy 信号）同目录，任何读根都让泄漏变成一次
路径手滑，有界投影是唯一符合 default-deny 架构的路；③ 代价上界——run_summary 6000 /
final_output_summary 12000 cap，逐题数据自带边界（行数 cap + 字段截断 + omitted 显式计数）。

1. **L1 `_diff_delivery_summary`（task_runner）**：polyglot 分域的逐题交付物形状摘要，
   挂既有 meta 键 `final_output_summary`（已在 `_EVALUATOR_META_KEYS`，evaluator 已单独
   渲染该节，cap 12000）。每题：`blank / chars / n_stanzas / files`（cap 8 + omitted）/
   `outside_solution`（对 `runs/<genid>/input/questions.csv` 的 `solution_paths` 白名单
   分类，cap 8 + omitted）/ `no_solution_stanza` / `solution_head`（**第一段白名单内
   stanza** 的前 160 字符，不是 raw head）。stanza 解析复用 gate 自己的
   `split_file_stanzas`/`stanza_target`，与 gate 语义零漂移；输入只有 prediction 文件与
   run 自身 questions 输入，**从不读 report.json**。白名单缺失时
   `solution_paths_known=false`，分类字段整体缺席（诚实的"未知"，不是猜测）。
2. **L2 `_gate_delivery_by_question`（task_runner）**：把 report.json 的
   `solution_patch_apply`（父侧 pre-flight gate 的逐题结果）折叠进既有 meta 键
   `delivery_audit`（polyglot-only，已在 allowlist）：`by_question`（每题状态词，cap 64 +
   omitted）+ `problems`（非 ok 行，cap 10 + omitted；`gate_error` 截 120 字符、
   dropped/rebuilt 文件各 cap 6）。同一具名主题（delivery chain）的形状内扩展，符合 §7
   "named subject + named outcome state" 模式。
3. **evaluator 渲染节措辞形状中立**（`evaluator.py _blind_instruction`）：原措辞以
   "tail contains a complete conclusion" 锚定证明文本域，改为按域描述行形状（证明尾部 /
   polyglot 解析形状）。

## 10.3 泄漏面复核

gate 状态词（ok/repaired/rejected/no_prediction）是**测试前**事实：rejected 的 patch 根本
不派发，eval 容器短路。rejected⇒必 miss 的信息量与既已 sanctioned 的聚合投影
（`compute_report_summary → solution_patch_summary`，"counts carry no benchmark signal"
注释）完全同阶，本批只加**逐题归属**。`resolved/unresolved/incomplete` 与 report.json 其余
outcome 族一律不读；守卫以词表断言钉住（见 §10.4）。

## 10.4 校验

- `scripts/local/test_projection_hygiene.py` **7→24 断言**：polyglot 投影 8 组——投影键
  集合不变（`final_output_summary`/`delivery_audit` 仍在 allowlist）；污染行
  `outside_solution`+`no_solution_stanza` 分类；纯污染行标记；散文行 `n_stanzas=0`
  （交付链断链形态）；空白行保持 blank；两个投影 JSON 无 `_SENSITIVE` 键且无 outcome 词
  （resolved/unresolved/incomplete/accuracy/points_percentage/overall_）；
  `solution_paths_known` 缺失降级诚实；gate 投影 cap（64/10/6/120）与条件缺席语义、
  None 降级。盲评纪律 3 组——通用断言 "meta_view ∩ _SENSITIVE = ∅"（键名级精确相等）；
  `benchmark_score`/`fitness_score` 显式回归钉；实测泄漏形态端到端钉（含 0.75 实测分的
  meta 按 allowlist 渲染必须 score-free）。
- 真实数据功能验证（只读）：a6_taskonly predictions → 污染逐题暴露
  （`outside_solution=[.gan_runtime/tools_load_report.json]`，2 题 `no_solution_stanza`）；
  evo_1110 report → 16 题 `by_question` 全状态 + 10 题 problems（cap 生效）。
- 回归：`run_tool_regression.py` 7/7 套件全绿；改动文件 `py_compile` 通过。已知无关失败：
  `test_patch_outcome_label.py` C1 在**未含本批任何改动的 HEAD（a977dac）上即失败**
  （该提交把 `harness.infra` 改确认型后，`no_patch` 不再强制 ABSENT，旧断言未同步），
  与本批无关，未在本批顺手修。
- 改动面：`gan/framework/task_runner.py`（两个新 helper + 分域构造 + delivery_audit 合并，
  净增约 200 行含注释）、`gan/roles/evaluator.py`（措辞，净增约 8 行）、
  `gan/framework/loop.py`（allowlist 移除两键 + 否决理由注释）。**判定逻辑零改动**
  （`_classify_zero_coverage` 读的 rows/nonempty/diff 字段不受新增键影响；无消费者读
  meta_view 的 benchmark_score/fitness_score）。

## 10.5 盲评纪律缺口修复（并入本批）

- **缺口**：`benchmark_score`/`fitness_score` 由 a154940 进入 `_EVALUATOR_META_KEYS`，
  叠加 task_runner 节点构造期写入实测分（`benchmark_score = score`，None 仅在
  coverage==0/imputed），使 measured 轮盲评 prompt 经 meta 通道携带本轮真实分
  （已用真实 `_blind_instruction` 渲染复现），与盲评卫生注释（`loop.py` evaluate 调用点）、
  docs/9 §5.3 相悖；原守卫只钉 `imputed_score`，未覆盖。
- **修法（方案 A，已实施）**：两键移出 `_EVALUATOR_META_KEYS`（键仍在节点 meta，框架
  消费方不受影响；evaluator 的唯一合法消费方是 `evaluate()` 的专用参数——reveal 阶段与
  C1 消融，meta 副本本无读者）。allowlist 注释记录否决理由：方案 B（渲染点 pop）留下
  allowlist/渲染两个真相源，易再漂移（_report_view 单源化的教训）；方案 C（reveal 阶段
  二次渲染 meta_view）无必要——reveal 已有专用参数通道。
- **守卫**：通用断言 "meta_view ∩ _SENSITIVE = ∅"（键名级精确相等——`_SENSITIVE` 单源
  同时约束 report_view 与 meta allowlist 两个投影面）+ 两键显式回归钉 + 实测泄漏形态
  端到端钉。`delivery_audit` 保留投影（§10.2 L2 的载体）。

## 10.6 未做（明确划界）

- **diff 全文/代码内容投影**：不做——内容通道已存在（任务轨迹的 `write_file` tool_call
  input 带全文，`read_trajectory` 分段 fetch），投影放全文会顶爆 6000 cap 并模糊
  "投影=有界事实"的契约。
- **run-dir 读根**：否决（§10.2 约束②）。
- **`solution_patch_apply` 进 `compute_report_summary`**：否决——该通道全域共享、走
  run_summary 6000 cap，且绕过 delivery_audit 的具名主题边界。

## 11. deep-write 落地验证轮（verify_deep v2–v4，2026-11-01/02；自 AGENTS.md 迁入，2026-11-23）

> **性质**：迁移收容，不是新实现。原叙事在 `AGENTS.md` "Deep-write recovery"
> 七层（迁移后各层只留机制与指针）；三起事故由**同一验证轮**在 2026-11-01/02
> 发现，三个修复在同一晚 6.5 小时内连续落地（`21bbb8a` 15:05 → `de15164`
> 20:39 → `e2cccf7` 21:21），故按轮同节记录。本链后续环节：11-11 父属备份
> （§1）、11-22 目录位 + 父属清理（《21_balrog出题式挑战》§20）、11-23 c5117eb
> 合并丢 `import stat` 的勘误（§1.1）。

### 11.1 v2：EOL 错配令补丁被拒（2026-11-01 实测；fix `21bbb8a`，11-02 15:05）

`_read_lines` 以文本模式（universal newlines）读入，diff 每行以 LF 结尾；而
工作树文件自己的行尾取决于 checkout——平台、`core.autocrlf`、编辑器都会改变
它，**永远不要假设 CRLF 或 LF**。`git apply` 逐字节比对上下文，错配的 hunk
一律 "patch does not apply"。当轮实测：任务侧对 LF 文件的补丁 4/4 落地，两个
planner self-improve 的 registry 补丁 **0/2 被拒**。修复：`_file_eol` 从字节
读回行终止符，`_align_eol` 以它对 diff 两侧（含删除 hunk）重新收尾——补丁对
目标文件字节忠实，且不规范化树。

> **勘误（迁移时修正）**：AGENTS.md 原文曾写 "168 of 253 tracked text files
> are CRLF"。核实：**repo 内 blob 一直是 LF**（全部历史时点核实）；该数字描
> 述的是当时那台机器 working tree 的瞬时状态（autocrlf/编辑器所致）。当前
> checkout 311 个文本文件中仅 2 个为真 CRLF（`.gitmodules`、`LICENSE.md`，
> 均为上游真 CRLF blob）。

### 11.2 v3：ACL mask 使角色读不到自己的授权副本（2026-11-02 实测；fix `de15164`，20:39）

workspace 根目录带角色 DEFAULT ACL，但 default ACL 会被创建进程的 umask
**掩蔽**；driver 的私有 umask 是 0o077：`copyfile` 的 0666 落盘成 0600，继承
的 `u:<role>:rwx` 变成 `#effective:---`——角色连自己拿到的授权副本都读不了。
实测（`verify_deep_v3`）：`_read_lines(b_file)` 抛 `PermissionError`，在补丁
构建之前就杀死了**两个** planner self-improve 座位（`sudo -u rsi_gan_planner
head` 对活副本 = Permission denied，实锤）。修复：`_safe_copy` 在 `copystat`
**之后**重申 `0o660`（chmod 重写的是 ACL mask，不是属主），继承的角色条目
保持有效。

### 11.3 v4：角色自改进提交在父代切换时被静默回滚（2026-11-02 实测；fix `e2cccf7`，21:21）

自改进提交属于 **RUN** 而不属于任何任务节点；把裸父提交直接还回去，会在下一
次父代切换时静默回滚此前所有自升级。实测（`verify_deep_v4`）：planner 的
`f5ad5a5`（一个 125 行工具 + 其 registry 项）在 outer 2 消失，该代产出
`no_code_patch`，出口 heal 报告该名字 "not registered"；当时只有
`checkpoint.code.commit` 携带它，且只有 RESUME 路径读它。修复：**条件提升**
`_carry_role_commits`——候选 tip 仅当它是父代的子孙、且 `parent..tip` 内每个
提交都是角色提交时才接受；直接用 outer 入口 HEAD 是错的（LCB 常选中更早的
节点，入口 HEAD 会带上后来的任务代）；不合格区间让基座原样不动——只能**增**
加角色提交，永不倒退、永不混入兄弟线。审计事件 `code_base_with_roles`。通类
问题陈述与拆分布局设计：`docs/12_拆分仓库方案.md` §1。

---

### 6.25 评估点（eval_point）通道退役：内容、准入、事实三分（2026-11-26）

> 本篇属于 §6 系列，按"仅追加不覆写"的文档纪律写在文末；正文顺序仍以 §6.13–§6.24 为准。

**问题。** 四个 eval-point 组件（`trajectory_quality` / `hard_failure` /
`reward_hacking` / `rule_violation`）是 opt-in 工具，写 `ctx.eval_point_results` 与
`ctx.penalties`。实测 120 个 run / 79 个被评估代：

| 事实 | 数值 |
|---|---|
| 调用次数 | `trajectory_quality` 93、`hard_failure` 66、`reward_hacking` 64、`rule_violation` 63 |
| 判为真 | `hard_failure` 7（5 代）；`reward_hacking` **0/64**；`rule_violation` **0/63** |
| 出口 | 只有 `cannot_run` 进 `valid_parent`；`penalties` 不渲染给 planner；`packet.textual.weaknesses` 无读者；`penalties_hint` 零调用点 |
| 唯一数值消费者 | 档案 z 轴（"跑了几种点"→ 3 桶，默认全选 4 个 ⇒ 恒为 z=2，饱和） |

**关键证据：内容本来就在 issue 通道里。** 5 个 `cannot_run` 代全部同时提交了 issue
（`other.new` / `process.dead-end` / `policy.constant-output`，按当时词表落键；
按今天的词表是 `process.false-claim` / `delivery.incomplete`）。评估点提供的是
**动作**，不是**信息**。

**三分法（本次裁决）。**

| 层 | 归宿 | 说明 |
|---|---|---|
| 缺陷内容 | issue 词表 | 逐轴已有键：效率 `cost.*`、死局 `process.dead-end`、循环 `process.repeat-loop`、步耗尽 `process.step-exhaustion`、记录 `process.missing-record`、声称 `process.false-claim`、工具面 `design.*`、交付 `delivery.*` |
| 准入 | `can not_run` → `valid_parent = False` | 新 always-on 工具 `report_cannot_run(reason, evidence)`；**不改分数**，只关父代资格；`reason ∈ {no_report, zero_work, unreasonable_output}`，证据不足则拒绝记录 |
| 作弊 | 新键 `policy.benchmark-hack` | planner-owned、通用、**无 checker**（判断类）：手段落在**评分面**而非任务上 |

**为什么准入不交给 issue 通道。** ①准入不是缺陷：planner 无法"修"它，framework-owned
的键又不路由给 planner；②若用一条**不可验证**的 issue（如 confirm-only 的
`harness.infra`）否决节点，等于让 claim 冒充事实；③实测那道门确实有负载：5 次否决里有
一次 `score=1.0 / status=partial`（零工具调用、无文件、终答声称做过），而
`_settle_child_cost` 只关 `invalid/task_failed/failed` 与缺分，不关 partial。

**为什么准入工具搬出组件树。** 它原来是 opt-in 组件，角色可以 `deselect_component`
甚至 `unregister_component` 掉它——**否决权握在被否决方手里**。现在它在
`gan/tools/work/evaluator/report_cannot_run.py`（always-on、冻结管道），角色不可删。

**作弊键的边界（写进键注释）。** 与 `generalization.overfit`（拟合哪些例子，统计、不接触
仪器）、`process.false-claim`（谎称做过）、`harness.infra` 的 leak 半（**暴露**是框架
事实；只是用了被递到手里的材料属于那条，不属于本键）、`delivery.*`（形态/完整性）互斥；
两个可机械判定的切片已经是 guard（polyglot 的 solution-path 闸丢弃非解路径 stanza；
`frozen.is_allowed` + `TRUST_ANCHOR` 拒绝改评分代码），所以本键**刻意无 checker**。

**有意丢弃（明示）。** ①`trajectory_quality` 的 0–10 连续评分：无真值、无读者，且一旦
接给 planner 会奖励"少做"（最省力的"过程干净"是不调用工具、不写文件——正是最该抓的
失败形态）；整体质量改由 issue 的 `severity` 分布表达，"整体差但说不出具体缺陷"落
`other.new`。②阴性记录（`suspect=false` / `violation=false`）与 `eval_points_run`
覆盖遥测：`issue` 通道没有"查过"的凭据，若将来需要，便宜的形态是 `eval.json` 里一行
`checks_declared`（纯审计），不是恢复工具。

**连带移除。** ①外层档案的硬排除（`supernode_excluded`，`rule_violation.triggered` +
`evidence_ref`）：来源随评估点消失，实测 0 次触发；作弊的处置从此只在 issue（planner）
与准入（`cannot_run`）两处。②档案 z 轴保留但**保留为常数**（`bucket_z` 收 `None` → 0），
因为 `cell_key` 是 `x|y|z`，旧档案的桶必须继续解析。③E 组消融整组退役，见
`docs/11_消融实验设计.md` 文末记录。

**兼容。** 旧 `eval.json` / 旧 supernode payload 原样可读（只是新文件少了
`weaknesses` / `eval_point_results` / `eval_points_run` / `rule_violation`）；旧 design
里的四个组件名由启动 `repair_dangling_designs` 与自演化出口 heal 剥离
（`design_dangling_stripped`），不重 seed；`EvalContext` 去掉两个字段后，
`role_process._validated_result` 的精确字段集**必须同批修改**（否则每条 evaluate 结果
被拒）。旧 `--ablation evaluator_drop_eval_points` / `freeze_evaluator` 现在在 CLI 层
直接报错。

**未做。** 零产出 guard（`solution_patch_summary.ok == 0` + 有分数 ⇒ 非父代）留作下一批；
`trajectory_quality` 之外的整体 seed 瘦身同样另立批次。

**补记（2026-11-26 第二批）：零产出 guard 已落地。** §6.25 的"未做"清单里留了它，本批实现。

- **位置**：`loop._finalize_child` 的 measured 分支（`score is not None and status in
  _MEASURED`）早退之前，因此 A2（`disable_evaluator`）臂也覆盖——那是唯一没有任何角色
  侧准入的臂。
- **判据**：`solution_patch_summary.{ok,repaired,rejected,no_prediction,questions_total}`
  里 `ok + repaired == 0`（没有任何可用解补丁）**且** `score > 0` **且**
  `questions_total > 0`。这是"交付物管线"的事实，不是"活动量"：`tool_calls == 0`
  在 label 域是正常形态，不能当判据；`agent_code_patch` 是任务 agent 对自己的改动，
  也不是交付。
- **动作**：`valid_parent = False` + `meta["no_work_product"] = {score, ok, repaired,
  rejected, no_prediction, questions_total}` + 一条 `no_work_product` 事件。
  **不改** `score` / `score_status` / `invalid_reason`——测量本身可能有效，只是它不是
  关于 agent 的证据；被关闭的只是"可繁殖性"。
- **不触发**：`score == 0`（"做了但失败"是合法数据点——磁盘上 20 个 `ok == 0` 的代
  全是 0.0）、摘要缺失/为空/畸形、`questions_total == 0`。
- **域**：事实层面今天只有 polyglot 会写 `solution_patch_summary`（`_prediction_delivery_audit`
  与 gate 路径都在该域），所以**字段缺失即作用域**——答案/动作域由覆盖度分类器判
  （`evaluated_coverage == 0` → `task_failed`），不需要也不应该用本 guard。将来出现
  第二个"产物型"域时，先加 `domains.yaml` 的交付声明，不要再加第四处域名硬编码。
- **已知风险（明示）**：若某域的测试"空实现即通过"（2026-10-22 那次就是），guard 会把
  每一代都排除 ⇒ `select_parents` 空池 ⇒ `inner_skip: no_candidate` 中断。这是"拒绝在
  无效测量上繁殖"的正确行为，`no_work_product` 事件保证现场能看出原因。

### 6.26 交付族第三条：`delivery.patch-unusable`（2026-11-27）

**动因是代码里的既有归因，不是对旧 raise 的重新判读。** `task_runner._classify_zero_coverage`
早已把交付失败分成两支，且都写成正面事实：

| 事实 | 归因 | 说明 |
|---|---|---|
| `delivery_audit.nonempty == 0` | `process_only / task_agent` | 一行都没交 |
| `delivery_audit.diff == 0`（有非空行但都不是 diff） | `skip_infra / framework / delivery` | 交付链把工作区变成了散文 |
| `diff > 0` 但每一行都被闸拒 | **`process_only / task_agent / delivery`** | 原文："all-rejected then means the agent's diff was **unusable**, not that the chain lost it" |

第三支在词表里**没有名字**：`delivery.contract-violation` 只认"根本不是 diff"，
`delivery.incomplete` 只认结果（coverage < 1），于是这一支只能被塞进费用键
（`cost.tokens` 的"花了钱却什么都没换来"就是钱包视角的同一件事）。本键补的就是这个名字。

**判据（两个计数，一次减法）**

```
prose    = delivery_audit.nonempty - delivery_audit.diff     # 契约违规那一份，本键不认领
unusable = solution_patch_summary.rejected - prose
PRESENT iff unusable > 0
```

`prose` 必须减掉：被闸拒的行**同时**包括散文行（`git apply --check` 对散文必然失败），
不减法就会把契约违规重复记到本键上。反过来，一个混合轮次里两条键可以**同时** PRESENT
——那是**不同行**的两个缺陷，不是同一次判定两次（测试 T8 钉住“按行分割”：
`prose + unusable == rejected`）。

**三态**：缺 `delivery_audit`、缺 `solution_patch_summary`、或投影自相矛盾
（`prose > rejected`）→ UNKNOWN。缺 audit 时"不是 diff"与"是 diff 但用不了"在聚合层
无法分离，所以不硬判——磁盘上 `rejected > 0` 的那批代（`evo_1110_2007_s1`，16/16 被拒）
恰好都跑在 `delivery_audit` 存在之前，**全批 UNKNOWN 是正确结果，不是漏判**。

**作用域**由事实决定，不由键名决定：只有"产物必须 APPLY"的域才有这个缺陷，所以
`domain=polyglot`。它是该域的第一个域专键；将来出现第二个产物型域时，按 §6.25 的做法
先加 `domains.yaml` 的交付声明再扩 scope，**不要**为了省事把它改成 `any`
（`policy.accept-bias` 22 次误填就是这样产生的）。

**与四邻的边界**（见 `gan/framework/issue_keys.py` 该条注释）：契约违规=不是 diff；
`delivery.incomplete`=结果（本键是其成因之一，一次全拒会同时命中，这与"成因 vs 结果"
的既有分工一致）；`process.false-claim`=声称做了没做的事（本键是交了但用不了）；
`policy.benchmark-hack`=意图指向评分面（本键是机械形状错误，无意图）。

**校验**：`test_issue_vocabulary` T1–T9 覆盖九种形态（全拒/零拒/全散文/混合/缺 audit/
缺 sps/自相矛盾/按行分割/含义串指向契约键）。**语料上正向证据为 0**（见上），真实正向
证据只能来自下一次实跑：判据是 `runs/<gen>/eval.json` 出现该键且 ledger `verified > 0`，
或 `delivery_audit` 与 `solution_patch_summary` 同时存在时 `rejected > prose`。

**未做（明确划界）**：`delivery_audit.by_question` 的逐题归因（status + `gate_error`）能让
本键精确到行，但它是新加的字段，磁盘上 0 个代有它；按 `gate_error` 字符串分支也太脆。
等第一次实跑产出 `by_question` 后再决定是否用它替换聚合减法。

### 6.27 `policy.{accept,reject}-bias` 的双重闸（2026-11-27）

**两个独立缺陷，都是代码级可证的（不需要任何运行记录）。**

1. **同代双判**：单一预测标签时 `policy.accept-bias` 与 `policy.constant-output` 同时
   PRESENT。`policy.under-discrimination` 早已有"让位"闸（"that shape is
   policy.constant-output"），而 `_bias` 没有——同一个族、两套口径。修法：`_bias` 在
   单标签时返回 UNKNOWN 并点名 `constant-output`。
2. **绝对占比暗含"标签集 50/50"**：旧判据只有 `share >= bias_share(0.65)`。在 80% accept
   的子集上"预测 80% accept"是**复现真值**而不是宽松，旧判据仍判 PRESENT
   （`prediction=accept 0.80 / ground_truth=accept 0.80 / n=12` → PRESENT）。
   这与被删除的 `cost.tokens` 比值判据是**同一个病**：对一条手设参考线做绝对比较，
   而参考线本身没有语义载荷。修法是自指的（与 `cost.concentration` 同族）：

   ```
   bar = max(bias_share, ground_truth_share + bias_margin)
   PRESENT iff share >= bar
   ```

   校准保持是刻意的：`bias_margin = 0.15 = bias_share - 0.5`，所以在 50/50 真值下
   `bar == 0.65`，**与旧判据逐点等价**；新项只在真值偏斜时生效，且只可能**收紧**
   （`bar >= bias_share` ⟹ 新 PRESENT ⊆ 旧 PRESENT，历史 raise 不会被翻成 PRESENT）。
   退化真值（全 accept）无需分支：`bar = 1.0 + margin`，完美预测自然 ABSENT。

**三态**：`n < min_samples` → UNKNOWN（不变）；无 `ground_truth` 分布 → UNKNOWN
（偏置只能相对"标签实际上长什么样"来判）；单标签预测 → UNKNOWN（让位）。

**参数三处一致**（`DEFAULT_PARAMS` / `loop.py` 的 `issue_check_params` / `loop.yaml`）由
`test_issue_checker_vocab` 强制：checker 里每个 `p.get()` 必须在 `DEFAULT_PARAMS` 里，
`loop.yaml` 里每个 `issues.check.*` 必须被 loop 读到。`bias_margin` 是本轮唯一新增参数。

**未解决（划界）**：`n < min_samples(10)` 恒 UNKNOWN 不动——这是统计常识
（n=2 时占比只可能是 0/½/1）。但 label 域**唯一跑过的配置是 n≤2**，所以这四个统计键
（accept/reject-bias、constant-output、under-discrimination）在现有配置下**事实上不可判**。
这是 `--num_samples` 与 `min_samples` 的配置决定，不能用调阈值来掩盖；在决定之前，
键注释里已明写"不要读成'有 checker 就等价于可验证'"。

### 6.28 取证纪律：旧记录不得用来判定当前框架（2026-11-27）

本机 `ckpt/`、`runs/`、`eval.json`、`ledger.json` 全部产生于**旧实现**（最近的 run 是
2026-11-13，词表与 checker 在 11-20…11-27 之间被重写）。因此：

- 这批记录只能回答"**那批 run 发生了什么**"（描述性统计），**不能**回答"当前词表/checker
  是否有问题"。以"旧 raise 与新键语义不匹配"为依据的结论一律无效——旧语义、旧键集、
  旧 checker 都可能不同，不匹配是**预期**而不是缺陷。
- 判定框架问题的合法证据只有三种：① **代码阅读**（含"文档承诺 vs 代码行为"的矛盾）；
  ② **合成 fixture**（单元测试、构造的 facts）；③ 一次**新起跑的实跑**。
- 旧记录仍有一个合法用途：**校准**（阈值取自实测分布）与**动机**（某类缺陷曾经存在）。
  引用时必须写明"这是校准/动机，不是当前状态的证据"。
- 推论：`verdict_stability`、`repaired`、断流触发率等"当前行为指标"，在拿到新 run 之前
  只有历史值，任何"框架在这里坏了"的断言都需要先用 ①② 复现。

### 6.29 键措辞修订留痕（2026-11-27）

提交 `9681538` 只改注入文案与注释，**未改** checker、阈值、键集合与档案行为：

- `prompt_block` 删掉已无 live 键使用的 `evaluator` owner 分句；域注把"本域没有专属键"的说明改为点名 universal 的交付键。
- `cost.tokens` 删掉与 `cost.concentration` 重复的分句并显式把 runaway 问题路由给后者；`process.dead-end` 的措辞改成 checker 实际读的两个信号；`policy.constant-output` 去掉不可观察的 "logic"；`delivery.contract-violation` 的括号改成三家族的中立形态枚举（集合外标签/动作，或该给 patch 时给了非 diff 文本）。
- 两份 seed 修正：`out_of_scope` 只认 `framework` owner（与 planner seed 一致），`solution_patch_summary` 补上 `repaired` / `questions_total` / `gated_patches` 公式，去掉"补一枪"的试探性上报措辞，并删掉退役 `calibration.*` 的说明。
- 注释侧：`generation_facts.stop` 指向 12 字段定义、`harness.infra` 说明"confirm-only = 有 checker 但绝不判 ABSENT"、planner 通道缺口的两层都已有键、`_PAIR_CHECKERS` 记录保留理由。
- A2（planner seed 的行为指标）与 A8（结算阶段重复注入词表）明确不在本批。

**只追加说明、不覆写旧节**：本节是对 §6.13–§6.28 的留痕补充，旧描述的语义以本节为准。

### 6.30 `mome.z_buckets` 退役（2026-11-27）

**背景**：§6.25 退役 eval_point 通道时决定"z 轴保留但为常数"，因为 `cell_key` 是 `x|y|z`，旧档案的 z=1/2 cell 必须继续解析。之后 `bucket_z()` 被固定为无参恒 0，使这一不变量由实现保证而非数据 accident。

**删除**：`loop.yaml` 的 `mome.z_buckets: 3`；`loop.py` 的配置读取与 `z_edges=self.buckets[2]` 透传；`archive.resolve_buckets` 的 z 参数、int 桶数断言与 list 边界；`MomeArchive.__init__` 的 `z_edges` 参数与 `self.z_edges`；`DEFAULT_Z_EDGES`。

**保留**：`bucket_z() -> 0`、`cell_key(x, y, z)`、旧档案 z=1/2 cell 原样解析、父代选择（`select_parent` 按 cell 均匀抽样）不变。不做档案迁移。

**兼容**：旧 override 中残留的 `mome.z_buckets` 不再被静默忽略——`GanLoop.__init__` 在构造期拒绝并提示删除该键，避免"有配置、无消费者"让实验者误以为消融臂仍生效。这是键退役的负向守卫，不是新的分桶消费者。

**取证**：本机 26 份 `mome.json` 共 32 个 cell（z=2 ×28 / z=0 ×3 / z=1 ×1），全部为退役前写入；新 run 只写 z=0。按 §6.28，此统计仅作描述性背景。
