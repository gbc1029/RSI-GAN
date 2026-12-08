# 平台可观测性修复 0–3

实施日期：2026-12-02。本轮只做离线回归，不运行模型实验。

目标是使角色能够知道执行约束、检查机制是否留下观测证据，并借鉴已完成的兄弟分支尝试。没有改成“一集一个进程”，没有给 task agent 注入 stall_count 或人工 loop-breaker；新增反馈不直接进入 fitness、选父或 challenge 奖励门槛。

## 0. 终止事实和预算耗尽

代码依据：`domains/balrog/evaluator.py::_play_episode` 每一步接收 `terminated` 和 `truncated`，此前只保留两者的 OR。环境自己在 cap 截断时，被标记为 env_done；`episode_step_exhaustion` 又把 env_done 视为非缺陷，造成漏判。

实现：

- `domains/balrog/termination.py::termination_facts` 保留两个原始信号、harness/env 两个 cap，以及 `termination_version: 2`、`budget_exhausted`。
- `stop_reason` 区分 env_truncated、env_done、step_cap、loop_stop；原有 env_done 布尔字段仍表示环境结束，兼容已有读取端。
- 环境截断且达到已知 cap，或 harness 自己达到 cap，才记预算耗尽；低于已知 cap 的环境截断不自动等于超时。
- `domains/balrog/utils.py` 原样投影字段。报告聚合和 challenge 共用 `domains/balrog/challenge_adjudication.py::episode_step_exhaustion`，不再维护两份判据。
- 缺陷要求预算耗尽且 progression < 1。最后一步成功，包括 terminated 与 truncated 同时为 true，均不算缺陷；aborted 返回不可判定。
- 旧 env_done 没有原始信号：未成功且达到 cap（或缺少 cap 信息）返回 None，不能当作“已消除缺陷”。不篡改历史数据，也不自动重判旧 challenge。旧记录无 stop_reason 时保留既有 steps/cap 回退。

影响：新实验中 step-exhaustion 类的真实判定会改变，这是修复漏判的预期结果。新旧结果不能直接按同一口径合并。报告中的耗尽比例分母只包括可判定且非 aborted 的 episode。

## 1. 框架执行契约

代码依据：`domains/harness.py::_SandboxedBalrogAgent.forward` 每步调用 sandbox；`domains/task_worker.py` 子进程调用一次 task forward。角色源代码权限由 `gan/framework/frozen.py` 控制；不可要求角色自行读取这些平台实现。

实现：

- `gan/framework/execution_contract.py` 生成版本化、带 hash 的平台事实：task 子进程单位、forward 调用次数、状态不跨进程存活、timeout 单位和配置值、history 可变化等。内容说明平台事实，不提供解题策略。
- `GanLoop._install_platform_feedback` 使用当前 task runner 的 domain 配置；经公共 seat 安装路径覆盖 plan、evaluate、自改进和固定根评估的 planner。
- `gan/roles/base_role.py::run` 在冻结的公共会话入口添加契约，不依赖可进化的 seed 或角色 prompt。`get_config(key="execution_contract")` 可读取快照；该名称在 schema 中保留，不能声明成动态设计键。
- `gan/framework/role_process.py` 的生产者和接收者共同传递契约及反馈，协议版本升至 3；不兼容的 worker 明确拒绝，不静默丢字段。
- `platform_feedback_installed` 事件记录契约 hash 和本次传入的历史尝试编号。具体内容也进入角色会话输入归档。

## 2. 有限的机制观测

代码依据：任务归档由 `gan/framework/trajectory.py::collect` 汇集，路径为 `trajectory/outer_<O>/<genid>/task.jsonl`；`kind: input` 的 text 是任务会话记录的输入指令。

实现：

- `gan/framework/mechanism_audit.py` 读取 task 节点实际 commit 中的 task_agent.py，而非当前工作区文件；兼容拆分仓库的 task root。无可用 commit 或读取失败时显式报告 unavailable。
- 首版候选限于 Python 字符串常量中可识别的大写提示前缀，例如 STALL WARNING、FAILED INTERACT。最多 24 项，记录遗漏数量。扫描当前已提交实现，**不是**把所有候选都归因于本轮新增补丁。
- 只扫描任务归档的 input/text，不扫描 planner/evaluator 讨论、代码 diff、checkpoint、tool_call/output。保存匹配记录数量、行号、source hash、commit、覆盖情况及 trigger_opportunities=unknown。
- 无匹配时标记 mechanism_unobserved，含义仅为“扫描的输入中没有出现”。effectiveness 始终为 not_assessed；不自动判无效，不加罚分，不改 reward。
- input 记录可能在 CM 渲染之前，因此不能证明最终模型消息的送达；匹配也不能证明由哪个分支产生。count_matches 仅表示输入记录数与非 aborted episode 的 steps 总数一致，不是完整性证明。
- 产物：`runs/<genid>/mechanism_observations.json` 和 mechanism_observation 事件。写入失败有独立事件，不作废任务节点。
- 当前候选的报告只在 evaluator reveal 阶段注入，blind 阶段不注入；下一轮 planner 和角色自改进通过历史尝试摘要读取。候选没有 benchmark 时没有 reveal，仍可保留离线报告和后续反馈。

