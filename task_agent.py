"""HyperAgents task agent.

History-entry schema — the ONE place an evolved artifact, or an agent-authored
context-management module, needs to know this (docs/19 §12.54-B; every writer
and reader in the framework follows it):

    msg_history: List[dict] where each entry is
        {"role": "user" | "assistant", "content": <str>, ...}

* ``content`` is the RAW text of that turn and the ONLY text carrier. There is
  no ``text`` field — reading one yields ``None``.
* while one turn is being assembled, the framework tags the THROW-AWAY send
  copies with a private key ``_cm_sent`` (the RENDERED form of that entry).
  Never read or write it here: those copies are discarded after the call, and
  a canonical history never carries it.
* ``ctx_fetch`` / ``ctx_peek`` block records also expose a ``text`` field —
  that is the BLOCK's content, not the history entry's key. Do not confuse
  the two.

Runtime use of ``msg_history`` in this file is limited to ``_extract_prediction``
(reading the final assistant turn); keep it ``content``-keyed.
"""

import json
import os

from agent.base_agent import AgentSystem
from agent.llm_withtools import chat_with_agent
from utils.common import extract_jsons

_DEFAULT_DESIGN = {"prompt": "You are an agent.", "tools": [], "params": {}}


def _load_design():
    """Load the framework-injected task design (evolved prompt + selected tools).

    A design file that EXISTS but is unparseable must abort the task run (C4):
    silently falling back to ``_DEFAULT_DESIGN`` would run this generation on
    the seed prompt while looking successful — the evolved design would be
    silently lost with zero signal. A missing env/file still falls back to the
    default (plain HyperAgents-style direct runs have no design file).
    """
    path = os.environ.get("GAN_TASK_DESIGN")
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            raise RuntimeError(
                f"GAN_TASK_DESIGN={path} exists but is unparseable ({e}); refusing "
                f"to silently fall back to the default design (this generation "
                f"would lose its evolved prompt invisibly)"
            ) from e
    return dict(_DEFAULT_DESIGN)


