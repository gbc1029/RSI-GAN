# 15 polyglot 全域化:改动、验证与发现记录(2026-10-26)

> 范围:polyglot 域从"钉池 2/5 题"扩展到"全池 225 题/6 语言 + 每代 seeded 抽样"的完整工作记录
> ——设计、两笔提交、离线与 docker 验证、实测/扫描发现的问题(全部带工件证据)、剩余待办。
> 证据工件:冒烟 run `/opt/rsi-gan/runs/polyglot/smoke_1022_222630`、stage0 工件 `/root/rsi_stage0_outputs/`。

## 0. 摘要

- **两笔提交**:`a84d4f4`(全池候选 + seeded 每代抽样)、`e2bec09`(域泛化池 fail-fast + 共享超时公式 + 逐域 token 预算)。
- **评测语义三角在 go 侧闭环**(阶段 0,docker 实测):骨架必败 / 真解法过 / 空补丁短路。
- **冒烟 run 的"骨架过测"疑点被证伪**(gen0 双 resolved 合法);真正暴露的是**评估器叙事错误**、
  **`eval_on_root_failed` ×3**(outer-supernode 线)与 **empty-stash 脆弱点**。
- **待测试项(非阻塞)**:5 个非 go 语言 `TEST_COMMANDS` 的判别力从未实测,resolution 是纯 exit code,
  cpp 链结构上最可疑。
- 逐题镜像预构建完成(225 个,逐语言 39/30/26/47/49/34,与 metadata 完全一致);实际存储增量 ~19GB。

## 1. 背景与原始问题

冒烟 run `smoke_1022_222630` 暴露:`--num_samples 5` 但钉池(`eval_task_list` 当时仅 2 条)把
questions.csv 截断为 2 行 → 分母塌缩(resolved/2 冒充 resolved_rate,packet coverage=0.4,
score_status=partial)。逐题排查确认:**child 实际每代只答 2 题**(轨迹每代仅 2 个输入行;
predictions.csv 2 行;冻结代码树 `ckpt/code/.../domains.yaml` 钉池 2 条)。

更早的审计结论(本次全部处置):抽样机制缺失(种子通道不接 polyglot)、`stagedeval_*` 占位无消费者、
预算语义待重标、`+900` 公式两处手抄。

## 2. 落地的改动

### 2.1 `a84d4f4` — 全池候选 + seeded 每代抽样

| 改动 | 位置 | 语义 |
|---|---|---|
| 池双模式 | `domains.yaml` polyglot | `eval_task_list` 非空=钉池(单语言 smoke 用);**空/缺失=全池 225 题** |
| 共享抽题策略 | `task_execution.select_seeded_positions` | 锚题优先、封顶一半预算、无放回;CSV `select_samples` 与 polyglot `prepare_polyglot_questions` 委托同一函数,两模式不可漂移 |
| per-gen 种子接线 | `task_runner` polyglot 分支 | `derive_sample_seed(base_seed, genid)`,与 CSV 分支逐行对称;`task_harness_done` 增加 `sample_mode/sample_seed/sampled_ids/anchor_ids` |
| polyglot 锚题 | `ensure_sampling_seed` | 从 metadata 全池抽(原先显式排除);种子文件幂等不变 |
| ids-only 池计数 | `gan_utils.load_instance_ids` | 启动检查/锚题抽签不碰 starter 文件 |
| fail-fast | `polyglot_pool_check` | 钉池不足(原有)+ **全池 num_samples>225**(新增),同类静默分母塌缩启动即拒 |

### 2.2 `e2bec09` — 域泛化 fail-fast + 共享超时 + 逐域预算

| 改动 | 位置 | 语义 |
|---|---|---|
| 池解析单一来源 | `task_execution.load_pool_ids` | polyglot=metadata / balrog=空 / 其余=dataset CSV;`ensure_sampling_seed` 与启动检查共用 |
| 域泛化 fail-fast | `task_runner.pool_check` | 全域启动拦截 `num_samples > 池`;不可读池 defer 到 prep 时报错 |
| **超时公式单一来源** | `task_execution.harness_total_timeout` | `harness_timeout_s` 优先,否则 `num_samples × question_timeout_s + 900`;driver broker 注册与 outer worker 每代等待**两个位点共用**(原两处手抄公式仅靠配置巧合一致) |
| 逐域 gen 预算 | `effective_token_budget_per_gen` | `domains.yaml token_budget_per_gen` 覆盖 `loop.yaml cost.token_budget_per_gen`;build_gan_loop 单点解析,显式下传 runner(钳制天花板)+ GanLoop(对账参考线,3 处渲染点) |
| 逐题预算注入 | `task_runner.apply_domain_token_budget` | `domains.yaml token_budget_per_question` → persist 前注入设计保留 cost 槽;优先级 **min(设计值, 域值)**(运营者治理);经既有 design→harness 提取链到达 child 软停;注入记录进 `cost_keys_applied.domain_budget_injected` |
| polyglot 数值 | `domains.yaml` | `token_budget_per_question: 300000` + `token_budget_per_gen: 1500000`(实测标定:每题中位 ~140k、极值 440k;gen=5×300k);其余域不写键=行为不变 |

### 2.3 预算机制核查结论(修正"无消费者"的说法)

`cost.token_budget_per_gen` 有两个消费者:①对账语句参考线(`cost_ledger.render_*`,原文标注
"reference only, not enforced");②保留键 ceiling(`cost_keys.clamp_cost_config`,经
harness 提取 → `TaskAgent.max_total_tokens` → `agent/llm_withtools` 软停,**实付口径,不回滚**)。
默认设计 cost 槽为空 ⇒ 钳制空转、软停休眠——本次注入键后链路激活。

## 3. 离线验证(全部通过)