尚不覆盖：任意无标记算法、全组件树的机制分析、自动推断触发机会、最终模型请求逐字节证明。不能用此报告的“未出现”来替代这些验证。

## 3. 跨兄弟尝试记录

代码依据：旧 issue ledger 的 carried_over 故意只携带开放 issue_key，不携带旧处方；原父节点反馈不能覆盖其他兄弟尝试。因此另建参考记忆，不改变旧账本的 truth/status reducer。

实现：

- `gan/framework/attempt_ledger.py` 写入 `ckpt/issues/attempts.json`，使用既有 WriterToken 和原子替换。按 genid 幂等更新，resume 不重复累加；损坏账本不被空白账本静默覆盖。
- task 运行并归档后就写 task_run_complete；evaluator 返回后更新 evaluated，失败则更新 evaluator_failed。无需等 outer 结束；有 task 节点的空改动、被拒绝补丁也能记录。尚未形成 task 节点的 planner/基础设施失败仍由原 invalid/event/receipt 通道记录，不伪造“方案试验失败”。
- 关联父问题的 issue_key，记录父/子 commit、改动摘要、实现 hash、上下文 hash、模型/样本上下文、基础设施状态和证据路径。历史诊断放在 evaluator_claims，planner 自述放在 planner_claims，机制观测另列。
- 同一 issue_key 不代表同一具体根因；实现 hash/context hash 供比较，不据此自动阻止重试。记录是参考，不是黑名单，也不是当前节点继承的事实。
- 下一轮 planner 优先读取与父问题匹配的记录；没有父问题则读取近期记录。自改进读取近期记录。最多 6 条，总 JSON 不超过 8000 字符；磁盘保留完整的有界单条证据，prompt 再缩短摘要。
- 固定根评估 planner 不读取运行历史；evaluate blind 不读取兄弟记录。C2/C3/C4 文字/差异反馈消融以及 D 的 current 可见性模式禁止注入尝试记忆，避免通过新通道补回被消融的信息。
- evaluator 自改进仅接收自己的判断和观测事实，剔除 planner 自述、提议 diff 及 plan 证据链接，保留原有 P→E 论述隔离。

## 配置与验证

`gan/framework/loop.yaml` 新增三个冻结配置开关，均默认 true：

```yaml
observability:
  execution_contract: true
  mechanism_audit: true
  attempt_memory: true
```

之后重新开展 A0/A1/A2 时应使用相同框架版本和配置；新增观测会改变角色输入，应与历史实验区分，不将升级当作延长旧实验。

本地验证入口（按仓库约定保存在 gitignored 的 scripts/local）：

- `test_platform_observability.py`：执行生产 `_play_episode` 方法与报告器、checker 的链路（替代环境，不导入 Gym）；测试原始终止字段、最后一步成功、早期截断、旧日志歧义；验证标记来源过滤、缺日志状态、冻结会话入口、契约查询/上下文复位、真实 JSON 子进程传输、blind/reveal 分离、兄弟记录/幂等/消融边界。
- `test_step_exhaustion.py`：已将旧的“env_done 未成功必为 False”断言更新为不可判定。
- `test_blind_view.py`、`test_eval_reporting.py`、`test_challenge_val_feedback.py`、`test_challenge_ledger.py`、`test_b1_cross_process.py`：通过。
- `test_challenge_flow.py` 缺少 gym；`test_transient_retry_wiring.py` 缺少 litellm。未以 mock 冒充这两项完整回归通过。
- AGENTS.md 指定的 `run_tool_regression.py` 不在当前工作区，无法执行。真实 Linux bwrap/sudo 三角色完整流程仍未运行；本轮没有 LLM 请求。

另修复 `loop.py::_record_session_cost` 签名中原有多余字符 a；该字符导致模块无法解析，与机制改造无关。

