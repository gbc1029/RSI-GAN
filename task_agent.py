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
from utils import trajectory_log
from utils.common import extract_jsons

_DEFAULT_DESIGN = {"prompt": "You are an agent.", "tools": [], "params": {}}

# One bounded repair session after a polyglot turn produced an EMPTY workspace
# patch. Deliberately small: the repair only has to write the solution, not
# re-explore. It still uses the normal tool channel (write_file), unlike the
# format-repair turn which is a single tool-free LLM call.
_EMPTY_PATCH_REPAIR_MAX_TOOL_CALLS = 8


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

    def _solution_paths(self, inputs):
        paths = inputs.get("solution_paths") or []
        if isinstance(paths, str):
            try:
                paths = json.loads(paths)
            except ValueError:
                paths = []
        return [str(p).strip() for p in paths if str(p).strip()]

    def repair_empty_patch(self, inputs, msg_history):
        """One bounded, framework-owned repair turn after an EMPTY patch.

        The task child's normal turn can end with a valid JSON answer while the
        workspace still equals the starter files.  In that case the parent-side
        diff is empty and the eval short-circuits (no tests).  This method tells
        the SAME session, with its existing context and tools, to write the
        solution now.

        Contract:
          * polyglot only (the caller enforces the domain);
          * one session, at most ``_EMPTY_PATCH_REPAIR_MAX_TOOL_CALLS`` tool
            calls, then the worker recomputes the patch and gives up;
          * only the exact ``solution_paths`` are named, and the required
            envelope is spelled out (the earlier failures used a nested/partial
            tool envelope and wrote a wrong path);
          * every phase is an auditable trajectory row, never a silent retry.
        """
        design = _load_design()
        tools = list(design.get("tools") or design.get("skills") or [])
        tools_dir = os.environ.get("GAN_TASK_TOOLS_DIR") or os.environ.get("GAN_TASK_SKILLS_DIR")
        paths = self._solution_paths(inputs)
        base = {"kind": "empty_patch_repair", "solution_paths": paths,
                "max_tool_calls": _EMPTY_PATCH_REPAIR_MAX_TOOL_CALLS}
        if "write_file" not in tools:
            trajectory_log.append(
                self.trajectory_file,
                {**base, "phase": "skipped",
                 "reason": "write_file is not selected in the task design"})
            return msg_history
        if not paths:
            trajectory_log.append(
                self.trajectory_file,
                {**base, "phase": "skipped",
                 "reason": "inputs carry no solution_paths"})
            return msg_history
        path_lines = "\n".join(f"- {p}" for p in paths)
        repair_instruction = f"""Your previous turn produced an EMPTY solution patch: no solution file differs from the starter, so the evaluator has nothing to test.

Write the solution NOW using the `write_file` tool. The only writable solution files for this exercise are exactly:
{path_lines}

Rules:
- Use one of the paths above EXACTLY as written (relative to your current workspace); do not create a nested directory or a different filename.
- Call the tool with exactly this top-level shape (tool_name and tool_input at the top level, not nested under another key):
<json>
{{"tool_name": "write_file", "tool_input": {{"path": "{paths[0]}", "content": "the complete solution text"}}}}
</json>
- For a long file, call `write_file` again with `"mode": "append"` instead of one oversized payload.
- Do not modify tests, configuration, or any file outside the list above.
- Do not answer with a summary before a solution file has actually been written. After the write succeeds, stop; the final response only needs a 1-3 sentence summary."""
        trajectory_log.append(
            self.trajectory_file, {**base, "phase": "start",
                                   "tools": tools,
                                   "history_entries": len(msg_history or [])})
        try:
            new_history, info = chat_with_agent(
                repair_instruction,
                model=self.model,
                msg_history=(msg_history or []),
                logging=self.log,
                tools_available=tools,
                tools_dir=(tools_dir if tools else None),
                trajectory_file=getattr(self, "trajectory_file", None),
                reasoning_effort=self.reasoning_effort,
                tool_timeout_s=240,
                max_tool_calls=_EMPTY_PATCH_REPAIR_MAX_TOOL_CALLS,
                tool_repeat_limit=2,
                return_info=True,
                **({"max_total_tokens": self.token_budget}
                   if self.token_budget is not None else {}),
                **({"cm": self.cm} if self.cm is not None else {}),
            )
            trajectory_log.append(
                self.trajectory_file,
                {**base, "phase": "end",
                 "tool_calls": (info or {}).get("tool_calls"),
                 "truncated": (info or {}).get("truncated"),
                 "repeat_break": (info or {}).get("repeat_break"),
                 "final_message_chars": len(
                     str((new_history[-1] or {}).get("content", ""))
                     if new_history else "")})
            return new_history
        except Exception as e:  # noqa: BLE001 -- best effort; worker re-diffs
            trajectory_log.append(
                self.trajectory_file,
                {**base, "phase": "error", "error": f"{type(e).__name__}: {e}"})
            return msg_history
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
        prompt = design.get("prompt") or "You are an agent."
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
                new_msg_history, repair_info = self._chat_with_info(
                    repair_instruction,
                    model=self.model,
                    msg_history=new_msg_history,
                    logging=self.log,
                    tools_available=[],
                    trajectory_file=getattr(self, "trajectory_file", None),
                    reasoning_effort=self.reasoning_effort,
                    single_llm_call=True,
                    **({"cm": self.cm} if self.cm is not None else {}),
                )
                prediction, extraction_error = self._extract_prediction(new_msg_history)
            except Exception as e:
                prediction, extraction_error = "", f"format-repair turn failed: {e}"
            if extraction_error:
                if repair_info.get("finish_reason") == "length":
                    self.log("prediction_extract_length_exhausted: short "
                             "format-repair also hit the output limit")
                self.log(f"prediction_extract repair failed: {extraction_error}")

        return prediction, new_msg_history