| 套件 | 项数 | 覆盖 |
|---|---|---|
| `scripts/local/test_polyglot_sampling.py` | 52 | 池计数/确定性/锚题封顶/四池×模式组合/CSV 参照回归(verbatim 实现)/全部 fail-fast 路径 |
| `scripts/local/test_budget_timeout.py` | 27 | 共享超时公式(含 6900 冒烟值等价)/预算解析/注入 min 优先级/注入×钳制组合/域接线 |
| `run_tool_regression.py` | 7 套件 | AGENTS.md 要求(task_execution/loop 被触碰) |
| `test_frozen.py` | — | 冻结布局不变量 |

## 4. 阶段 0:评测语义三角(docker 实测,无 LLM)

`scripts/local/test_stage0_eval_sanity.py` → `/root/rsi_stage0_outputs/{empty,noop}/`。

| 用例 | 期望 | 实测 |
|---|---|---|
| 空补丁 | `empty_patch` 短路,不应用、不跑评测 | ✓ 两题一致(docker 日志无 "Running the eval") |
| no-op 补丁(骨架态) | 评测真实运行、测试必败 → `unresolved` | ✓ bottle-song `FAIL 0.004s`(运行时 panic);react `FAIL [build failed]`(骨架连编译不过:`undefined: reactor`) |
| 真解法(引用 gen0) | resolved | ✓(见 §5.1 证伪记录) |

**结论:go 侧"骨架过测"疑点关闭**,gen0 双 resolved 合法。附带确认:补丁路径必须练习相对
(`a/bottle_song.go`,以 metadata `repo` 字段为基准)。

## 5. 实测/扫描发现的问题(全部有工件证据)

### 5.1 评估器叙事错误(gen0)——评估器质量线

packet/eval.json 断言 "bottle_song.go was never written / scored on an unchanged skeleton",
但 docker 日志与 `model_patch` 显示**两题都包含完整实现且真实通过测试**。根因:评估器从轨迹里
截断的 write_file 调用推断结果,没有核对 Arch 2 的 prediction 通道(最终消息 diff 与工作区写入
是两条通道)。**影响**:planner 收到错误 issue("解法未落地"),误导进化方向。同类反向证据:
gen5 `predicted 1.0 vs actual 0.5`(高估)。盲评是设计使然,但这批数据说明 polyglot 域的
`predicted_score` 校准表(gan_scores_extract)有真实素材。

### 5.2 `eval_on_root_failed` ×3 —— 已定位为"冻结树早于修复"(2026-10-26 修正)

```
detail: "fixed-root evaluation failed (outer N): role broker denied launch: invalid role launch scope"
```
- 机制:fixed-root 评估(基线锚点)以 instance `outer_<N>_eval` 启动 role 会话;
  `role_broker.py:625` 的 `_INSTANCE_RE` 在**冒烟冻结的代码树**里是旧版
  `outer_(0|[1-9][0-9]{0,11})\Z`,不接受 `_eval` 后缀 → 三个 outer 全部启动失败。
- **时间线(决断性证据)**:冒烟 22:26:35 冻结;`1a0a5f8` 22:50:10 提交(24 分钟后)——
  正是该修复(正则加 `(_eval)?` + planner plan seat 放行)。task 层同源问题由远程
  `a8ce2dd` 修复(task_broker `_SCOPE_RE` 接受 `eval_outer<N>_s<M>`),已随 `d3afaba` 合入。
- **修正后的结论**:role/task 两层修复均已在本树上;原记录"合并后仍未修"有误。
- **遗留(2026-10-26 二次修正)**:①可观测性——合并树**并不缺事件**:on_error 管道存在
  (`eval_round_failed`),另有 `eval_round_empty/no_score`、`supernode_evaluated/degraded`
  (loop.py:1494-1562);此前"移除 on_error 静默"系 diff 方向误读;②两层修复从未被端到端
  验证(冒烟跑在修复之前)→ 阶段 3 开启 outer_select 顺带首验。
- 行动:阶段 3(或独立小验证)开启 outer_select 实测 fixed-root eval 一轮;若再失败,
  因无事件,需从 `n_valid`/`fitness_p`/`supernode_eval_degraded` 反推。

### 5.3 empty-stash 脆弱点 —— 假 error 类(方向无害)

`domains/polyglot/harness.py:220-229`:补丁不触碰 solution 组文件时,`git stash push` 空存 →
`stash pop` 空仓 exit 1 → `log_container_output(raise_error=True)` 抛异常 → 实例记 **`error`
而非进入评测得 `unresolved`**。stage0 v1 实测复现(日志链:`error: ... No such file or directory`
→ `No local changes to save` → `No stash entries found` → `Script failed with exit code 1`)。
不会假 resolved,但 child 输出只改非解法文件的 diff 时会污染 error 统计并丢失该题的评测记录。
修复选项(~10 行):pop 前判空容错。

> **已修复(2026-10-27,§11.4 D3,commit 4ac6481)**:pop 前以 push 输出判定
> `stash_created`,空 stash 跳过 pop、eval 在 pristine HEAD 照常进行;真 pop 冲突仍抛错。
> 2026-10-27 A6 task 首轮是该类假 error 的首次真实命中。

### 5.4 评估器自证预算线失真(已由本批修复)

gen5 issue i-9 原文:"gen 5 consumed 276,966 tokens (**138.5% of the 200k reference**)"。
与 §2.2 的逐域预算(1.5M)互相印证;修后此类 issue 应消失——可作回归观察点。

### 5.5 已修复的历史问题(备查)

分母塌缩(coverage 0.4/partial)→ 全池+fail-fast;`+900` 两处漂移 → 共享公式;
polyglot 不接种子通道 → 已接线;评估器 i-9 的预算线失真 → 逐域覆盖。