class TaskAgent(AgentSystem):
    @staticmethod
    def proof_rules_text(params):
        """Render every rule verbatim; source/challenge metadata is not a task field."""
        packs = params.get("proof_rulepacks")
        if packs is None:
            return ""
        fields = ("trigger", "hypotheses", "rule", "operation", "dependents", "stop")
        if not isinstance(packs, list):
            raise ValueError("params.proof_rulepacks must be a list")
        sections = []
        for i, pack in enumerate(packs, 1):
            if (not isinstance(pack, dict) or set(pack) != set(fields)
                    or any(not isinstance(pack[k], str) or not pack[k].strip() for k in fields)):
                raise ValueError("params.proof_rulepacks contains an invalid rule")
            sections.append("Rule " + str(i) + "\n" + "\n".join(k + ": " + pack[k] for k in fields))
        return ("Conditional reusable mathematical rules (apply only when their hypotheses hold):\n"
                + "\n\n".join(sections)) if sections else ""

    def _guard_proof_rule_input(self, instruction, remaining=None, history=None):
        """Refuse oversized rule input; never silently trim a pack to fit."""
        if not getattr(self, "_proof_rules_active", False):
            return
        from agent.llm import litellm
        messages = list(history or []) + [{"role": "user", "content": instruction}]
        count = litellm.token_counter(model=self.model, messages=messages)
        info = litellm.get_model_info(self.model)
        limit = info.get("max_input_tokens")
        if not isinstance(count, int) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("proof_rule_input_capacity_unknown")
        if count + 32768 > limit or remaining is not None and count >= remaining:
            raise ValueError("proof_rule_input_capacity_exceeded")

    def __init__(self, model, chat_history_file='./outputs/trajectory.jsonl',
                 reasoning_effort=None, max_tool_calls=None, token_budget=None,
                 cm=None):
        super().__init__(model, chat_history_file=chat_history_file)
        # Thinking-intensity knob for this agent's every LLM call (valid values:
        # agent.llm.REASONING_EFFORTS, gateway contract low|high|max). Threaded
        # EXPLICITLY from the harness payload / CLI -- no env transport. None
        # keeps the gateway default.
        self.reasoning_effort = reasoning_effort
        # Reserved cost keys (docs/10 §10, B21 chain: harness payload ->
        # task_worker -> here). None keeps the framework defaults (40 tool
        # calls / unlimited tokens = the pre-C behaviour). The framework reads
        # these from the design; this class only FORWARDS them -- dropping the
        # forwarding would be visible offline (parent cost_keys_applied event
        # vs the per-question trajectories).
        self.max_tool_calls = max_tool_calls
        self.token_budget = token_budget
        # Context-management session (docs/10 §11, D6/D7): framework-built
        # (task_worker, from the .gan_runtime snapshot). None = no seam
        # (pre-D behaviour). Forwarding only -- no policy lives in the artifact.
        self.cm = cm

    def _extract_prediction(self, msg_history):
        # entry schema: see the module docstring. ``content`` is the only text
        # carrier (the retired ``text`` spelling no longer exists).
        if not msg_history or not isinstance(msg_history[-1], dict):
            return "", "missing final assistant message"
        text = msg_history[-1].get("content")
        if not isinstance(text, str):
            return "", "final assistant message has no text"
        extracted_jsons = extract_jsons(text, logging=self.log)
        if not extracted_jsons:
            return "", "no parseable JSON response"
        obj = extracted_jsons[-1]
        if not isinstance(obj, dict) or "response" not in obj:
            keys = list(obj)[:8] if isinstance(obj, dict) else "-"
            return "", ("missing key 'response' "
                        f"(got {type(obj).__name__}, keys={keys})")
        prediction = obj["response"]
        if not isinstance(prediction, str) or not prediction.strip():
            return "", "response must be a non-blank string"
        return prediction, None

    @staticmethod
    def _chat_with_info(*args, **kwargs):
        """Run one chat session while retaining its final call metadata."""
        result = chat_with_agent(*args, return_info=True, **kwargs)
        if (isinstance(result, tuple) and len(result) == 2
                and isinstance(result[1], dict)):
            return result
        # Keep compatibility with older injected chat helpers used by direct
        # runs and tests that return only the message history.
        return result, {}

    def _review_proof(self, inputs, prediction, history, guidance, tokens_used):
        """Default IMO R2 reconstruction/revision, not a private adjudication."""
        def record(stage, status):
            self.log(json.dumps({"kind": "proof_review", "mechanism": "R2", "stage": stage,
                                 "status": status}, sort_keys=True))

        def remaining():
            if not self.token_budget or self.token_budget <= 0:
                return None
            if tokens_used is None:
                return 0
            return max(0, self.token_budget - tokens_used)

        def stage_call(instruction):
            self._guard_proof_rule_input(instruction, remaining())
            return self._chat_with_info(
                instruction, model=self.model, msg_history=[], logging=self.log,
                tools_available=[], max_tool_calls=0,
                trajectory_file=getattr(self, "trajectory_file", None),
                reasoning_effort=self.reasoning_effort,
                single_turn=True,
                **({"cm": self.cm} if self.cm is not None else {}),
                **({"max_total_tokens": remaining()} if remaining() is not None else {}))

        if remaining() == 0:
            record("reconstruct", "skipped_budget_or_usage_unavailable")
            return prediction, history
        record("reconstruct", "started")
        try:
            # Strict projection: no draft, draft history, diagnostic or metadata.
            # Rebuild from this question and the same reusable guidance only.
            reconstructed, info = stage_call(
                "Independently build a rigorous mathematical argument for the problem below, "
                "using the reusable guidance. Derive and verify the key claims from the problem "
                "itself, including the necessary calculations, hypotheses and case coverage. "
                "Give a compact complete argument if possible; identify any genuinely unresolved "
                "case instead of inventing a closure. Checking-only instructions such as "
                "'do not rewrite' or SOUND/GAPS describe assessment, not this independent "
                "construction stage. Follow the construction/output contract here. Do not call tools. "
                "Return only one <json>...</json> object with one non-empty string field 'response' "
                "containing your argument, using plain math without LaTeX backslash escapes.\n\n"
                f"Reusable guidance:\n{guidance}\n\nProblem:\n{inputs['problem']}")
            independent_work, error = self._extract_prediction(reconstructed)
            if error or info.get("finish_reason") == "length":
                record("reconstruct", "invalid_or_truncated")
                return prediction, history
            record("reconstruct", "completed")
            used = info.get("total_tokens")
            tokens_used = (tokens_used + used
                           if isinstance(tokens_used, (int, float))
                           and isinstance(used, (int, float)) else None)
            if remaining() == 0:
                record("revise", "skipped_budget_or_usage_unavailable")
                return prediction, history
            record("revise", "started")
            revised, info = stage_call(
                "Revise the original draft into the final mathematical proof. Use the reusable guidance below. "
                "Its solving section governs proof construction; its checking section governs assessment. "
                "Checking-only instructions such as 'do not rewrite' or SOUND/GAPS describe "
                "the checker, not this revision stage. Follow the revision/output contract here. "
                "Independently verify the draft and any intermediate work: neither is authoritative. "
                "Both may contain errors. Repair the first "
                "invalid step and recompute dependent claims; close all cases by valid arguments. "
                "Retain sound reasoning and do not introduce a speculative replacement just to "
                "claim a repair. If a gap remains, explicitly identify it rather than assert "
                "completeness. Return only a JSON object wrapped in <json>...</json> with one "
                "non-empty string field 'response' containing the final proof; use plain math "
                "without LaTeX backslash escapes. Do not call tools.\n\n"
                f"Reusable guidance:\n{guidance}\n\n"
                f"Problem:\n{inputs['problem']}\n\nOriginal draft:\n{prediction}\n\n"
                f"Intermediate work (untrusted):\n{independent_work}")
            answer, error = self._extract_prediction(revised)
            if error or info.get("finish_reason") == "length":
                record("revise", "invalid_or_truncated")
                return prediction, history
            record("revise", "completed")
            return answer, history + reconstructed + revised
        except Exception as exc:
            record("workflow", (str(exc) if isinstance(exc, ValueError)
                   and str(exc).startswith("proof_rule_input_capacity_")
                   else "failed_" + type(exc).__name__))
            return prediction, history

    def forward(self, inputs):
        """
        A design-driven agent that solves a given task.

        The shallow design (prompt + selected skills + params) comes from the
        design config passed via the ``GAN_TASK_DESIGN`` env var; tools are
        loaded from ``GAN_TASK_TOOLS_DIR``.

        Args:
            inputs (dict): input data for the task.

        Returns:
            tuple: (prediction, new_msg_history)
        """
        design = _load_design()
        review_guidance = (design.get("params") or {}).get("proof_review")
        if review_guidance is not None and (
                not isinstance(review_guidance, str) or not review_guidance.strip()
                or len(review_guidance) > 6000):
            raise ValueError("params.proof_review must be a non-empty string of at most 6000 chars")
        prompt = design.get("prompt") or "You are an agent."
        if inputs.get("domain") == "imo_proof":
            review_guidance = prompt + ("\n\nAdditional checking strategy:\n" + review_guidance
                                        if review_guidance else "")
        rule_text = (self.proof_rules_text(design.get("params") or {})
                     if inputs.get("domain") == "imo_proof" else "")
        self._proof_rules_active = bool(rule_text)
        if rule_text:
            prompt += "\n\n" + rule_text
            review_guidance = (review_guidance + "\n\n" if review_guidance else "") + rule_text
        # batch 6: the design slot is ``tools``; accept the legacy ``skills`` key
        # so a design file produced by an older run still assembles its tools
        tools = list(design.get("tools") or design.get("skills") or [])
        tools_dir = os.environ.get("GAN_TASK_TOOLS_DIR") or os.environ.get("GAN_TASK_SKILLS_DIR")
        task_brief = os.environ.get("GAN_TASK_BRIEF") or ""

        brief_block = f"{task_brief}\n\n" if task_brief else ""
        # Framework-owned output contract (F4/C1): injected by the framework
        # and not reachable through the design config — the design prompt above
        # is role-authored, so the contract is a SEPARATE, explicitly labeled
        # section rather than text any role could rewrite away.
        response_contract = os.environ.get("GAN_RESPONSE_CONTRACT") or ""
        contract_block = (
            "Output contract (framework-owned; in any conflict with the "
            f"instructions above, follow this contract):\n{response_contract}\n\n"
            if response_contract else "")
        instruction = f"""{prompt}

{brief_block}Task input:
```
{inputs}
```

{contract_block}Respond in JSON format with the following schema (wrap the object in <json>...</json> tags; no markdown fences; no text outside the tags; write math in plain text without LaTeX backslash escapes):
<json>
{{
    "response": ...
}}
</json>"""

        self._guard_proof_rule_input(instruction, self.token_budget
                                     if self.token_budget and self.token_budget > 0 else None)
        new_msg_history, call_info = self._chat_with_info(
            instruction,
            model=self.model,
            msg_history=[],
            logging=self.log,
            tools_available=(tools if tools else []),
            tools_dir=(tools_dir if tools else None),
            trajectory_file=getattr(self, "trajectory_file", None),
            reasoning_effort=self.reasoning_effort,
            # C1: task child lives under the harness QUESTION_TIMEOUT (300s) --
            # a wedged tool must fail at the call level well before the whole
            # question subprocess is killed (S2 fixed the outer timeout; this
            # keeps a single slow tool from spending the entire question).
            tool_timeout_s=240,
            # Reserved cost keys (docs/10 §10): forwarded only when set --
            # None keeps the chat-loop defaults (40 tool calls / no token stop).
            **({"max_tool_calls": self.max_tool_calls}
               if self.max_tool_calls is not None else {}),
            **({"max_total_tokens": self.token_budget}
               if self.token_budget is not None else {}),
            # Context-management session (docs/10 §11 D6): forwarded only
            # when set -- None keeps the chat loop seam-free.
            **({"cm": self.cm} if self.cm is not None else {}),
        )
        tokens_used = call_info.get("total_tokens")

        # A final format slip should not discard otherwise useful work. Give
        # the model one no-tools repair turn, then keep the blank sentinel if
        # it still cannot produce the required response contract.
        try:
            prediction, extraction_error = self._extract_prediction(new_msg_history)
        except Exception as e:
            prediction, extraction_error = "", f"extraction error: {e}"
        if extraction_error:
            length_exhausted = call_info.get("finish_reason") == "length"
            if length_exhausted:
                self.log("prediction_extract_length_exhausted: final LLM "
                         "response hit the output limit")
            self.log(f"prediction_extract failed: {extraction_error}; "
                     "requesting one format-repair turn")
            # Domain-aware requirement (F4/C1): the framework-derived contract
            # names what the response must contain (label vocabulary /
            # summary-only for diff-deliverable domains / complete proof);
            # the universal fallback keeps a no-contract domain working.
            response_requirement = (os.environ.get("GAN_RESPONSE_CONTRACT")
                                    or "The response must contain the complete "
                                       "final answer from your prior work.")
            if length_exhausted:
                repair_instruction = f"""Your previous final output was cut off by the output limit ({extraction_error}).

Do not repeat the full derivation or any commentary. Return the shortest complete final answer you can, keeping only the essential proof steps. Do not call any tool. Return exactly one tagged JSON object with no markdown fences and no text outside the tags. The response value must be a non-empty JSON string; write math in plain text without LaTeX backslash escapes. {response_requirement}
<json>
{{
    "response": "compact complete final answer"
}}
</json>"""
            else:
                repair_instruction = f"""Your previous final output could not be accepted: {extraction_error}.

Do not call any tool. Return your final answer as exactly one tagged JSON object, with no markdown fences and no text outside the tags. The response value must be a non-empty JSON string; write math in plain text without LaTeX backslash escapes. {response_requirement}
<json>
{{
    "response": "final answer"
}}
</json>"""
            repair_info = {}
            try:
                repair_budget = ({"single_turn": True}
                                 if inputs.get("domain") == "imo_proof" else {})
                if inputs.get("domain") == "imo_proof" and self.token_budget and self.token_budget > 0:
                    if tokens_used is None or tokens_used >= self.token_budget:
                        self.log("proof_review: format repair skipped_budget_or_usage_unavailable")
                        return "", new_msg_history
                    repair_budget["max_total_tokens"] = self.token_budget - tokens_used
                self._guard_proof_rule_input(repair_instruction,
                                            repair_budget.get("max_total_tokens"), new_msg_history)
                new_msg_history, repair_info = self._chat_with_info(
                    repair_instruction,
                    model=self.model,
                    msg_history=new_msg_history,
                    logging=self.log,
                    tools_available=[],
                    trajectory_file=getattr(self, "trajectory_file", None),
                    reasoning_effort=self.reasoning_effort,
                    max_tool_calls=0,
                    **repair_budget,
                    **({"cm": self.cm} if self.cm is not None else {}),
                )
                used = repair_info.get("total_tokens")
                tokens_used = (tokens_used + used
                               if isinstance(tokens_used, (int, float))
                               and isinstance(used, (int, float)) else None)
                prediction, extraction_error = self._extract_prediction(new_msg_history)
            except Exception as e:
                prediction, extraction_error = "", f"format-repair turn failed: {e}"
            if extraction_error:
                if repair_info.get("finish_reason") == "length":
                    self.log("prediction_extract_length_exhausted: short "
                             "format-repair also hit the output limit")
                self.log(f"prediction_extract repair failed: {extraction_error}")

        if inputs.get("domain") == "imo_proof" and prediction:
            return self._review_proof(inputs, prediction, new_msg_history,
                                      review_guidance, tokens_used)
        return prediction, new_msg_history
