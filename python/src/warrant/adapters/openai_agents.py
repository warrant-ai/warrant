"""OpenAI Agents SDK adapter for local Python function tools.

Use ``guard.tool`` in place of ``agents.function_tool``. It installs a tool
input guardrail and records after the callable completes, outside the decision
scope. Host approvals, other guardrails and the SDK's failure formatter remain
in charge. Requires ``pip install 'warrantai[openai-agents]'``.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import threading
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, get_origin, get_type_hints

from warrant.adapters._core import AdapterError, EvidenceLog, ToolDecision, blocked_message, evaluate, record
from warrant.client import Warrant

try:
    from agents import RunContextWrapper, ToolGuardrailFunctionOutput, ToolInputGuardrail, function_tool
    from agents.tool_context import ToolContext
except ImportError as exc:  # pragma: no cover
    raise ImportError('the OpenAI Agents SDK adapter needs openai-agents: pip install "warrantai[openai-agents]"') from exc


@dataclass
class _Run:
    evidence: EvidenceLog = field(default_factory=EvidenceLog)
    blocked: Dict[Tuple[str, str], str] = field(default_factory=dict)


def _is_context(annotation: Any) -> bool:
    cls = get_origin(annotation) or annotation
    return isinstance(cls, type) and issubclass(cls, RunContextWrapper)


class WarrantToolGuard:
    def __init__(self, client: Warrant, decisions: Mapping[str, ToolDecision], *,
                 evidence: Callable[[str], bool] = lambda name: True) -> None:
        if not decisions:
            raise ValueError("decisions is empty: name at least one tool whose calls are decisions")
        self._client = client
        self._decisions = dict(decisions)
        self._is_evidence = evidence
        self._lock = threading.RLock()
        self._runs: Dict[int, Tuple[weakref.ReferenceType, _Run]] = {}

    def _run(self, context: ToolContext) -> _Run:
        # In SDK 0.30 ToolContext.from_agent_context shares the run's Usage
        # object across tools/turns. Unlike the application context (which may
        # be reused or None), Usage is allocated per run. Keep only weakly
        # keyed state; verify identity even if an object id is later reused.
        usage = context.usage
        key = id(usage)
        with self._lock:
            existing = self._runs.get(key)
            if existing is not None and existing[0]() is usage:
                return existing[1]

            def forget(ref: weakref.ReferenceType) -> None:
                with self._lock:
                    current = self._runs.get(key)
                    if current is not None and current[0] is ref:
                        self._runs.pop(key, None)

            run = _Run()
            self._runs[key] = (weakref.ref(usage, forget), run)
            return run

    def tool(self, func: Optional[Callable] = None, **options: Any) -> Any:
        """The SDK's function_tool decorator, with Warrant's input guardrail.

        The callable may be sync or async and may take an SDK context as its
        first argument. The model-visible parameter schema does not change.
        """
        if func is None:
            return lambda f: self.tool(f, **options)
        signature = inspect.signature(func)
        hints = get_type_hints(func, include_extras=True)
        parameters = list(signature.parameters.values())
        takes_context = bool(parameters and _is_context(hints.get(parameters[0].name, parameters[0].annotation)))
        name = options.get("name_override") or func.__name__
        mapping = self._decisions.get(name)
        if takes_context:
            context_name = parameters[0].name
            parameters[0] = parameters[0].replace(annotation=ToolContext)
        else:
            context_name = "_warrant_context"
            while context_name in signature.parameters:
                context_name = "_" + context_name
            parameters.insert(0, inspect.Parameter(context_name, inspect.Parameter.POSITIONAL_ONLY, annotation=ToolContext))

        def begin(context: ToolContext, args: Any, kwargs: Any) -> Tuple[Optional[str], Any, Any, _Run]:
            run = self._run(context)
            original_args = (context, *args) if takes_context else args
            if mapping is None:
                return None, None, original_args, run
            # Re-check the values the SDK will actually pass, not only the
            # model's raw JSON. Defaults and validators can change arguments.
            bound = signature.bind(*original_args, **kwargs)
            bound.apply_defaults()
            actual = dict(bound.arguments)
            if takes_context:
                actual.pop(context_name)
            blocked, state = self._gate(context, name, mapping, actual, run=run)
            return blocked, state, original_args, run

        def finish(context: ToolContext, run: _Run, state: Any, status: str, result: Any = None) -> None:
            if mapping is None:
                if status == "acted" and self._is_evidence(name):
                    with self._lock:
                        run.evidence.add("run", name, context.tool_call_id, result)
                return
            subject, inputs = state
            self._record(run, mapping, name, subject, inputs, status, result)

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def wrapped(context: ToolContext, /, *args: Any, **kwargs: Any) -> Any:
                blocked, state, original_args, run = begin(context, args, kwargs)
                if blocked is not None:
                    return blocked
                try:
                    result = await func(*original_args, **kwargs)
                except (Exception, asyncio.CancelledError):
                    finish(context, run, state, "failed")
                    raise
                finish(context, run, state, "acted", result)
                return result
        else:
            @functools.wraps(func)
            def wrapped(context: ToolContext, /, *args: Any, **kwargs: Any) -> Any:
                blocked, state, original_args, run = begin(context, args, kwargs)
                if blocked is not None:
                    return blocked
                try:
                    result = func(*original_args, **kwargs)
                except Exception:
                    finish(context, run, state, "failed")
                    raise
                finish(context, run, state, "acted", result)
                return result

        wrapped.__signature__ = signature.replace(parameters=parameters)  # type: ignore[attr-defined]
        wrapped.__annotations__ = {**hints, context_name: ToolContext}
        if mapping is not None:
            async def pre(data: Any) -> ToolGuardrailFunctionOutput:
                try:
                    args = json.loads(data.context.tool_arguments)
                except (TypeError, ValueError):
                    args = None  # mapping.read rejects it without logging the payload
                blocked, _ = self._gate(data.context, name, mapping, args)
                return ToolGuardrailFunctionOutput.allow() if blocked is None else ToolGuardrailFunctionOutput.reject_content(blocked)

            # Host guardrails still run in the order the caller supplied.
            options["tool_input_guardrails"] = [*(options.get("tool_input_guardrails") or []), ToolInputGuardrail(pre, name="warrant")]
        return function_tool(wrapped, **options)

    def _gate(self, context: ToolContext, name: str, mapping: ToolDecision, args: Any, *,
              run: Optional[_Run] = None) -> Tuple[Optional[str], Any]:
        run = run if run is not None else self._run(context)
        call = (name, context.tool_call_id)
        with self._lock:
            if call in run.blocked:
                return run.blocked[call], None
            try:
                subject, inputs = mapping.read(name, args)
            except AdapterError:
                message = f"{name} was not carried out: Warrant could not read the decision from this call. Do not retry."
                run.blocked[call] = message
                return message, None
            verdict = evaluate(self._client, mapping.decision_class, inputs)
            if verdict.result not in ("allow", "unchecked"):
                message = blocked_message(name, verdict)
                run.blocked[call] = message
                self._record(run, mapping, name, subject, inputs, "withheld")
                return message, None
            return None, (subject, inputs)

    def _record(self, run: _Run, mapping: ToolDecision, name: str, subject: str,
                inputs: Mapping[str, Any], status: str, result: Any = None) -> None:
        with self._lock:
            record(self._client, mapping, name, subject, inputs, status=status,
                   evidence=run.evidence.take("run"), result=result)