## 6. 待测试项:5 语言 TEST_COMMANDS 判别力(非阻塞,首跑前强烈建议)

resolution 是**纯退出码**(`harness.py:244-248`,无测试名解析/FAIL_TO_PASS),判别力完全取决于
`TEST_COMMANDS[language]` 命令链。go 已实测;其余 5 条链的测试调用部分**在本机零次执行**
(镜像构建只证明工具链安装部分工作)。

| 语言 | 命令链 | 风险 |
|---|---|---|
| cpp | set -e → mkdir build → cmake(`RUN_ALL_TESTS`)→ **make** | **最可疑**:链中无显式跑测试步骤;若 make 只编译不运行,任何可编译提交(含骨架)恒 resolved |
| javascript | 软链×2 → `sed 's/xtest(/test(/g' *.spec.js` → `npm run test` | glob 不匹配时 sed exit 1 → set -e 恒假;npm test script 缺失/`--passWithNoTests` 类配置 → 零测试 exit 0 恒真 |
| rust | `cargo test -- --include-ignored` | 零收集时 cargo exit 0(恒真路径);`#[ignore]` 交互未实测 |
| java | `gradle test --no-daemon --offline` | 骨架编译失败方向正确;F2 离线烘焙的 eval 时行为从未跑过;零测试源 BUILD SUCCESSFUL 恒真 |
| python | `pytest -rA --tb=long` | 风险最小(零收集 exit 5),未实测 |

**方法**:每语言 1 题 no-op 补丁 → 期望 `unresolved` **且 eval.md 含真实测试执行痕迹**
(FAIL/panic/编译错误,不能只看判定值)。镜像已预建,~10 分钟。
量化:单一语言(如 js 49/225)恒真时,5 题抽样单代被污染概率 ≈ 70%;全池评测该语言块全部假 resolved。

## 7. 镜像与运维状态

- **逐题预构建完成**:`pb.eval.x86_64.<task>` ×225(逐语言 39/30/26/47/49/34,与 metadata 一致)
  + `pb.env.x86_64.<hash>` ×6。首跑零构建等待、故障域干净。
- 存储:两层共享层使 225 题实际增量 ~19GB(docker images 总量 31.8→50.74GB,另有 build cache
  14.56GB,可回收 22.35GB)。**注意 docker daemon 在 Docker Desktop VM**(本 distro 无
  `/var/lib/docker`),磁盘监控对准宿主盘。
- 附带发现:不触碰 solution 文件的补丁经 `git clean -fd` 清理非解法文件(child 的
  `.gan_runtime/` hunk 被中性化)——预测卫生依赖 eval 侧清理,child 侧 diff 未过滤。

## 8. 实测计划状态(规划见会话记录;阶段 0 已完成)

| 阶段 | 内容 | 状态 |
|---|---|---|
| 0 | go 评测语义三角 | **✓ 完成**(§4) |
| 1 | 5 语言 env 构建(✓ 已由逐题预构建覆盖)+ **每语言 no-op sanity** | 剩 sanity(§6,~10 分钟) |
| 2 | taskchain 全池链路(真实 LLM,`--num_samples 5 --sample_seed 424242`) | 待执行(~20-30min,免构建) |
| 3 | 最小 GAN 冒烟(1 outer × 2 inner,`--set sampling.base_seed=424242`) | 待执行(预算注入链唯一验证路径) |

阶段 3 核验清单:`cost_keys_applied.domain_budget_injected`、设计快照
`cost.per_question_token_budget==300000`、两代 sampled_ids 锚题一致+随机部分不同、
对账语句 reference=1.5M、`token_budget_stop`(若击穿)、分母=5、以 `outer_done` 为准。
**前置决策(2026-10-26 更新)**:outer_select 机制已随 `d3afaba` 合入且 §5.2 两层修复均已
在树上(见 §5.2 修正)——阶段 3 建议**开启 outer_select 跑**,顺带完成 fixed-root eval 的
首次端到端验证;若失败,按 §5.2 遗留项从 `n_valid`/`fitness_p` 反推(无事件通道)。

## 9. 剩余待办(五分类)

**重要错误/漏洞**:无已确证项(原 P0"骨架过测"已证伪关闭;§5.2 两层修复已在树上,
遗留其可观测性回退与端到端验证,见 §5.2 修正)。

**不影响 polyglot 实验的小漏洞**:①`imo_proof_grading` 缺 `harness_timeout_s`,runner else
分支(CLI 默认)与 broker 公式两口径不一致(当前不经 runner,未暴露;修复选项:else 分支也走
`harness_total_timeout`);②empty-stash 假 error(§5.3)。

**不影响流程的冗余**:①`stagedeval_samples/frac` 占位键无消费者(功能接线属"其他");
②harness `_select_samples` 与 `select_seeded_positions` 双实现(run copy 无 `gan/` 的结构性
限制;副本无测试);③`run_gan_driver` 内两次 `resolve_domain`(`domain_config`/`domain_cfg`)。

**测试缺失**:①harness `_select_samples` 副本零测试;②`build_gan_loop` 预算解析下传链
(重构造);③`run_generation` 注入调用点+事件字段(需完整 runner);④driver broker-config
替换的装配路径;⑤注入→harness 提取→TaskAgent 软停端到端(需沙箱,阶段 3 人工核验)。

**其他**:①§6 五语言 sanity(待测试);②全池首跑后预算重校准(300k 基于单一钉对题;
其余域起步值未实测);③语言分层抽样;④staged eval 接线;⑤holdout 协议(docs/9 M8,
225 池训练/评测一体的唯一封顶手段);⑥`llm_client_timeout_s` 按域化(~15 行);
⑦逐题镜像磁盘清理策略(已预建则首跑不增长,长期仍需);⑧`harness_timeout_s` 键注释更新
(统一公式后对 parent-scored 域也生效);⑨工作区:`loop.yaml outer_select.enabled=true`
未提交、`proofgrader_repo/` 与 `docs/archive/AGENTS.md.bak-*` 未跟踪——待决策。

