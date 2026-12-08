import contextlib
import contextvars
import concurrent.futures as _cfutures
import io
import os
import re
import sys
import json
import inspect
import time
from functools import partial
from typing import Dict, List

from agent.llm import (get_response_from_llm, reset_llm_call_sink,
                       set_llm_call_sink)
from agent.tools import load_tools
from utils import trajectory_log

# --- tool-execution packaging (C1/C2/C3) -------------------------------------
# The tool loop's ONLY execution chokepoint is ``process_tool_call``, so the
# dispatch-level safety net lives here, not inside each tool:
#   C1 -- one wedged call must not retain a secure capability. Python threads
#         cannot be cancelled, so secure role/task holders exit on timeout;
#         legacy callers keep the bounded per-tool wedge breaker below.
#   C2 -- a tool returning megabytes must not eat the context window: a
#         CENTRAL cap with an explicit in-band marker (never silent).
#   C3 -- tool ``print`` output is captured out of the loop's log stream and
#         merged into the tool result (visible to the agent, absent from
#         stdout/stderr mixing).
_TOOL_CALL_TIMEOUT_S = 600          # default per-call budget (roles; task passes its own)
_TOOL_OUTPUT_CAP = 16_000           # chars, DEFAULT tool return budget
# Per-tool delivery ceilings (docs/17 §17, 方案一). The OUTER layer is the
# framework's context-budget POLICY: keyed by tool name, values are PERMISSION
# ceilings (>= every inner cap of that tool, so the outer cut never fires
# below a tool's declared ceiling), never tuned defaults — the tuned defaults
# live in the tools. Self-held constants: the task sandbox has no ``gan/`` to
# import from; the trajectory-family value mirrors the frozen
# ``TRAJ_RENDER_MAX_CHARS`` and is pinned by the guard test
# (scripts/local/test_tool_output_cap_alignment.py).
TOOL_OUTPUT_CEILING = 120_000       # trajectory family == TRAJ_RENDER_MAX_CHARS
# Outer-layer marker token (single source with the guard test; distinct from
# the tools' inner "[clipped: ...]" so double cuts stay attributable).
_OUTER_TAG = "truncated by output budget"
_TOOL_OUTPUT_CAPS = {
    "read_trajectory": TOOL_OUTPUT_CEILING,
    "read_session_trajectory": TOOL_OUTPUT_CEILING,
    "ctx_fetch": TOOL_OUTPUT_CEILING,   # frozen cm face: no inner cap BY DESIGN
    "read_file": 40_000,                # == read_file.READ_FILE_MAX_CEILING
    "get_config": 40_000,               # prompt (20k) + seed (~6k) JSON envelope
    "edit_source": 40_000,              # editor view ceiling (same agent core)
    "editor": 40_000,
    "knowledge": 20_000,                # == its inner cap == cost-key authority
}
_WEDGE_DISABLE_LIMIT = 2            # wedges per tool before it is disabled for the session
_TOOL_EXECUTOR = None               # lazily built module-level executor (thread reuse)


def _tool_executor():
    global _TOOL_EXECUTOR
    if _TOOL_EXECUTOR is None:
        _TOOL_EXECUTOR = _cfutures.ThreadPoolExecutor(max_workers=4)
    return _TOOL_EXECUTOR


class _CaptureProxy:
    """Thread-safe stdout/stderr capture proxy (C3 + C1 interplay).

    ``sys.stdout``/``sys.stderr`` are PROCESS-GLOBAL: a ``redirect_stdout``
    running inside a wedged tool thread would keep swallowing the MAIN
    thread's output after the call was abandoned. The proxy starts in
    capture mode; the moment the main thread abandons the call it flips the
    proxy to pass-through (``release()``), so nothing prints into a lost
    buffer afterwards. Non-wedge calls release the proxy naturally in the
    thread's own ``finally`` (tool prints stay merged, C3 semantics).
    """

    def __init__(self, real):
        self._real = real
        self._buf = io.StringIO()
        self._capture = True          # flipped by release(): main thread ONLY

    def write(self, s):
        if self._capture:
            try:
                self._buf.write(s)
            except Exception:                       # noqa: BLE001 -- never fail the tool on capture
                try:
                    self._real.write(s)
                except Exception:                   # noqa: BLE001 -- last resort: drop
                    pass
        else:
            try:
                self._real.write(s)
            except Exception:                       # noqa: BLE001
                pass
        return len(s)

    def flush(self):
        try:
            self._real.flush()
        except Exception:                           # noqa: BLE001
            pass

    def isatty(self):
        try:
            return bool(self._real.isatty())
        except Exception:                           # noqa: BLE001
            return False

    def value(self) -> str:
        return self._buf.getvalue()

    def release(self):
        self._capture = False


def _run_captured(fn, tool_input, proc_out, proc_err):
    """Run ONE tool function with stdout/stderr captured (C3).

    Runs INSIDE the executor thread through PRE-CONSTRUCTED proxies (main
    thread owns them, so an abandoned call can ALWAYS flip them back; see
    the ``_CaptureProxy`` docstring). Returns ``(result, proc_out, proc_err)``.
    """
    try:
        with contextlib.redirect_stdout(proc_out), contextlib.redirect_stderr(proc_err):
            return (fn(**tool_input), proc_out, proc_err)
    except BaseException as e:                       # noqa: BLE001 -- the loop classifies below
        return (e, proc_out, proc_err)
    finally:
        # natural release in the normal path; a wedged call relies on the
        # main thread's release() (abandon = proxy becomes pass-through)
        proc_out.release()
        proc_err.release()


def _audit_text(proxy) -> "str | None":
    """Captured text of one released proxy (None when nothing was printed)."""
    try:
        return proxy.value() or None
    except Exception:                               # noqa: BLE001
        return None


def _dispatch_precheck(tool_name, tool_input):
    """Validate declared source-edit calls before entering tool code."""
    if tool_name != "edit_source":
        return None
    if not isinstance(tool_input, dict):
        return "Error: edit_source input must be an object"
    command = tool_input.get("command")
    path = tool_input.get("path")
    if command not in {"create", "str_replace", "insert", "undo_edit", "view"}:
        return "Error: edit_source command is invalid"
    if not isinstance(path, str) or not path.strip():
        return "Error: edit_source requires a non-empty string path"
    if command == "str_replace" and not isinstance(tool_input.get("old_str"), str):
        return "Error: edit_source str_replace requires old_str"
    if command == "insert" and not isinstance(tool_input.get("insert_line"), int):
        return "Error: edit_source insert requires integer insert_line"
    if command == "create" and not isinstance(tool_input.get("file_text"), str):
        return "Error: edit_source create requires file_text"
    return None


# The tool-call ENVELOPE is a protocol, not a tool parameter. These aliases are
# frozen framework-side: every role/tool shares the same envelope grammar, and
# an evolved tool must not be able to redefine it.
ENVELOPE_ALIASES = ("input", "arguments", "args")
_RESERVED_ENVELOPE_KEYS = frozenset(("tool_name", "tool_input", "response",
                                     *ENVELOPE_ALIASES))


