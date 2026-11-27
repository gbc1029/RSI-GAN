"""Frozen single-completion entry point copied by the privileged broker."""
import json

from agent.base_agent import AgentSystem
from agent.llm import get_response_from_llm, set_llm_call_sink, reset_llm_call_sink
from utils import trajectory_log


class TaskAgent(AgentSystem):
    def __init__(self, model, chat_history_file='./outputs/trajectory.jsonl',
                 reasoning_effort=None, max_tool_calls=None, token_budget=None, cm=None):
        super().__init__(model, chat_history_file=chat_history_file)
        self.reasoning_effort = reasoning_effort
        self.token_budget = token_budget

    def forward(self, inputs):
        prompt = inputs['prompt']
        response_format = inputs['response_format']
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(response_format, dict):
            raise ValueError('invalid fixed completion input')
        budget = 32768
        if self.token_budget:
            from agent.llm import litellm
            used = litellm.token_counter(model=self.model, messages=[{'role': 'user', 'content': prompt}])
            budget = min(budget, int(self.token_budget) - used)
            if budget <= 0:
                raise ValueError('fixed completion input exceeds token budget')
        self.log('fixed generated-problem completion')
        sink = set_llm_call_sink(lambda value: trajectory_log.append(
            self.trajectory_file + '.llm_calls.jsonl', value))
        try:
            text, history, info = get_response_from_llm(prompt, self.model,
                max_tokens=budget, reasoning_effort=self.reasoning_effort,
                response_format=response_format, retry_transient=False)
        finally:
            reset_llm_call_sink(sink)
        if info.get('finish_reason') != 'stop':
            raise ValueError('fixed completion did not finish')
        json.loads(text)
        return text, history