## 10. 关键行号速查

| 内容 | 位置 |
|---|---|
| resolution 判定(纯 exit code) | `domains/polyglot/harness.py:269-272`(2026-10-27 D3 修复后) |
| eval_only 补丁应用 | `domains/polyglot/harness.py:76-100` |
| 测试钉定序列(stash/reset/clean/判空pop) | `domains/polyglot/harness.py:228-252`(D3 容错在 230-242) |
| 空补丁短路 / 异常兜底 | `harness.py:214-215` / `:287-` |
| TEST_COMMANDS / test_cmd 来源 | `domains/polyglot/constants.py` / `test_spec.py:328` |
| role scope 拒绝点 | `gan/framework/role_broker.py:625` |
| 共享超时公式 | `gan/framework/task_execution.py` `harness_total_timeout` |
| 预算解析/注入 | `task_execution.effective_token_budget_per_gen` / `task_runner.apply_domain_token_budget` |
| 嵌套工具调用解包(D1) | `agent/llm_withtools.py` `check_for_tool_uses` |
| 补丁收集 `.gan_runtime` 排除(D2) | `utils/git_utils.py` `diff_versus_commit` |

## 11. 2026-10-27:A6 task 单轮测试(首次真实 LLM task 臂)与三缺陷修复

### 11.1 运行与链路级结论(全部验证通过)

- **运行**:`/opt/rsi-gan/runs/polyglot/a6_taskonly_20261027_123734`。消融
  `ablation.task_only_single_round=true`(A6,`loop._run_task_only_single_round`:
  gen0 seed 配置跑一次 task、归档、计分,完全跳过 planner/evaluator/进化);
  钉池 5 题 + `sampling.base_seed=424242`;模型 `gan.task = openai/glm-5.3-flash low`;
  全程约 2 分钟、10 次 LLM 调用。
- **链路验证**:`sample_mode=seeded`、`sampled_ids` 与钉池 5 题逐题相等;
  `cost_keys_applied.domain_budget_injected {domain_value: 300000, design_declared: null,
  effective: 300000}`、`per_question_max_tool_calls=40`;`harness_timeout_s=6900=5×1200+900`
  精确;docker 评测 3 题(resolved:rust__say / javascript__rectangles;unresolved:
  java__circular-buffer——**F2 离线 gradle 真实执行 14 tests / 1 failed**,退出码语义正确);
  `scores.jsonl score=0.4=2/5`,**分母=提交数 5,未塌缩**;`driver_done` 干净、exit 0。
- **`domains.polyglot_aider` 审查**:唯一消费者 `domains/polyglot/benchmark.py:169`
  (原 benchmark 的独立 aider CLI 的 typer 默认值,import 时仅做 YAML 查询);
  benchmark.py 不被任何被测路径 import,评测 eval.sh 为纯 exit code——
  GAN 主流程与本次测试**均零接触**。
- **任务面结果**:5 题提交、3 题完成评测、2 题(cpp__yacht/python__grade-school)
  处理失败 → 三缺陷叠加(11.2–11.4),轨迹证明 child 首轮就写出了正确题解。

### 11.2 D1 工具调用嵌套不被识别(agent 层,`agent/llm_withtools.py`)

- **证据**(task 轨迹):rust 首轮输出顶层 `<json>{"tool_name":...}` → 正常执行;
  cpp/python 把调用嵌成 `<json>{"response": {"tool_name": ...}}`。
- **机制**:`check_for_tool_uses` 见块无顶层 `tool_name` → 按既有注释判为"答案载荷"
  → 循环当作最终答案结束 → `_extract_prediction` 发现 `response` 是 dict 非字符串 →
  "response must be a non-blank string" → 烧掉唯一修复轮(禁用工具)→ 模型把题解
  当纯文本吐出 → **文件永不落盘**(Arch 2 预测物是工作区 diff,不是文本)。
- **修复**:块内 `response` 值为 `{tool_name, tool_input}` 形状时解包一层当作工具调用
  执行;字符串答案契约完全不变;嵌套非工具 dict 不误解包(离线用例 e/d 覆盖)。

### 11.3 D2 运行时工件泄漏进预测补丁(`utils/git_utils.py`)

- **证据**:两份废补丁全文 402 字节,唯一 hunk `+++ b/.gan_runtime/tools_load_report.json`
  (工具装载报告=框架运行时产物,不是 child 作业)。
- **机制**:`diff_versus_commit`(run_task_agent.py 调用)tracked 腿无路径排除,
  untracked 腿 `--exclude-standard` 只认 `.gitignore`,而 `.gitignore` 无 `.gan_runtime/`。
- **修复**:tracked 腿加 `:(exclude).gan_runtime` + `:(exclude).gan_runtime/**`;
  untracked 列表按前缀过滤。纯运行时工作 → 补丁为空 → 正确落 `empty_patch` 短路
  (`harness.py:214-215`,阶段0已验证语义)。
- 备注:`domains/polyglot/git_utils.py` 同名函数只服务原 benchmark 工具线,不动。
- **修正(2026-10-27 重跑取证)**:GAN 沙箱路径的 prediction 根本不经过 git——
  真实生产者是 `domains/task_worker.py` `_polyglot_workspace_patch`(bwrap 内
  `os.walk(cwd)` vs 启动文件的 **difflib** diff,`{"prediction"}` 经 result fd 返回;
  调用链:generic `domains/harness.py` `_run_sandboxed_agent` → `task_worker.py:506`)。
  首轮修复只覆盖了 DGM-H 原生路径(`run_task_agent`→`utils/git_utils`,不浪费但不在
  本路径上)。真实修复:`os.walk` 剪枝 `.gan_runtime` + 收集/并集双侧过滤(§11.6)。