## 2026-12-03：第二类观测——配置生效审计

第一版字符串观测保留，新增与它独立的配置通道。即使没有 git commit、没有大写标记、源码解析失败，配置审计仍执行。入口仍是 `GanLoop._audit_task_mechanisms`，复用 `observability.mechanism_audit` 开关；没有引入新的奖励或淘汰条件。

### 证据来源与口径

1. `DomainTaskRunner.__call__` 在 healing、域预算覆盖和限幅之前深拷贝 `config_requested`，避免 planner 的原始请求被原地修改后无法恢复。实际配置从本次 `design_path` 读取；与选中父节点的设计比较，而不是与上一个执行的兄弟比较。
2. `agent/llm_withtools.py::chat_with_agent` 在工具加载完成、首次调用模型之前记录 `runtime_config`，包含本次 chat 的 `max_total_tokens`、`max_tool_calls` 和 `loaded_tools`。这是消费端参数证据，不是最终模型消息或模型遵守规则的证明。没有新增模型调用。
3. token 预算继续使用原有 `token_budget_stop` 记录；工具次数停止处新增 `tool_budget_stop`。二者只是记录既有分支，软停止行为不变。没有停止记录只表示未观测到触发，不能说明预算未生效。
4. `_play_episode` 在每步调用 task forward 前记录 history 的缓存条数和实际渲染字符数，并保存实际窗口配置。`history_observation` 原样投影到 `report.episodes[]`。这能区分“缓存深度相同、渲染长度不同”，不把 `history_used` 当成字符截断证据。沿用旧渲染语义：截断后添加的提示后缀可能使总字符数超过配置 cap，没有顺带改变任务输入。

`gan/framework/config_audit.py` 分别报告 adoption、runtime 和 effectiveness：

| 类型 | 配置落实依据 | 运行观测依据 |
|---|---|---|
| prompt | 请求与持久化内容的 hash/长度；相对父版本是否改变 | 完整持久化 prompt 是否出现在归档 input/text；给出数量及行号，不把 prompt 原文转发给 evaluator |
| 工具 | 请求/持久化选择是否一致；组装结果 | 消费端 loaded_tools、原有加载快照/失败原因、tool_call 记录；加载但未调用是可用性证据，不是失败 |
| cost | 原始请求、框架有效值、限幅记录和域预算覆盖记录 | 两个预算键匹配 runtime_config 的消费端值，并关联预算停止记录；其他 cost 键没有适配消费端证据时为 unknown |
| history | 实际 harness 窗口配置；明确其来自框架域配置 | 每步实际渲染长度、非空步数、观测覆盖；设计里新增同名键不能配置 harness，自定义源码消费者不在此适配器证明范围 |

新旧记录都允许缺证据：历史数据没有 config_requested 或 runtime_config 时标为 unknown，不补造“已生效”。修复输出的额外 chat 可能采用不同预算，归为 observed_mixed，不自动判断主任务配置失效。尚未适配的设计键列在 unmapped_design_keys，不默认为有效或无效。实际 token 消耗、cost_ratio、分数是否变化不作为配置生效判据。

### 产物与反馈边界

- 完整报告：`runs/<genid>/config_observations.json`，保留证据路径、状态、计数和少量行号。
- 有界摘要：进入 `mechanism_observations.json.config_observations`；优先显示相对父版本有改动的项，最多 12 项，显式记录省略数量。
- 复用原有 reveal、下一轮 planner、两角色自改进及尝试账本通道；不注入当前 evaluator blind。配置摘要不含原始 prompt 或 planner 理由。原有 C/D 消融、固定根评估隔离保持有效。
- `mechanism_observation` 事件分别记录配置检查数量/覆盖；旧顶层 status 仍描述字符串/源码通道，不代表配置通道不可用。
- 历史实验文件未修改；新运行自动产生新证据。没有新增题库、挑战重采样或训练预算。

### 本地验证

`scripts/local/test_config_observations.py` 新增 5 项测试：真实限幅函数与请求快照；缺日志/混合修复预算/加载失败；生产 chat 循环在替代模型下输出消费端值并触发既有软停止；生产 episode 循环证明同缓存深度不同渲染长度；无源码情况下配置通道独立工作并进入跨兄弟记忆。替代模型只返回本地固定数据，没有网络请求。

上述 5 项与原有 `test_platform_observability.py` 的 9 项通过。其余验证限制仍同前：规定的总工具回归脚本在此工作区缺失，真实 Linux 沙箱完整流程未运行。
