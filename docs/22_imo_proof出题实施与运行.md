# 候选对象绑定审稿 v3：修复与验收

2026-11-27。用户提供 GPT 审稿回复后确认了具体缺陷：源题与新题、参考证明、anchor 一同输入时，审稿器把源题（7 的幂）当成 eval 候选（5 的幂加 3 的幂）来核验，train 则复述评分要求而非实际检查参考证明。这些结果不能作为数学质量通过证据。

修复为两阶段、有条件的独立调用，仍不盲解：

1. 数学审稿只输入当前候选的题面、参考证明、评分细则。源题、anchor、父代证明完全不进入这一步。题面/证明/评分分别标为 P/R/C 行，状态必须引用对应候选证据；derivation 和 completeness 必须引用 R，grading 必须引用 C，statement 必须引用 P。框架解析引用、检查范围并恢复真实 quote；错误来源、越界、缺证据或错误 candidate hash 均不通过。证据绑定不能替代数学正确性，但能阻止把源题行当作新题证据。
2. 仅数学审稿通过后，另一次调用审查 source-supported、anchor alignment、nontriviality 和 structural distinctness。它可以读取源题及其可信参考解，不能覆盖第一步的数学结论。数学 refuted/uncertain 时直接拒绝，不调用 alignment。

协议为 `imo_problem_proof_audit_v3`，成功新题要求候选摘要、行证据和该协议。v2 缓存不自动复用。author 仍使用已确认的私有源答案引导构造；普通 evaluator/G2/task 投影不扩大。生产模型未改，GPT 仍是显式诊断选项，不是自动 fallback。driver 预算同步恢复到包含两阶段审查与有限修订的 `40*K+11` 每 inner 最坏上界（含 selected-parent pending 家族）。

90 秒是之前为了快速定位设置的诊断截止时间，不是合理的 GLM 正式验收线。回放现默认 upstream timeout=550 秒，与生产代理一致，外层硬截止560秒，回收子进程且不重试。可显式用 `--timeout 550`。成功响应按请求摘要缓存，失败诊断写 `request_failures.jsonl`。原 run/快照/ledger 不写入。

19 组离线回归共 180 项：178 通过，2 项平台跳过；新增错候选 hash、错引用来源、越界引用及数学失败不进入 alignment 的测试。fake 消费冒烟通过且幂等：author=1、audit=2、alignment=2、probe_judge=2。实际旧 run 的输入重建和请求构造离线通过。未执行 WSL/真实模型调用，没有执行 git add、commit、merge。

先复测 GPT 是否确实能拒绝两个坏候选，再给 GLM author 完整生产时限做一次修订。使用新诊断目录，避免复用旧的错对象响应：

```bash
cd /mnt/d/rsi_gan_for_codex/RSI-GAN
PY=/opt/rsi-gan/hyperagents/bin/python
RUN=/opt/rsi-gan/runs/imo-generation-formal-20261127-122400
DIAG="/tmp/imo-audit-v3-$(date +%Y%m%d-%H%M%S)"

"$PY" -I -B scripts/local/replay_imo_proof_audit.py \
  --run "$RUN" --output "$DIAG" --mode reject \
  --audit-model-key gan.task --timeout 550 &&
"$PY" -I -B scripts/local/replay_imo_proof_audit.py \
  --run "$RUN" --output "$DIAG" --mode pair \
  --audit-model-key gan.task --timeout 550
```

reject 使用 GPT task 模型，只要候选有实际数学错误就应在数学阶段拒绝，不消耗alignment调用；pair 的 author 仍是原 GLM evaluator/high，随后使用显式GPT固定审稿。首次最多2+5次调用；每步正常返回后立刻进入下一步，不强制等待550秒；失败立即退出，无内部重试。相同诊断目录重复命令复用完全匹配的成功返回。两个 summary status=passed 才表示该回放通过，但不等价于完整broker权限/消费/hidden settlement冒烟通过。

如果 GPT 新审稿仍漏判，`reject_reports.json` 留有完整私有证据，终端给逐项状态；不能因为快速返回而认可。若希望验证生产仍配置的 GLM 审稿，用新目录并去掉两条命令的 `--audit-model-key gan.task`，仍保留550秒。不要混用两个模型的拒题证据。