### 11.4 D3 empty-stash 假 error(§5.3 预记项,首次真实命中,已闭环)

- **证据**:两份 `_docker.log` 同型:`stash push` → "No local changes to save"(未建仓)
  → `stash pop` → "No stash entries found."(exit 1)→ `log_container_output(raise_error=True)`
  抛出 → 整题 abort,**eval.sh 从未执行**。
- **机制/语义**:钉定序列的设计意图是 *apply 全补丁 → 只 stash solution 组(作业)→
  reset --hard(打回 test_commit,防篡改)→ pop 恢复作业*。补丁无 solution 改动时
  stash 必空;非 solution 改动本就被 reset --hard **故意丢弃**——正确行为是跳过 pop、
  在 pristine HEAD 照常 eval、如实记录 resolved/unresolved(与"空补丁记 empty_patch"
  是两个口径:前者补丁非空但无 solution 改动)。
- **修复**:`harness.py:228-252`——以 push 的 exit code + 输出判定 `stash_created`;
  空则打点跳过 pop;真 pop 冲突仍抛错(保留原硬失败语义)。

### 11.5 提交、合并与离线测试

- **提交** `4ac6481`(3 文件,+52/-3);**合并** `9ff8fd7` ← `origin/outer-supernode`
  3 新提交(ef82db8 停滞判据改锚点答对数/stagnation_patience=3/anchor_k=10;
  9baf4dc 拦截整段重写 prompt + anchor-only 固定题目评估;da58413 Merge;
  新增 `gan/framework/verdict.py` 719 行)。**零冲突**:双方对 `task_execution.py`
  的改动区域不相交(远端 ~945-1230,本地 `6386065` ~1916)。
- **离线测试(合并树上,全绿)**:新定向套件 `scripts/local/test_d123_fixes.py`
  **22/22**(D1 六项含真实 cpp/rust 载荷与反误解包用例;D2 六项含双腿排除、
  纯运行时工作→空补丁;D3 六项真实 git 语义);工具回归 **7/7 套件**;
  `test_frozen` ✓;`test_kinship` ✓;`test_polyglot_sampling` **52/52**;
  `test_budget_timeout` **27/27**。
- **测试脚本两教训**(与本轮修复无关,自伤类):①`git stash pop` 把改动**保留**
  在工作区,场景 A 结束后未归零导致场景 B 前提失效(恰反向验证 harness 语义);
  ②`sys.path` 需**三层** dirname 才到仓库根,写成两层得到 `<root>/scripts`。
- **远端语义备注**:`anchor_k` 2→10——`num_samples=5`(钉池)被 `//2` 钳制为 2,
  不受影响;全池 `--num_samples=10` 时 10 题全锚定(每代题目固定),
  阶段 3 前需确认这是否为预期。

### 11.6 重跑行为级闭环(2026-10-27,a6_taskonly_20261027_144023)

- **启动插曲**:合并远端引入新守卫 `driver.py:694-706`——`eval.anchor_k(30) > 
  --num_samples(5)` 启动即拒(fail-fast 按设计工作,零成本)。远端评估设计已改
  (docs/14 §5.5:固定锚点评估集 `eval.subset=_filtered_100_val` + `eval.anchor_k=30`,
  经 `eval_anchor_ids` 每 run 物化一次,写 `benchmark.val_mean`)。经确认以
  `--set eval.anchor_k=0` 重跑(0=不做固定锚点评估,yaml 合法值;A6 无评估/fitness,
  不涉及该机制)。**遗留决策点**:polyglot 没有 `_filtered_100_val` 子集,阶段 3 前
  需定义 polyglot 的 val 子集或对 polyglot 置空 `eval.subset`。
- **结果(全部通过)**:5/5 提交并完成评测(incomplete=[]、empty_patch=[]、error=0);
  resolved ×3(**cpp__yacht 首次 resolved**、javascript__rectangles、rust__say),
  unresolved ×2(java__circular-buffer、python__grade-school——真实任务质量);
  score **0.6=3/5**,分母 5,coverage 1.0;失败事件零;预算注入 effective=300000;
  12 次 LLM 调用 0 失败;`driver_done` 干净。
- **D1 行为级确认**:cpp 轨迹显示嵌套调用 `{"response": {"tool_name": ...}}` 后紧跟
  `tool_call`/`tool_output` 行——解包执行、文件落盘(yacht.h + yacht.cpp 两轮),
  才有 cpp resolved。
- **F1 首次真实流验证**:python__grade-school 真实跑评测(unresolved,测试执行了)。
- **D2 残留发现与真实修复**:重跑补丁仍含 `.gan_runtime/tools_load_report.json`
  hunk——取证链证明不是已修的 `diff_versus_commit`(该函数对 untracked/staged/tracked
  三场景实测均排除;且观测补丁的 hunk 排序 = 字母序单次 diff,非 tracked-腿-在前的
  形状)。**真实生产者**:`domains/task_worker.py` `_polyglot_workspace_patch` 的
  `os.walk(cwd)` 无剪枝(difflib 路径,见 §11.3 修正)。修复:walk 剪枝 + 收集/并集
  双侧过滤。离线套件扩至 **27/27**(新增 D2b 五项:根级报告、嵌套运行时文件、
  纯运行时工作→空补丁);工具回归 7/7、frozen/sampling 52/budget 27 复跑全绿。
- **D2 残留的影响评估**:该 hunk 在容器内只创建无害 json,题解改动正常走 stash 流,
  评测结果真实有效——上轮它是假 error 的引爆点(D3 已修),现在只是补丁卫生问题。
