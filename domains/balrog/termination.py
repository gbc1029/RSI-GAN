"""Recorded termination facts, independent of environment/model dependencies."""


def termination_facts(*, terminated, truncated, steps, harness_cap, env_cap):
    """Preserve Gym signals; a truncation below either known cap is not a timeout.

    Outcome (progression) is deliberately separate: success on the last allowed
    action must never become a step-exhaustion defect.
    """
    terminated, truncated = bool(terminated), bool(truncated)
    at_harness_cap = steps >= harness_cap
    at_env_cap = env_cap is not None and steps >= env_cap
    return {
        "termination_version": 2,
        "terminated": terminated,
        "truncated": truncated,
        "env_done": terminated or truncated,
        "step_cap": harness_cap,
        "env_step_cap": env_cap,
        "budget_exhausted": bool(
            (truncated and (at_harness_cap or at_env_cap))
            or (not terminated and not truncated and at_harness_cap)),
        "stop_reason": ("env_truncated" if truncated else
                        "env_done" if terminated else
                        "step_cap" if at_harness_cap else "loop_stop"),
    }
