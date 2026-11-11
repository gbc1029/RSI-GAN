# 20. Workspace 清理、评估准入/计分拆分、工具参数别名

日期：2026-11-11
状态：已实现（1/2/3）；3.A 明确延后，未实现。
范围：本文件是新开的第 20 号文档，不修改既有文档正文。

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