- **测试脚本教训(续)**:插入函数时吞掉了 `def run_d3():` 行(py_compile 仍过、
  运行时才 NameError)——结构性插入后必须立即跑一次。

### 11.7 D2 真实修复提交与终验(a6_taskonly_20261027_151318)

- **提交** `60e07de`(task_worker.py,+11/-1)。
- **终验(全绿)**:5/5 提交并完成;**resolved ×4**(cpp__yacht、javascript__rectangles、
  python__grade-school、rust__say)、unresolved ×1(java__circular-buffer,真实质量);
  score **0.8=4/5**;失败事件零;预算 effective=300000。
- **D2 终验:5/5 补丁零泄漏**——cpp=[yacht.cpp, yacht.h]、java=[CircularBuffer.java]、
  js=[rectangles.js]、python=[grade_school.py]、rust=[src/lib.rs];纯题解,无任何
  `.gan_runtime` 痕迹。python 本轮 resolved(上轮 unresolved)为 LLM 采样波动,
  非基础设施变化。
- 三缺陷(D1/D2/D3)至此全部行为级闭环;task 测试(钉池 5 题)可关闭,
  下一步为阶段 2 完整轮(含 planner/evaluator)与阶段 3 全池运行
  (前置决策点:polyglot 的 eval val 子集定义,见 §11.6)。

## 12. 2026-10-27:评估机制适配设计(固定锚点评估落地 polyglot)

### 12.1 背景与机制(代码级结论)

远端合并(9baf4dc/ef82db8)引入的评估体系为三层,消费端 `fitness.py:28`
`_LEVEL_KEYS=("val_mean","mean")` 优先取 val_mean:

1. **主链逐代评测**(`benchmark.mean`):每 inner 代,题集按 `(base_seed, genid)`
   派生种子轮换;`select_seeded_positions` 中**主链锚点(`sampling.anchor_k`,
   run 级恒定)先占位、其余随机**。服务内层决策(R4 停滞判据已改为锚点答对数
   `loop.py:117/1133`、树选择读全题均分)。
2. **固定根评估**(`benchmark.val_mean`):`eval.anchor_k` 题、每 run 抽一次
   (`random.Random(f"{base_seed}:eval_anchor")`)、专用 eval_runner
   (`fixed_question_ids`,build.py:308-337)、每 outer 对 `eval_base` 跑,
   结果写 supernode `benchmark.val_mean`(loop.py:1674)。**Defect-1 守卫**
   (loop.py:1540-1560):`eval_anchor_ids` 缺失 → 拒发 val_mean。
3. evaluator 校准线(fitness_e,不碰 benchmark)。