def _entry_schema(entry):
    """Canonical schema for dispatch checks.

    Tools declare either a JSON-Schema ``input_schema`` or the registry-style
    ``params_schema`` mapping (write_file uses the latter).  For the mapping
    form the FUNCTION SIGNATURE supplies required/default information -- the
    mapping itself only names properties (and often omits "optional").
    """
    info = entry.get("info") if isinstance(entry, dict) else None
    schema = info.get("input_schema") if isinstance(info, dict) else None
    if isinstance(schema, dict):
        if isinstance(schema.get("properties"), dict):
            return schema
        # Malformed/partial JSON schema: do NOT infer required names from the
        # signature -- the historical P-b contract is skip-and-let-TypeError.
        return {"type": "object", "properties": {}, "required": []}
    params = info.get("params_schema") if isinstance(info, dict) else None
    if schema is None and params is None:
        # No declared schema: preserve the documented P-b contract -- skip the
        # presence check and let the tool's own TypeError be the backstop.
        return {"type": "object", "properties": {}, "required": []}
    if schema is not None and not isinstance(schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    props = params if isinstance(params, dict) else {}
    required: List[str] = []
    fn = entry.get("function") if isinstance(entry, dict) else None
    try:
        sig = inspect.signature(fn)
        for param in sig.parameters.values():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            if param.default is inspect.Parameter.empty:
                required.append(param.name)
    except (TypeError, ValueError):
        pass
    return {"type": "object", "properties": props, "required": required}


def _normalize_key(text: str) -> str:
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def _param_aliases(entry) -> Dict[str, str]:
    """Tool-owned parameter aliases (never protocol aliases)."""
    info = entry.get("info") if isinstance(entry, dict) else None
    raw = info.get("param_aliases") if isinstance(info, dict) else None
    if not isinstance(raw, dict):
        return {}
    schema = _entry_schema(entry)
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    out: Dict[str, str] = {}
    for src, dst in raw.items():
        if not isinstance(src, str) or not isinstance(dst, str):
            continue
        if src in _RESERVED_ENVELOPE_KEYS or dst in _RESERVED_ENVELOPE_KEYS:
            continue
        if src in props or dst not in props:
            continue
        out[src] = dst
    return out


def _apply_param_aliases(entry, tool_input):
    """Map declared aliases to canonical names; return (input, audit)."""
    if not isinstance(tool_input, dict):
        return tool_input, {}
    aliases = _param_aliases(entry)
    if not aliases:
        return tool_input, {}
    out = dict(tool_input)
    used: Dict[str, str] = {}
    for src, dst in aliases.items():
        if src not in out:
            continue
        if dst not in out:
            out[dst] = out.pop(src)
            used[src] = dst
        else:
            # canonical value already present: the alias is redundant and
            # must not become an unexpected kwarg.
            out.pop(src, None)
    return out, ({"param_alias_used": used} if used else {})


def _required_missing(entry, tool_input):
    """Generic required-parameter presence check (P-b, dispatch level).

    Uses the canonical ``_entry_schema`` (input_schema OR params_schema +
    function signature), so the check is not silently disabled for tools whose
    registry metadata uses the legacy mapping form.  Presence only: an
    unvalidated schema must not reject a call the tool itself would accept.
    """
    schema = _entry_schema(entry)
    req = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(req, list):
        return []
    given = tool_input if isinstance(tool_input, dict) else {}
    return [k for k in req if isinstance(k, str) and k not in given]


def _diagnose_tool_input(tool_name, tool_input, entry, missing):
    """Bounded, schema-driven hint for a rejected call.

    Only KEY/TYPE/ENUM facts; never echoes content.  The mechanism exists
    because a bare "missing path, content" left the model guessing whether the
    envelope key or a parameter name was wrong (field round: 206 such errors,
    only 16% corrected on the next call).
    """
    schema = _entry_schema(entry)
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    given = tool_input if isinstance(tool_input, dict) else {}
    parts: List[str] = []
    if not isinstance(tool_input, dict):
        parts.append(f"input must be an object, got {type(tool_input).__name__}")
        given = {}
    unknown = [str(k) for k in given if str(k) not in props]
    if missing:
        for req in missing:
            req_norm = _normalize_key(req)
            candidates = []
            for key in unknown:
                key_norm = _normalize_key(key)
                if key_norm == req_norm:
                    candidates.append(key)
                elif req_norm and (key_norm.startswith(req_norm)
                                   or key_norm.endswith(req_norm)
                                   or req_norm in key_norm):
                    candidates.append(key)
            if candidates:
                parts.append(f'received "{candidates[0]}"; did you mean "{req}"?')
    # Enum hints are advisory only (the tool/owner still decides); they never
    # change dispatch behavior or reject a value the tool would accept.
    for key, value in given.items():
        prop = props.get(str(key)) if isinstance(props, dict) else None
        allowed = prop.get("enum") if isinstance(prop, dict) else None
        if not isinstance(allowed, list) or not allowed:
            continue
        if value not in allowed:
            shown = str(value)[:60]
            parts.append(f'"{key}" value {shown!r} is not one of: '
                         + ", ".join(str(a) for a in allowed[:8]))
    if not parts:
        return ""
    text = "Hint: " + " ".join(parts)
    return text[:600]


def process_tool_call(tools_dict, tool_name, tool_input, timeout_s=None):
    """Execute one tool call with the dispatch-level safety net.

    Returns ``(tool_output_text, audit)``. ``audit`` carries the structured
    facts the tool loop records into the trajectory (nothing here is silent):

    - ``wedged`` / ``wedge_limit`` / ``tool_disabled`` -- C1 timeouts and the
      per-tool breaker;
    - ``dispatch_rejected``                        -- input refused BEFORE tool
      code (edit_source declared-input checks / missing required params, P-b);
    - ``truncated`` / ``original_chars``             -- C2 central cap;
    - ``tool_stdout`` / ``tool_stderr``              -- C3 captured output
      (stderr means the tool escaped its own error handling; audit-only).

    Contexts (AccessContext / PlanContext / ...) are SEEDED explicitly: tools
    read their session state via contextvars, and a bare executor thread would
    start with an empty context and break every context-dependent tool.
    """
    timeout_s = int(timeout_s or _TOOL_CALL_TIMEOUT_S)
    if tool_name not in tools_dict:
        return f"Error: Tool '{tool_name}' not found", {}
    entry = tools_dict[tool_name]
    tool_input, alias_audit = _apply_param_aliases(entry, tool_input)
    denied = _dispatch_precheck(tool_name, tool_input)
    if denied:
        audit = {"dispatch_rejected": True, **alias_audit}
        hint = _diagnose_tool_input(tool_name, tool_input, entry, [])
        if hint:
            denied = f"{denied}\n{hint}"
            audit["tool_arg_hint"] = hint
        return denied, audit
    meta = entry.setdefault("_meta", {})
    if meta.get("wedges", 0) >= _WEDGE_DISABLE_LIMIT:
        return (f"Error: tool '{tool_name}' is DISABLED for this session: it wedged "
                f"{meta['wedges']} time(s). Fix the tool's hang cause before retrying "
                f"(or use another tool to make progress).", {"tool_disabled": True})

    # P-b: refuse calls missing their declared REQUIRED params before any tool
    # code runs (uniform message instead of the raw TypeError fallback).
    missing = _required_missing(entry, tool_input)
    if missing:
        hint = _diagnose_tool_input(tool_name, tool_input, entry, missing)
        text = (f"Error: tool '{tool_name}' is missing required parameter(s): "
                f"{', '.join(missing)}")
        audit = {"dispatch_rejected": True, **alias_audit}
        if hint:
            text = f"{text}\n{hint}"
            audit["tool_arg_hint"] = hint
        return text, audit

    fn = entry["function"]
    ctx = contextvars.copy_context()
    # proxies are built HERE (main thread) so an abandoned call can always
    # flip them back -- even if the executor thread has not started yet
    proc_out, proc_err = _CaptureProxy(sys.stdout), _CaptureProxy(sys.stderr)
    try:
        fut = _tool_executor().submit(ctx.run, _run_captured, fn,
                                      dict(tool_input or {}), proc_out, proc_err)
        result, out_proxy, err_proxy = fut.result(timeout=timeout_s)
    except _cfutures.TimeoutError:
        # the call thread keeps running -- its capture proxies MUST stop
        # swallowing the main thread's output immediately
        proc_out.release()
        proc_err.release()
        if os.environ.get("GAN_SECURE_CAPABILITY_HOLDER") == "1":
            os._exit(124)
        meta["wedges"] = meta.get("wedges", 0) + 1
        wedged, limit = meta["wedges"], _WEDGE_DISABLE_LIMIT
        if wedged >= limit:
            return (f"Error: tool '{tool_name}' exceeded {timeout_s}s ({wedged}/{limit} "
                    f"wedges) and is now DISABLED for this session.",
                    {"wedged": wedged, "wedge_limit": limit})
        return (f"Error: tool '{tool_name}' exceeded the {timeout_s}s call budget and was "
                f"abandoned ({wedged}/{limit}); the call may still be running in the "
                f"background. Make progress with other tools.",
                {"wedged": wedged, "wedge_limit": limit})
    if isinstance(result, BaseException):
        return (f"Error executing tool '{tool_name}': {result}",
                {"tool_stdout": _audit_text(out_proxy), "tool_stderr": _audit_text(err_proxy)})

    audit = dict(alias_audit)
    printed = _audit_text(out_proxy)
    errd = _audit_text(err_proxy)
    if printed:
        result = f"{result}\n-- tool stdout (captured) --\n{printed}"
        audit["tool_stdout"] = printed
    if errd:
        audit["tool_stderr"] = errd

    text = result if isinstance(result, str) else str(result)
    cap = _TOOL_OUTPUT_CAPS.get(tool_name, _TOOL_OUTPUT_CAP)
    if len(text) > cap:
        audit["truncated"] = True
        audit["original_chars"] = len(text)
        text = _outer_clip(text, cap)
    return text, audit


def _outer_clip(text: str, cap: int) -> str:
    """Outer-layer cut + budget marker, in ONE place (guard-testable).

    The marker token differs from the tools' inner ``[clipped: ...]`` so an
    audit can attribute which layer fired; the advice line is deliberately
    NEUTRAL — the task child has no ``read_file``/``grep`` (its surfaces are
    editor/bash/knowledge), and roles reach big content through
    ``read_trajectory``/``ctx_fetch`` instead of re-reading files.
    """
    return (text[:cap]
            + f"\n...[{_OUTER_TAG}: showing first {cap} of {len(text)} chars "
              f"(budget {cap}); re-issue with a narrower window "
              f"(max_chars/view_range/grep pattern) where supported]")

def get_tooluse_prompt(tool_infos=[]):
    """
    Get the prompt for using the available tools.
    """
    # If no tools are available, return an empty string
    if not tool_infos or len(tool_infos) == 0:
        return ""
    # Create the prompt
    tools_available = [str(tool_info) for tool_info in tool_infos]
    tools_available = '\n\n'.join(tools_available) if tools_available else 'None'
    tooluse_prompt = """Here are the available tools:
```
{tools_available}
```

Use only one tool (if needed) in this format:
<json>
{{
    "tool_name": ...,
    "tool_input": ...
}}
</json>

ONLY USE ONE TOOL PER RESPONSE, AND STRICTLY FOLLOW THE FORMAT OF TOOL_NAME AND TOOL_INPUT ABOVE.
DO NOT HALLUCINATE OR MAKE UP ANYTHING.
""".format(tools_available=tools_available)
    return tooluse_prompt.strip()

def _json_block_truncated(response):
    """Real-truncation evidence for the output-context retry.

    The last ``<json>`` block must be MISSING its closing tag, or end with
    unconsumed OPEN braces. A closed block with extra closers / a broken
    string is MALFORMED, not truncated -- the malformed-feedback path owns
    it (field lesson from the polyglot round 2026-10-28,
    go__kindergarten-garden: the old len>=2000 heuristic looped 'Output
    context exceeded' on a closed-but-unparseable block until the question
    produced a BLANK patch; both paths are bounded now).
    """
    last = response.rfind("<json>")
    if last == -1:
        return False
    tail = response[last:]
    end = tail.find("</json>")
    if end == -1:
        return True                       # never closed -> truncated
    depth = 0
    in_str = False
    esc = False
    for ch in tail[:end]:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    # depth > 0: the parser ran out of input with open braces (missing
    # closers) -> truncated. depth <= 0 (incl. extra closers / a broken
    # string inside a closed tag) -> MALFORMED, not truncated: a different
    # error message applies, and both paths are bounded now.
    return depth > 0

_CTX_RETRY_LIMIT = 5   # consecutive output-truncation retries before forced summary

def should_retry_tool_use(response, tool_uses=None):
    """
    Check if the response attempts to use a tool,
    but ran out of output context.
    """
    # If there are tool uses, we don't need to check for retry
    if tool_uses is not None and len(tool_uses) > 0:
        return False

    # Find positions of the markers
    json_pos = response.find("<json>")
    tool_name_pos = response.find("tool_name")
    tool_input_pos = response.find("tool_input")

    # The response TRIED to call a tool; only real truncation evidence
    # (unclosed json / unbalanced tail) justifies the output-context retry.
    # A closed-but-malformed block takes the malformed path instead -- the
    # old len>=2000 gate mislabeled that case and looped retries.
    if (
        json_pos != -1
        and tool_name_pos != -1
        and tool_input_pos != -1
        and json_pos < tool_name_pos < tool_input_pos
    ):
        return _json_block_truncated(response)

    # No retry
    return False

_NULL_WORDS = {"", "null", "none", "nil", "n/a", "na", "nan", "undefined",
               "未指定", "无"}


def _nullish(value):
    """True when a value carries no usable content.

    Covers JSON null, a missing key (the caller passes ``.get``), empty
    strings/containers, and the bare null-synonym words models emit instead
    of null (case-insensitive, stripped). Numbers/bools/dicts with content
    are NOT nullish.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _NULL_WORDS
    if isinstance(value, (dict, list, tuple)):
        return len(value) == 0
    return False


def _extract_envelope(payload):
    """Return ``(tool_input, source)`` from one parsed call object.

    The envelope is FROZEN protocol: accept the historical aliases and the
    "arguments at top level" slip, but never interpret a tool-specific
    parameter here.  Source is recorded so the trajectory can distinguish a
    canonical call from a repaired one.
    """
    if not isinstance(payload, dict):
        return {}, "empty"
    raw = payload.get("tool_input")
    if not _nullish(raw):
        return raw, "tool_input"
    for key in ENVELOPE_ALIASES:
        value = payload.get(key)
        if not _nullish(value):
            return value, key
    extras = {k: v for k, v in payload.items()
              if k not in _RESERVED_ENVELOPE_KEYS}
    if extras:
        return extras, "top_level"
    return {}, "empty"


def check_for_tool_uses(response):
    """
    Checks if the response contains one or more tool calls in json code blocks.

    Returns ``(tool_uses_or_None, malformed_count, malformed_reason)`` where
    ``malformed_reason`` names the FIRST malformed block's specific defect
    (or None). Classification of a parsed block (W2, field audit
    small_1030_095410 — ``"tool_name": null`` slipped through the old
    key-presence check and dispatched as tool 'None', burning 7 dead turns):

    - ``tool_name`` and ``tool_input`` both null/absent -> ANSWER payload
      (the documented answer contract), not a call and not malformed;
    - ``tool_name`` null but ``tool_input`` has content  -> a malformed CALL
      attempt (intent without a target): counted, reason carried back for
      the bounded feedback turn;
    - ``tool_name`` present but ``tool_input`` null/absent -> a NORMAL call
      with empty input (no-input tools run; tools with required params get
      the dispatch-level missing-params error, which is more actionable
      than a malformed count).

    Null synonyms: JSON null, missing key, empty string/container, and the
    bare words null/none/nil/n/a/na/nan/undefined (case-insensitive).
    """
    pattern = r'<json>\s*(\{.*?\})\s*</json>'
    matches = re.findall(pattern, response, re.DOTALL)
    tool_uses = []
    malformed = 0
    reason = None

    def _note(block_reason):
        nonlocal malformed, reason
        malformed += 1
        if reason is None:
            reason = block_reason

    for match in matches:
        try:
            tool_use = json.loads(match)
            if not isinstance(tool_use, dict):
                # Non-object JSON is prose/data, never a call attempt.
                continue
            # Format-slip tolerance (first real hit: A6 polyglot task
            # round 2026-10-27): some models nest the tool call INSIDE
            # the answer contract -- <json>{"response": {"tool_name":
            # ..., "tool_input": ...}}</json>. That used to fall through
            # to the answer-payload branch below: the loop ended as a
            # "final answer", prediction extraction failed (response is
            # a dict, not a string), the one no-tools format-repair turn
            # was burned re-asking for text, and the model's real work
            # (the files it tried to write) never landed. Unwrap ONE
            # level and execute the call; string answers are untouched.
            resp = tool_use.get('response')
            if isinstance(resp, dict):
                name = resp.get('tool_name')
                if not _nullish(name):
                    inp, src = _extract_envelope(resp)
                    item = {'tool_name': name, 'tool_input': inp}
                    if src != "tool_input":
                        item['input_source'] = src
                    tool_uses.append(item)
                    continue
            name = tool_use.get('tool_name')
            name_null = _nullish(name)
            inp, src = _extract_envelope(tool_use)
            inp_null = _nullish(inp)
            if name_null and inp_null:
                # A block carrying no usable tool_name AND no tool_input is
                # the agent's ANSWER payload (the task template answers as
                # <json>{"response": ...}</json>). Counting it as malformed
                # made the tool loop nag the model until it abandoned its
                # answer format entirely (observed pr4: the final answer
                # "accept" arrived bare, unparsable).
                continue
            if name_null:
                _note('tool_input present but tool_name is null/missing — '
                      'name the tool you intend to call')
                continue
            item = {'tool_name': name,
                    'tool_input': {} if inp_null else inp}
            if src != "tool_input":
                item['input_source'] = src
            tool_uses.append(item)
        except json.JSONDecodeError as e:
            # Field audit smoke_1030_204345 (go__poker): the bare "invalid
            # JSON" reason gave the model nothing to act on -- it re-emitted
            # the byte-identical broken block twice and the loop died on the
            # 3-strike breaker. The exception already knows the defect and
            # its position; carry both into the bounded feedback turn so the
            # model fixes THIS defect instead of guessing (the reason rides
            # the feedback verbatim via `reason_note` below).
            _note(f"invalid JSON: {e.msg} (line {e.lineno} column {e.colno})")
    return (tool_uses if tool_uses else None), malformed, reason

def _emit(logging, trajectory_file, kind, **fields):
    """Emit one structured record (or fall back to plain logging)."""
    if trajectory_file:
        trajectory_log.append(trajectory_file, {"kind": kind, **fields})
    else:
        logging(f"{kind}: {json.dumps(fields, ensure_ascii=False, default=str)[:4000]}")

_REASONING_CAP = 16000  # align with the C2 per-tool output cap semantics

def _cap_text(txt, cap=_REASONING_CAP):
    """Bound an optional long field in the trajectory (head+tail, explicit marker)."""
    if not txt or len(txt) <= cap:
        return txt
    half = cap // 2
    return (txt[:half] + f"\n... [reasoning truncated: {len(txt)} chars total] ...\n" + txt[-half:])

def _output_fields(info):
    """Reasoning-channel fields for an `output` trajectory row.

    The reasoning TEXT is recorded (capped) for audit; `finish_reason` and
    `reasoning_tokens` are counters that ride along on every row. Whether any
    decision surface SEES the reasoning text is decided downstream
    (gan/framework/trajectory.py:_render, default: omitted).
    ``usage`` rides for per-session cost attribution: the cost ledger
    (gan/framework/cost_ledger.py) sums these over a session's output rows,
    with the proxy audit reconciling at the coarser role/outer scope.
    Unavailable counters stay ABSENT, never 0."""
    info = info or {}
    fields = {"reasoning": _cap_text(info.get("reasoning")),
              "finish_reason": info.get("finish_reason"),
              "reasoning_tokens": info.get("reasoning_tokens")}
    usage = info.get("usage")
    if isinstance(usage, dict):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if usage.get(key) is not None:
                fields[key] = usage[key]
    return fields


def _truncation_feedback(info, response, terminal: bool = False) -> str:
    """Model-facing feedback for an output-incomplete response (docs/17 §16.7).

    ONE construction point for the retry turn AND the forced-summary turn --
    two call sites, one f-string (the mirror-drift lesson: separately
    maintained copies drift). The JUDGMENT (should_retry_tool_use /
    _json_block_truncated) is unchanged; only the model-facing ADVICE is
    matrixed on finish_reason, which rides `info` at both call sites:

    - "length": the API itself ruled the response cut by the output limit --
      keep the size attribution verbatim (re-emitting the same content would
      re-cut at the same place; shrinking is the only viable advice).
    - anything else (stop / content_filter / missing): ONE neutral message
      that names the two concrete hypotheses -- most commonly a missing
      closing `</json>` tag with otherwise-complete content, or an unbalanced
      brace/quote -- and requires a COMPLETE block re-emit (a bare `</json>`
      continuation is not capturable: the extractor needs one paired block in
      a single response). Non-attributive response-length line lets the model
      rule the size hypothesis in or out itself (543 chars cannot be a limit
      problem).

    Length is factual only: chars always; completion_tokens when the usage
    block exists -- absent stays absent, never 0 (the _output_fields
    convention).
    """
    fr = (info or {}).get("finish_reason")
    usage = (info or {}).get("usage")
    ctok = usage.get("completion_tokens") if isinstance(usage, dict) else None
    length = f"response length: {len(response or '')} chars"
    if ctok is not None:
        length += f" / {ctok} tokens"
    if fr == "length":
        if terminal:
            return ("Your last attempts were each cut off mid-JSON: "
                    f"the response was too long. ({length}) Do NOT call any "
                    "tool and do NOT paste file contents. Reply with a short "
                    "final answer only.")
        return (f"Error: Output context exceeded. Please try again. ({length})")
    core = ("Error: the tool-call block in your last message was incomplete -- "
            "either the response was cut by the output limit, or the block is "
            "structurally incomplete (most commonly a missing closing `</json>` "
            "tag with the content itself fine, or an unbalanced brace/quote). "
            "Re-emit the COMPLETE <json>...</json> block; keep the content, do "
            "not shorten it based on length alone.")
    if terminal:
        return (core + f" ({length}) Do NOT call any tool and do NOT paste file "
                "contents. Reply with a short final answer only.")
    return core + f" ({length})"


def chat_with_agent(
    msg,
    model,
    msg_history=None,
    logging=print,
    tools_available=[],  # Empty list means no tools, 'all' means all tools
    multiple_tool_calls=False,  # Whether to allow multiple tool calls in a single response
    max_tool_calls=40,  # Maximum number of tool calls allowed in a single response, -1 for unlimited
    single_llm_call=False,  # Terminal one-shot: make exactly ONE LLM call, with
                          # NO tools loaded and NO tool dispatch. Used by the
                          # format-repair turn: a no-tool turn that still parsed
                          # a tool-call envelope used to feed "Tool not found"
                          # back to the model (and, with max_tool_calls=0, loop
                          # without bound). This flag removes the whole channel.
    max_total_tokens=None,  # Reserved cost keys (docs/10 §10): soft per-SESSION
                          # token budget (summed over the session's usage rows).
                          # The call that crosses it still completes; the next
                          # tool turn is replaced by one final no-tools summary
                          # turn (mirrors the max_tool_calls stop). None/<=0
                          # disables (default = pre-C behaviour).
    tools_dir=None,  # Optional custom tools directory (GAN roles use their own toolsets)
    tool_timeout_s=None,  # C1: per-CALL budget in seconds (None -> module default 600).
                          # A wedged tool is abandoned at the call level (its thread
                          # keeps running; a per-tool breaker disables repeat offenders)
                          # instead of hanging the whole session.
    trajectory_file=None,  # Optional structured JSONL trajectory sink
    return_info=False,  # If True, also return {"truncated", "tool_calls",
                        # "repeat_break", "token_budget_exhausted", "total_tokens"}
    tool_repeat_limit: int = 3,  # Anti-thrash: >= this many CONSECUTIVE identical
                          # (tool, input, output) calls ends the session -- identical
                          # input + identical output cannot produce new information.
                          # Each tool's FIRST call is always exempt (a seat's mandatory
                          # eval-points therefore always complete). 0 disables.
    reasoning_effort=None,  # Thinking-intensity knob forwarded to EVERY LLM call
                          # of the session (agent/llm.py contract: low|high|max;
                          # None -> gateway default).
    api_key=None,  # Explicit per-session credential (GAN role proxy token).
                          # Threaded instead of the process-global OPENAI_API_KEY
                          # so concurrent role sessions cannot swap each other's
                          # credentials; None -> ambient env (legacy callers).
    load_report_path=None,  # Explicit sink for the toolset LOAD outcome; None
    cm=None,  # Reserved cost keys (docs/10 §11): an optional CM session object
              # (duck-typed: assemble_turn(msgs, outgoing, tokens_used, budget)
              # -> (history_to_send, msg_to_send); `assemble()` is the
              # direct-form variant for tests/non-chat callers).
              # Wired ONLY by framework callers that built it (loop / task
              # worker); None = pre-D behaviour (no seam at all).
                          # -> $GAN_TOOLS_LOAD_REPORT env fallback (legacy).
    response_format=None,  # Optional fixed-judge JSON constraint, forwarded unchanged.
):
    # One binding covers all call turns below (initial, budget-exhausted,
    # malformed-feedback, repeat-break, tool-result): the knob is per-SESSION
    # config, identical on every turn.
    get_response_fn = partial(get_response_from_llm,
                              reasoning_effort=reasoning_effort, api_key=api_key,
                              **({"response_format": response_format} if response_format is not None else {}))

    # Per-call LLM records (agent/llm.py `llm_call` rows) go to a SIDECAR next
    # to this session's trajectory — never into the trajectory itself (agent
    # read surfaces resolve only the trajectory name; capability-by-existence
    # keeps the sidecar invisible). Same directory => same write root. Redaction
    # is best-effort framework-side: task sandboxes ship without gan/, and the
    # records are content-free by construction, so a missing import is fine.
    llm_sink_token = None
    if trajectory_file:
        _sidecar_path = trajectory_log.llm_calls_sidecar(trajectory_file)

        def _llm_call_sidecar_sink(record):
            try:
                from gan.framework.trajectory import redact_record
                record = redact_record(record)
            except Exception:  # noqa: BLE001 -- content-free rows; never fatal
                pass
            trajectory_log.append(_sidecar_path, record)

        llm_sink_token = set_llm_call_sink(_llm_call_sidecar_sink)
    # Reserved cost keys (docs/10 §10): per-SESSION token accumulator over the
    # usage counters every `output` row already carries (phase A). The soft
    # stop mirrors the tool-budget stop: the call that CROSSES the budget still
    # happens (there is no mid-call preemption); the NEXT tool turn is not
    # started and one final no-tools summary turn closes the session. Generic
    # mechanism, no GAN semantics: None (default) keeps today's behaviour.
    tokens_used = 0
    token_budget_exhausted = False
    # Usage split (docs/19 §12.25): per-provider-reported counters summed
    # alongside the total. None-initialized — a counter the provider never
    # reports stays ABSENT from the reader output (never 0), the same rule
    # the per-row `_output_fields` follow.
    _usage_parts = {"input_tokens": None, "output_tokens": None,
                    "reasoning_tokens": None}

    # Live meter source for the CM session (docs/10 §11.5): the chat loop owns
    # the authoritative running totals, so it hands the session a reader
    # closure over them instead of letting the meter keep a second counter.
    # Reader contract (gan/framework/cm/session.py): keys tokens_used / budget
    # / tool_calls / wallclock_s plus the optional input/output/reasoning
    # split, all optional, 实付口径 (proxy usage sums).
    cm_started = time.time()
    cm_token = None

    def _cm_usage_reader():
        out = {"tokens_used": tokens_used,
               "tool_calls": num_tool_calls,
               "wallclock_s": round(time.time() - cm_started, 1)}
        for field, part in _usage_parts.items():
            if part is not None:
                out[field] = part
        # budget_armed must be EXPLICIT in both states (no-silent-fail rule):
        # a missing "budget" key alone reads as "a budget exists somewhere
        # else" — it does not; unset means NO token soft stop for this run
        # (only tool-call caps and the time walls constrain it). The cap is
        # runtime-enforced; this meter only reports it (§12.25: the usage
        # face plans nothing, it shows the dial).
        out["budget_armed"] = isinstance(max_total_tokens, int) and max_total_tokens > 0
        if out["budget_armed"]:
            out["budget"] = max_total_tokens
        return out

    def _counting_llm(**kwargs):
        nonlocal tokens_used
        # Context-management seam (docs/10 §11 D4): the SINGLE assembly point
        # every LLM call passes through. The seam returns shallow COPIES for
        # sending; the canonical history object stays raw (双记: raw rows +
        # per-turn cm_view events). Any seam failure degrades to the raw
        # view (fail-open) -- the session must survive its policy.
        raw_history = kwargs.get("msg_history")
        raw_msg = kwargs.get("msg")
        n_viewed = 0
        # F3 (docs/19 §12.42): "the seam was APPLIED" and "how many entries
        # the sent view carried" are two different facts. ``n_viewed`` is
        # ONLY the offset into the client's rebuilt history (the client
        # constructs ``hist = sent_history + [user, assistant]``, so
        # ``hist[n_viewed:]`` is exactly the appended pair for ANY view
        # length, including 0). ``seam_applied`` is the boolean: an EMPTY
        # view is legitimate (a named assembly may return []) and must still
        # rebuild the canonical history, or the whole prior conversation is
        # silently replaced.
        seam_applied = False
        if cm is not None:
            try:
                send_history, send_msg = cm.assemble_turn(
                    list(raw_history or []), raw_msg or "",
                    tokens_used=tokens_used,
                    budget=(max_total_tokens
                            if isinstance(max_total_tokens, int)
                            and max_total_tokens > 0 else None))
                n_viewed = len(send_history)
                kwargs["msg_history"] = send_history
                kwargs["msg"] = send_msg
                seam_applied = True
            except Exception as e:  # noqa: BLE001 -- fail-open
                logging(f"[cm] seam degraded to raw view: {e}")
        response, hist, info = get_response_fn(**kwargs)
        usage = (info or {}).get("usage") or {}
        total = usage.get("total_tokens")
        if isinstance(total, (int, float)):
            tokens_used += int(total)
        for field, key in (("input_tokens", "prompt_tokens"),
                           ("output_tokens", "completion_tokens"),
                           ("reasoning_tokens", "reasoning_tokens")):
            v = usage.get(key)
            if isinstance(v, (int, float)):
                _usage_parts[field] = (_usage_parts[field] or 0) + int(v)
        if cm is not None and seam_applied and isinstance(info, dict) \
                and isinstance(info.get("sent"), dict):
            # SEND FACT (docs/19 §12.54-C): what the client ACTUALLY put on the
            # wire, compared by the session against what its render claimed.
            # Audit only -- a comparison failure must never break the call.
            try:
                cm.note_send_fact(info["sent"])
            except Exception as e:  # noqa: BLE001
                logging(f"[cm] send fact not recorded: {e}")
        if cm is not None and seam_applied and isinstance(hist, list):
            # keep the CANONICAL (raw) history: the seam's copies were only
            # for sending; the user turn is rebuilt RAW, the assistant reply
            # is raw by construction (LLM output). ``content``-keyed — the
            # single carrier (docs/19 §12.54-B); ``_cm_sent`` is the send
            # projection and must never survive into the canonical, so it is
            # stripped here as well (defence in depth: the client already
            # consumed it).
            # ``seam_applied`` (NEVER ``n_viewed``) gates this: a legal empty
            # view has offset 0, so ``hist[0:]`` is the appended pair and
            # ``raw_history + that`` preserves the prior conversation.
            # ``raw_msg`` is the AS-SENT user turn (it includes the per-turn
            # tool-use header by design; canonical never stores view
            # artifacts such as the dedup marker).
            try:
                new_entries = list(hist[n_viewed:])
                if new_entries and isinstance(new_entries[0], dict) \
                        and new_entries[0].get("role") == "user":
                    new_entries[0] = {"role": "user", "content": raw_msg}
                rebuild = []
                for entry in (list(raw_history or []) + new_entries):
                    if isinstance(entry, dict) and "_cm_sent" in entry:
                        entry = {k: v for k, v in entry.items()
                                 if k != "_cm_sent"}
                    rebuild.append(entry)
                hist = rebuild
            except Exception:  # noqa: BLE001 -- history shapes vary
                pass
        return response, hist, info

    # Construct message
    if msg_history is None:
        msg_history = []
    new_msg_history = msg_history
    num_tool_calls = 0
    truncated = False

    try:
        if single_llm_call:
            # One request, one reply, then return. Do NOT load tools, parse a
            # tool-call block, dispatch it, or append a feedback turn: a repair
            # turn's only job is to restate the final answer in the required
            # envelope. Returning the raw reply lets the caller's extractor
            # decide whether the repair succeeded.
            _emit(logging, trajectory_file, "input", text=msg)
            response, new_msg_history, info = _counting_llm(
                msg=msg,
                model=model,
                msg_history=new_msg_history,
            )
            _emit(logging, trajectory_file, "output", text=response,
                  **_output_fields(info))
            if return_info:
                return new_msg_history, {
                    "truncated": False, "tool_calls": 0, "repeat_break": False,
                    "token_budget_exhausted": False,
                    "total_tokens": (tokens_used if tokens_used else None)}
            return new_msg_history

        # Load all tools
        all_tools = load_tools(logging=logging, names=tools_available,
                               tools_dir=tools_dir, report_path=load_report_path)
        tools_dict = {tool['info']['name']: tool for tool in all_tools}
        system_msg = f"{get_tooluse_prompt([tool['info'] for tool in all_tools])}\n\n"
        if cm is not None:
            # The seam learns the per-turn header (dedup target) and binds
            # itself for ctx_* tools (contextvar; process_tool_call copies it
            # into the dispatch threads). The live meter reader rides the same
            # wiring: ctx_usage reads THIS chat run's authoritative totals
            # instead of an empty snapshot (docs/10 §11.5).
            try:
                cm.set_system_prefix(system_msg)
                if hasattr(cm, "usage_reader"):
                    cm.usage_reader = _cm_usage_reader
                cm_token = cm.activate()
            except Exception as e:  # noqa: BLE001 -- advisory wiring
                logging(f"[cm] session wiring degraded: {e}")

        # Call API
        _emit(logging, trajectory_file, "runtime_config", version=1,
              max_total_tokens=max_total_tokens, max_tool_calls=max_tool_calls,
              loaded_tools=sorted(tools_dict))
        _emit(logging, trajectory_file, "input", text=msg)
        response, new_msg_history, info = _counting_llm(
            msg=system_msg + msg,
            model=model,
            msg_history=new_msg_history,
        )
        _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))

        # Tool use
        tool_uses, malformed, malformed_reason = check_for_tool_uses(response)
        # First-turn no-op guard: a reasoning model sometimes ANNOUNCES its
        # plan in prose and stops without emitting any tool-call block
        # (observed 3/10 role self-improve sessions: "I'll start by reading
        # ..."), which the loop can only treat as a final answer -- the session
        # ends having done nothing, silently. With a toolset available, give
        # exactly ONE bounded feedback turn asking for a real call or an
        # explicit final answer (same pattern as the malformed-JSON feedback
        # below). Later prose responses are legitimate session endings and are
        # NOT retried; sessions without a toolset are unaffected.
        if all_tools and not tool_uses and "<json>" not in response and not malformed:
            _emit(logging, trajectory_file, "tool_output", tool="<no_tool_call>",
                  output="first response announced intent but emitted no tool call; "
                         "one feedback turn issued")
            response, new_msg_history, info = _counting_llm(
                msg=(system_msg + "\n\n# No tool call emitted\n"
                     "Your previous message described an intention but contained NO "
                     "tool call, so nothing happened. Either emit the tool call now "
                     "as a <json> block with tool_name and tool_input, or, if you are "
                     "done, reply with your final answer (which ends the session)."),
                model=model,
                msg_history=new_msg_history,
            )
            _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))
            tool_uses, malformed, malformed_reason = check_for_tool_uses(response)
        retry_tool_use = should_retry_tool_use(response, tool_uses)
        malformed_feedback = 0
        _last_fp = None
        _repeat_count = 0
        repeat_break = False
        _ctx_retry_count = 0
        while tool_uses or retry_tool_use or malformed:
            # Reserved cost keys (docs/10 §10): per-session token soft stop,
            # checked BEFORE the next tool turn is started (the call that
            # crossed the budget already completed; its usage stays in the
            # trajectory rows -- 实付口径, never rolled back).
            if max_total_tokens is not None and max_total_tokens > 0 \
                    and tokens_used >= max_total_tokens:
                logging("Error: Token budget reached; requesting final summary.")
                token_budget_exhausted = True
                _emit(logging, trajectory_file, "token_budget_stop",
                      tokens_used=tokens_used, budget=max_total_tokens)
                try:
                    response, new_msg_history, info = _counting_llm(
                        msg=(system_msg + "\n\n# Token budget exhausted\n"
                             "Do NOT call any tool. Provide your final answer/summary now."),
                        model=model,
                        msg_history=new_msg_history,
                    )
                    _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))
                except Exception as e:
                    logging(f"Error during final summary turn: {e}")
                break
            # Check for max tool calls
            if max_tool_calls > 0 and num_tool_calls >= max_tool_calls:
                _emit(logging, trajectory_file, "tool_budget_stop",
                      tool_calls=num_tool_calls, budget=max_tool_calls)
                # Do NOT end on a half-executed tool call: give the model one
                # final turn (no tools) to summarise what it learned.
                logging("Error: Maximum number of tool calls reached; requesting final summary.")
                truncated = True
                # The stop RECORD, mirroring token_budget_stop / tool_repeat_break.
                # Without it the fact "a cap ended this session" existed only in
                # this process (and task_agent drops last_run_info), so
                # `cost.truncation` had nothing to read and used delivery
                # coverage instead (docs/20 §6.16).
                _emit(logging, trajectory_file, "tool_budget_stop",
                      tool_calls=num_tool_calls, cap=max_tool_calls)
                try:
                    response, new_msg_history, info = _counting_llm(
                        msg=(system_msg + "\n\n# Tool budget exhausted\n"
                             "Do NOT call any tool. Provide your final answer/summary now."),
                        model=model,
                        msg_history=new_msg_history,
                    )
                    _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))
                except Exception as e:
                    logging(f"Error during final summary turn: {e}")
                break

            # A-level sweep: malformed tool-call JSON used to vanish silently;
            # give the model one bounded structured feedback turn so it can
            # self-correct (never unbounded: capped rounds, still subject to
            # the tool budget check above).
            if tool_uses is None and malformed and malformed_feedback < 2:
                malformed_feedback += 1
                reason_note = f" ({malformed_reason})" if malformed_reason else ""
                logging(f"Error: {malformed} malformed tool-call JSON block(s) "
                        f"ignored{reason_note}.")
                _emit(logging, trajectory_file, "tool_output", tool="<malformed_json>",
                      output=f"{malformed} malformed tool-call JSON block(s) ignored{reason_note}")
                feedback = (f"Error: {malformed} tool-call JSON block(s) in your "
                            f"last message were malformed{reason_note} and were "
                            f"IGNORED. Either re-issue the call with valid JSON "
                            f'("tool_name": "...", "tool_input": {{...}}) or stop '
                            f"calling tools and give your final answer now.")
                response, new_msg_history, info = _counting_llm(
                    msg=(system_msg + "\n\n" + feedback),
                    model=model, msg_history=new_msg_history)
                _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))
                tool_uses, malformed, malformed_reason = check_for_tool_uses(response)
                retry_tool_use = should_retry_tool_use(response, tool_uses)
                continue
            if tool_uses is None and malformed:
                logging("Error: repeated malformed tool-call JSON; ending tool loop.")
                break

            tool_msgs = []

            # Process tool uses
            if tool_uses:
                tool_uses = tool_uses if multiple_tool_calls else tool_uses[:1]
                for tool_use in tool_uses:
                    tool_name = tool_use['tool_name']
                    tool_input = tool_use['tool_input']
                    call_fields = {"tool": tool_name, "input": tool_input}
                    if tool_use.get("input_source"):
                        call_fields["input_source"] = tool_use["input_source"]
                    _emit(logging, trajectory_file, "tool_call", **call_fields)
                    tool_output, tool_audit = process_tool_call(
                        tools_dict, tool_name, tool_input, timeout_s=tool_timeout_s)
                    if tool_audit.get("param_alias_used"):
                        _emit(logging, trajectory_file, "tool_param_alias_used",
                              tool=tool_name,
                              aliases=tool_audit["param_alias_used"])
                    if tool_audit.get("tool_arg_hint"):
                        _emit(logging, trajectory_file, "tool_arg_hint",
                              tool=tool_name, hint=tool_audit["tool_arg_hint"])
                    num_tool_calls += 1
                    # A dispatched call resets the output-incomplete retry
                    # counter (docs/17 §16.7): "consecutive" is literal -- a
                    # recovered session between failures must not inherit the
                    # earlier strikes toward the 5-strike forced summary.
                    _ctx_retry_count = 0
                    if tool_audit.get("wedged"):
                        _emit(logging, trajectory_file, "tool_wedged", tool=tool_name,
                              wedged=tool_audit["wedged"], wedge_limit=tool_audit["wedge_limit"])
                    if tool_audit.get("tool_disabled"):
                        _emit(logging, trajectory_file, "tool_disabled", tool=tool_name)
                    if tool_audit.get("truncated"):
                        _emit(logging, trajectory_file, "tool_output_truncated", tool=tool_name,
                              original_chars=tool_audit["original_chars"])
                    if tool_audit.get("tool_stdout"):
                        _emit(logging, trajectory_file, "tool_stdout", tool=tool_name,
                              text=str(tool_audit["tool_stdout"])[:2000])
                    if tool_audit.get("tool_stderr"):
                        _emit(logging, trajectory_file, "tool_stderr", tool=tool_name,
                              text=str(tool_audit["tool_stderr"])[:2000])
                    _emit(logging, trajectory_file, "tool_output", tool=tool_name,
                          output=str(tool_output))
                    # Anti-thrash breaker: identical (tool, input, output) in a row
                    # cannot produce new information. State-changing re-verification
                    # is exempt automatically -- a changed workspace changes the
                    # output hash, which resets the counter.
                    _fp = (tool_name,
                           json.dumps(tool_input, sort_keys=True, ensure_ascii=False,
                                      default=str),
                           str(tool_output))
                    if _fp == _last_fp:
                        _repeat_count += 1
                    else:
                        _last_fp = _fp
                        _repeat_count = 1
                    if tool_repeat_limit > 0 and _repeat_count >= tool_repeat_limit:
                        logging("Error: identical tool call repeated "
                                f"{_repeat_count}x with the same result; ending session.")
                        _emit(logging, trajectory_file, "tool_repeat_break",
                              tool=tool_name, repeats=_repeat_count)
                        truncated = True
                        repeat_break = True
                        try:
                            response, new_msg_history, info = _counting_llm(
                                msg=(system_msg + "\n\n# Repeated identical tool call\n"
                                     "The same tool call (same input) returned the same "
                                     f"result {_repeat_count} times in a row. The result "
                                     "will not change unless the state changes. Do NOT "
                                     "call any tool. Provide your final answer/summary "
                                     "now."),
                                model=model, msg_history=new_msg_history)
                            _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))
                        except Exception as e:
                            logging(f"Error during final summary turn: {e}")
                        tool_uses, malformed = None, 0
                        retry_tool_use = False
                        break
                    tool_msg = f'''<json>
    {{
        "tool_name": "{tool_name}",
        "tool_input": {tool_input},
        "tool_output": "{tool_output}"
    }}
    </json>'''.strip()
                    tool_msgs.append(tool_msg)

            # Check for retry
            if repeat_break:
                break
            if retry_tool_use:
                _ctx_retry_count += 1
                if _ctx_retry_count >= _CTX_RETRY_LIMIT:
                    # Consecutive-truncation breaker (field lesson from the
                    # polyglot round 2026-10-28, go__kindergarten-garden: the
                    # same long-file write retried until the question budget
                    # died and the prediction came back BLANK). Force a short
                    # final-summary turn and record the no_answer outcome;
                    # the session ends cleanly either way.
                    logging(f"Error: Output context exceeded {_ctx_retry_count}x "
                            f"in a row; forcing final summary.")
                    _info = info or {}
                    _usage = _info.get("usage") or {}
                    _emit(logging, trajectory_file, "no_answer",
                          consecutive_truncations=_ctx_retry_count,
                          finish_reason=_info.get("finish_reason"),
                          completion_tokens=_usage.get("completion_tokens"))
                    try:
                        response, new_msg_history, info = _counting_llm(
                            msg=(system_msg + "\n\n"
                                 "# Output context exceeded repeatedly\n"
                                 + _truncation_feedback(info, response,
                                                        terminal=True)),
                            model=model,
                            msg_history=new_msg_history,
                        )
                        _emit(logging, trajectory_file, "output", text=response,
                              **_output_fields(info))
                    except Exception as e:
                        logging(f"Error during final summary turn: {e}")
                    truncated = True
                    break
                retry_msg = _truncation_feedback(info, response)
                logging(retry_msg)
                tool_msgs.append(retry_msg)

            # Get tool response
            response, new_msg_history, info = _counting_llm(
                msg=system_msg + '\n\n'.join(tool_msgs),
                model=model,
                msg_history=new_msg_history,
            )
            _emit(logging, trajectory_file, "output", text=response, **_output_fields(info))

            # Check for next tool use
            tool_uses, malformed, malformed_reason = check_for_tool_uses(response)
            retry_tool_use = should_retry_tool_use(response, tool_uses)

    except Exception as e:
        logging(f"Error: {str(e)}")
        raise e
    finally:
        # Reset the contextvar bindings: neither the cm session object nor the
        # llm_call sink may leak into whatever runs later on this thread
        # (parallel role sessions reuse threads through the dispatch executor).
        if llm_sink_token is not None:
            reset_llm_call_sink(llm_sink_token)
        if cm_token is not None:
            try:
                cm.deactivate(cm_token)
            except Exception:  # noqa: BLE001 -- contextvar reset must not fail the session
                pass

    if return_info:
        # Preserve the final call's termination facts for callers that need to
        # distinguish an incomplete response from an ordinary parse failure.
        # ``info`` is the last successful LLM call in this session.
        last_info = info if isinstance(info, dict) else {}
        return new_msg_history, {"truncated": truncated, "tool_calls": num_tool_calls,
                                 "repeat_break": repeat_break,
                                 "token_budget_exhausted": token_budget_exhausted,
                                 "total_tokens": (tokens_used if tokens_used else None),
                                 "finish_reason": last_info.get("finish_reason"),
                                 "usage": last_info.get("usage")}
    return new_msg_history

if __name__ == "__main__":
    import sys
    model = sys.argv[1] if len(sys.argv) > 1 else "openai/gpt-4o-mini"
    new_msg_history = chat_with_agent(msg="hello", model=model)