`eval.anchor_k`(评估集大小,不受 //2 钳制,硬守卫 ≤ num_samples)与
`sampling.anchor_k`(主链锚点核,//2 钳制)是两个独立机制,详见会话分析。

### 12.2 polyglot 缺口(代码三连)

- 缺口①:`task_execution.py:1124` 评估候选池对 polyglot **硬编码 `[]`**
  → `eval_anchor_ids` 恒空 → Defect-1 守卫拦截 → 固定根评估整体缺席;
- 缺口②:`task_runner.py` polyglot 分支(474-500)**不消费
  `fixed_question_ids`**(仅 CSV 分支 514 行走 `prepare_questions_by_ids`)
  ——即使锚点抽出也会被忽略;
- 缺口③:无 val 子集文件(polyglot 仅有 small/medium)。

### 12.3 既有 small/medium 子集调查(结论:不复用)

- **无选题依据**:随初始提交 `6028260` 带入,全部 docs 零提及,代码零注释;
- **分布**:small=10 题(go2/cpp1/py2/java1/js2/rust2);medium=50 题
  (go8/cpp4/py10/java11/js8/rust9)——cpp 8% 低于池占比 11.6%;
- 两表几乎不相交(仅 `python__dominoes` 共有)且 medium ⊉ small,非分层设计;
- **判定**:small 低于区分度底线(k≥20),medium 无依据且偏斜——均不适合
  作评估集;继续服务 DGM-H 原生 CLI(`harness.py:491-494`),互不干扰。

### 12.4 四项决策(2026-10-27 已确认)

1. **锚点策略 A**:`sampling.anchor_k` 维持 run 恒定,不按 outer 替换。
   理由:R4 的跨代同卷语义是其全部价值,替换会在 outer 边界断裂配对
   (`_anchor_correct(parent.genid)` 读父代 report,未答计 0 → 边界比较系统性
   失真);过拟合防线交给第 2 层 val_mean(held-out)。**触发条件**:若观测到
   `anchor_correct` 趋近 k 而 val_mean 持平(锚点饱和/过拟合信号),再启用
   "每 outer 替换 + 仅同 outer 内比较"的方案 B。
2. **val 规模 k=18,语言比例分配**(非等权):go 3 / rust 2 / cpp 2 / java 4 /
   js 4 / python 3(最大余数法)。理由:val_mean 的估计对象 = 池水平无偏缩影,
   与主链均匀抽题的期望构成同构(fitness 取数 val_mean>mean 需同估计对象);
   等权法是语言宏平均,与主链 mean 异构。比例法代价:cpp/rust 单语言仅 2 题,
   val 集不承担语言级诊断(那靠主链 per-question 明细)。
3. **held-out 排除**:主链抽题(种子轮换路径)排除 val ids——planner 的
   feedback 通道永不接触 val 题,val_mean 不被定向修污染。排除范围 = 整个
   val.json(而非仅被抽中的 anchor_k 题,防跨 run 泄漏)。
4. **实施时机**:立即(本文档先落,随后实施,完成后回填 §12.6)。

### 12.5 实施蓝图

- **a. `domains/polyglot/subsets/val.json`**(新):18 id,比例分配
  (12.4-2),语言内按 `instance_id` 排序**等距取样**(确定性、可审计、可复现);
  规则记录于 `subsets/README.md` 与本文档。
- **b. `ensure_sampling_seed`(task_execution.py:1124)**:polyglot 分支
  `eval_pool = _load_polyglot_subset_ids(dataset_root, eval_subset_used)`
  ——`eval.subset` 的 polyglot 语义 = `subsets/<name>.json` id 列表
  (small/medium 同构先例);缺文件 → `[]` + soft note。
- **c. 新增 `prepare_polyglot_questions_by_ids`**:按 id 精选 metadata 实例,
  metadata 序、去重、`missing_ids` 显式报告(镜像 `prepare_questions_by_ids`
  的防静默截断契约),`sample_info["mode"]="fixed_ids"`。
- **d. `task_runner` polyglot 分支**:`fixed_question_ids` 非空走 by_ids
  (镜像 CSV 分支 514 行)。
- **e. held-out 排除(单点 helper)**:`load_pool_ids` polyglot 分支与
  `prepare_polyglot_questions` seeded 分支统一过滤 val ids。`load_pool_ids`
  是锚点绘制与 pool_check 的共享源——主链锚点因此天然排除 val(防"锚点=val
  题"造成每代接触),pool_check 诚实反映排除后池量(207)。**边界**:
  `legacy_prefix` 与 `all` 模式不排除(显式 A/B 基线与全量口径,本文档记录)。
- **f. 守卫互动**:阶段 3 命令需 `--num_samples ≥ 18` 且
  `--set eval.subset=val --set eval.anchor_k=18`(driver.py:694 与
  build.py:314 两道守卫均要求)。
- **g. 离线测试**(新 `scripts/local/test_polyglot_val_eval.py`):val.json
  结构/分层断言;子集加载与缺文件;`load_pool_ids` 排除(225→207);seeded
  抽题排除(含"锚点∈val 被丢弃"用例);by_ids(missing_ids/fixed_ids 模式);
  `ensure_sampling_seed` 端到端(`eval_anchor_ids`=18,确定性)。

### 12.6 实施结果(2026-10-27 回填)

**实际改动**(与 §12.5 蓝图一致,无偏差):

- `domains/polyglot/subsets/val.json`(新):18 id,比例分配 go3/rust2/cpp2/
  java4/js4/python3,语言内按 instance_id 升序等距取样
  (cpp[0,25]/go[0,19,38]/java[0,15,31,46]/js[0,16,32,48]/python[0,16,33]/
  rust[0,29]);与 A6 钉池 5 题零重叠;规则记录于同目录 `README.md`(新)。
- `task_execution.py`:
  - 新增 `_polyglot_subset_ids`(eval.subset 的 polyglot 语义 =
    `subsets/<name>.json`;空名/缺文件 → `[]` + soft note)与
    `_polyglot_heldout_ids`(= val.json,供主链排除);
  - `ensure_sampling_seed` polyglot 分支:eval_pool 接通(替换硬编码 `[]`);
  - `load_pool_ids` polyglot 分支:排除 val ids —— 锚点绘制与 pool_check
    共享此源,主链锚点天然无 val 题,pool_check 如实报告 **207**;
  - `prepare_polyglot_questions` seeded 分支:排除 val ids(pinned/full 皆然);
    `legacy_prefix`/`all` 模式按设计豁免(显式基线/全量口径);
  - 新增 `prepare_polyglot_questions_by_ids`:metadata 序、`missing_ids`
    显式报告、`mode="fixed_ids"`;by_ids 路径刻意**绕过**排除(它就是评估集)。
- `task_runner.py` polyglot 分支:`fixed_question_ids` 非空走 by_ids
  (镜像 CSV 分支)。

**离线测试**:

- 新 `scripts/local/test_polyglot_val_eval.py` **25/25**:val 结构/分层断言、
  子集加载(空名/缺文件)、`load_pool_ids` 225→207 且无 val 残留、seeded 抽题
  排除(含"val 锚点被丢弃、正常锚点仍可钉住"用例)、by_ids(missing_ids/
  fixed_ids/questions.csv 行集)、`ensure_sampling_seed` 端到端
  (eval_anchor_ids=整 val 集、主链锚点无 val、skip-if-exists 幂等、k=30 钳到
  18、缺文件→空评估核);
- `test_polyglot_sampling` 更新钉子后 **54/54**:pool_check 短缺消息从 225
  改为动态 207,并新增"225>207 必须raise / 207 恰好通过"两查;
- 工具回归 7/7、frozen ✓、budget 27/27、d123 27/27 复跑全绿。

**过程记录**:实施中两次"编辑吞行"(`def run_polyglot_eval(` 与早前
`def run_d3():`)——长 old_string 以函数定义行结尾时极易吞掉后续定义行,
已列入自检清单(结构性编辑后立即 py_compile + 函数清单核对)。

**未提交**:改动留在工作区(task_execution.py / task_runner.py /
subsets/{val.json,README.md}),提交待指令。

**阶段 3 启动口径(适配后)**:`--num_samples ≥ 18` 且
`--set eval.subset=val --set eval.anchor_k=18`; Defect-1 守卫此后对 polyglot
不再拦截,固定根评估每 outer 以 18 题固定卷对 `eval_base` 计分并写
`benchmark.val_mean`。

### 12.7 适配冒烟(2026-10-27,smoke_eval_20261027_170157)

**配置**:`--num_samples 2 --outer 1 --inner 1`(完整系统,无 ablation)+
`--set eval.subset=val --set eval.anchor_k=2`。目的:让 outer 循环真实跑一届,
验证 eval_runner 构建 → 固定根评估 → val_mean 落章全链(A6 路径测不到这些)。

**结果(核验脚本 15/15)**:

- 守卫按"相等通过"路径验证(2≤2);`sample_seed.json`:
  `eval_anchor_ids=[cpp__zebra-puzzle, go__zebra-puzzle]`(2 个 val id,确定性),
  主链锚点 `go__transpose` 不在 val;
- 主链抽题 `go__say + go__transpose`,**与 val 零交集**(held-out 排除真实生效);
  1 resolved / 1 unresolved;
- **固定根评估首次在 polyglot 执行**:第二个 harness 调用
  (`work/eval_outer1_s1`,scope 命名符合 a8ce2dd 正则),评测 2 个 val 锚题,
  base 代码 0/2 → `supernode_evaluated {val_mean: 0.0, n_valid: 1,
  eval_subset: val, eval_anchor_k: 2, reevaluated: true}`;
  `eval_question_set_missing` / `eval_round_*` 零事件(Defect-1 不拦);
- **planner/evaluator 腿首次完整跑通**(阶段 2 遗留项):plan → task → evaluate
  → 双角色 self_improve 全部正常,72+ 次 LLM 调用零失败,`driver_done` 干净;
- 核验脚本自身两处断言写错(task_harness 恰好一次/val_mean 嵌套位置)已修,
  属测试 bug 非运行问题。

**新观察(非阻塞)**:teardown 出现两条
`[ERROR] role sandbox ACL reclaim failed: role proxy revoke failed
(Connection reset/refused)` —— 角色正常退出后回收 ACL 时代理套接字已关。
评估:工件完整、exit 0,属首次暴露的路径(此前从无一次全角色正常走完的
round),与本次改动(采样/评估)无关的可能性高。**建议**:记录在案,
若复现再查;不阻塞阶段 3。

**结论**:评估机制适配(§12.5 a–d)行为级闭环;阶段 3 只需放大数字
(`--num_samples 18 --set eval.anchor_k=18 --outer 10 --inner 2`)。

### 12.8 teardown ACL reclaim 报错诊断(2026-10-27,离线复现 7/7)

**现象**(§12.7):两条 `[ERROR] role sandbox ACL reclaim failed: role proxy
revoke failed: [Errno 104] Connection reset by peer` / `[Errno 111] Connection
refused`。

**机制链(全部代码/复现证实)**:

1. 角色 seat worker 是 role broker 进程(独立特权进程)的子进程;worker 退出时
   其 handler 的 `finally` 执行 `state.reclaim(role, fds, pid)`
   (role_broker.py:962-973),其中按 pid 弹出 proxy token 并
   `_revoke_proxy` → `revoke_token` → 对 **ParentLLMProxy 的 unix 控制套接字**
   发 `/__gan__/revoke`(llm_proxy.py:489-513, 531);
2. driver 的 finally 关闭顺序:`proxy.close()`(**先**)→ task_broker.close()
   → role_broker.close()(**后**)(driver.py:1165-1171);proxy.close() =
   shutdown accept 循环 → close_active_requests → server_close → unlink
   (llm_proxy.py:393-410);
3. outer_worker 退出(rc=0)与 seat worker 自行退出**异步**——worker 的 reclaim
   与 driver 的 `proxy.close()` 赛跑:一个 worker 的 revoke 落在关闭窗口内
   (close_active_requests/server_close)→ **ECONNRESET(104)**;另一个落在
   server_close 之后、unlink 之前 → **ECONNREFUSED(111)**;
4. `reclaim` 把 revoke 的任何异常按硬错误包装(`errors.append(f"role proxy
   revoke failed: {exc}")`,role_broker.py:885)→ handler 打印 `[ERROR]`。

**离线复现**(`scripts/local/test_acl_reclaim_race.py` 7/7,用**真实**传输层
`revoke_token` 对最小 unix stub):活代理→200 成功;listener 已关+文件在→
**111**;accept+SO_LINGER(0) 立即关闭→**104**;unlink 后→**ENOENT(2)**
(第三形态,本 run 未出现);`_revoke_proxy` 包装串与观测 `[ERROR]` 逐字一致。

**语义判定**:teardown 时代理进程正在关闭,token 的权威随代理进程消亡,
revoke 实为无操作——**该报错在 teardown 语境下是良性的**。非回归:
role_broker.py/llm_proxy.py/driver 关闭序均为合并前代码;路径暴露原因是
**首次出现全角色正常走完的 round**(§12.7)。

**修复选项(待决策)**:
- A 保留现状(噪声仅 2 行,工件无影响);
- B(推荐)`reclaim` 对 `_revoke_proxy` 的**传输级 errno**(104/111/2)降级为
  软告警,其余(如 HTTP 4xx=代理活着但拒绝=真异常)保持响——注意不能一刀切
  容错:若代理在 run 中途意外死亡,worker 退出的 revoke 也是同 errno,真正的
  病症会由 llm_call 失败先行暴露,reclaim 处只是冗余信号,故降级安全;
- C 给 driver 的 finally 加序(role_broker.close() 先于 proxy.close()并先排干
  seat workers)——动关闭序,影响面大,不推荐。

> **【2026-11-09 注：本节结论已过期】** 原文保留作当轮诊断记录。§12.8 的
> “该 `[ERROR]` 在 teardown 下是良性的”结论已被 docs/19 §12.70.1 修正：
> driver 关闭序改为 **brokers → proxy**，且 `role_broker` 把 revoke 失败与 ACL
> 失败分开——`[ERROR] role sandbox ACL reclaim failed` 现在是**真 ACL 失败**
> （scope 判 `failed`，`launch` 继续拒绝）；良性的只剩
> `[WARN] scoped proxy token not revoked ... the ACLs were reclaimed`。
