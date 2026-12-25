import asyncio
from pathlib import Path

import pytest

pytest.importorskip("celpy")

from warrant import AgentInfo, SQLiteStore, Warrant, verify_records  # noqa: E402
from warrant.adapters import AdapterError, ToolDecision  # noqa: E402

POLICIES = Path(__file__).parent.parent.parent / "examples" / "policies"
GOOD = {"loan_id": "LN-1", "amount": 450000, "bureau_score": 748, "foir": 0.38}
BIG = {"loan_id": "LN-2", "amount": 900000, "bureau_score": 790, "foir": 0.30}
WEAK = {"loan_id": "LN-3", "amount": 100000, "bureau_score": 610, "foir": 0.20}
APPROVE = ToolDecision("credit.approve", subject="loan_id", action="approve", inputs=["amount", "bureau_score", "foir"], cost_centre="retail-lending")


@pytest.fixture
def ledger(tmp_path):
    db = tmp_path / "records.db"
    w = Warrant("lending", tenant="demo-bank", store=db, agent=AgentInfo("credit-underwriter", "2.4.0"), policy_bundle=POLICIES, currency="INR", flush_interval=0.02)

    def records():
        assert w.flush(10)
        store = SQLiteStore(db, read_only=True)
        try:
            return list(store.iter_records())
        finally:
            store.close()

    yield w, records
    w.close()


# -- the mapping ----------------------------------------------------------------


def test_tool_decision_reads_subject_and_inputs():
    assert APPROVE.read("approve_loan", {**GOOD, "note": "x"}) == ("LN-1", {"amount": 450000, "bureau_score": 748, "foir": 0.38})
    everything = ToolDecision("credit.approve", subject=lambda a: f"LN-{a['n']}", inputs=None)
    assert everything.read("t", {"n": 7}) == ("LN-7", {"n": 7})
    assert ToolDecision("c.d", subject="id").read("t", {"id": 42})[0] == "42"
    for mapping, args, message in [
        (APPROVE, {"amount": 1}, "no subject; expected a non-empty 'loan_id'"),
        (APPROVE, "not an object", "tool arguments are not an object"),
        (ToolDecision("c.d", subject="id"), {"id": "x", "self": 1}, "'self' cannot be used"),
        (ToolDecision("c.d", subject="id", inputs=lambda a: {"when": object()}), {"id": "x"}, "policy inputs must be JSON values"),
        (ToolDecision("c.d", subject=lambda a: a["missing"]), {}, "could not read the decision from the tool arguments: KeyError"),
    ]:
        with pytest.raises(AdapterError, match=message):
            mapping.read("t", args)


# -- LangGraph ------------------------------------------------------------------


def _graph(guard, *, checkpointer=None):
    pytest.importorskip("langgraph")
    from langchain_core.tools import tool
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode

    ran = []

    @tool
    def approve_loan(loan_id: str, amount: int, bureau_score: int, foir: float) -> str:
        """Approve a loan."""
        ran.append(loan_id)
        if loan_id == "LN-ERR":
            raise RuntimeError("core banking timeout for PAN ABCDE1234F")
        return f"approved {loan_id}"

    @tool
    def bureau_pull(loan_id: str) -> dict:
        """Pull the bureau report."""
        return {"loan_id": loan_id, "score": 748}

    builder = StateGraph(MessagesState)
    builder.add_node("tools", ToolNode([approve_loan, bureau_pull], wrap_tool_call=guard.wrap, awrap_tool_call=guard.awrap))
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    return builder.compile(checkpointer=checkpointer), ran


def _calls(*calls):
    from langchain_core.messages import AIMessage

    return {"messages": [AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"call-{i}", "type": "tool_call"} for i, (n, a) in enumerate(calls)])]}


def test_langgraph_allows_records_and_attaches_evidence_per_thread(ledger):
    from warrant.adapters.langgraph import WarrantToolGuard

    w, records = ledger
    graph, ran = _graph(WarrantToolGuard(w, {"approve_loan": APPROVE}))
    config = {"configurable": {"thread_id": "case-1"}}
    graph.invoke(_calls(("bureau_pull", {"loan_id": "LN-1"})), config)
    graph.invoke(_calls(("bureau_pull", {"loan_id": "LN-9"})), {"configurable": {"thread_id": "case-other"}})
    out = graph.invoke(_calls(("approve_loan", GOOD)), config)
    assert ran == ["LN-1"] and out["messages"][-1].content == "approved LN-1"
    (decision,) = records()
    assert decision["decision"] == {"class": "credit.approve", "action": "approve", "subject": "LN-1", "status": "acted"}
    assert decision["mandate"]["clause"] == "4.2" and decision["cost"]["cost_centre"] == "retail-lending"
    assert [e["name"] for e in decision["evidence"]] == ["bureau_pull", "approve_loan.result"]
    assert decision["evidence"][0]["uri"] == "tool://bureau_pull#call-0", "only this thread's lookups are evidence"


def test_langgraph_blocks_deny_and_escalate_without_running_the_tool(ledger):
    from warrant.adapters.langgraph import WarrantToolGuard

    w, records = ledger
    graph, ran = _graph(WarrantToolGuard(w, {"approve_loan": APPROVE}))
    out = graph.invoke(_calls(("approve_loan", WEAK), ("approve_loan", BIG), ("approve_loan", {"amount": 5})))
    weak, big, unreadable = out["messages"][-3:]
    assert ran == []
    assert weak.status == "error" and "policy CR-07 clause 4.1 does not allow it" in weak.content and "Do not retry" in weak.content
    assert big.status == "error" and "requires a human to decide" in big.content
    assert unreadable.status == "error" and "could not read the decision" in unreadable.content
    by_subject = {r["decision"]["subject"]: r for r in records()}
    assert sorted(by_subject) == ["LN-2", "LN-3"], "an unreadable call is blocked and is not a decision"
    assert (by_subject["LN-3"]["decision"]["status"], by_subject["LN-3"]["mandate"]["result"]) == ("withheld", "deny")
    assert by_subject["LN-2"]["mandate"]["result"] == "escalate" and by_subject["LN-2"]["human"] == {"required": True}


def test_langgraph_records_a_failed_tool_without_its_error_text(ledger):
    from warrant.adapters.langgraph import WarrantToolGuard

    w, records = ledger
    graph, ran = _graph(WarrantToolGuard(w, {"approve_loan": APPROVE}))
    with pytest.raises(RuntimeError, match="core banking timeout"):
        graph.invoke(_calls(("approve_loan", {**GOOD, "loan_id": "LN-ERR"})))
    assert ran == ["LN-ERR"]
    (failed,) = records()
    assert (failed["decision"]["subject"], failed["decision"]["status"]) == ("LN-ERR", "failed")
    assert failed["decision"]["summary"] == "ToolCallFailed raised before the action completed" and "ABCDE1234F" not in str(failed)


def test_langgraph_interrupt_pauses_then_records_the_reviewers_verdict(ledger):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from warrant.adapters.langgraph import WarrantToolGuard

    w, records = ledger
    graph, ran = _graph(WarrantToolGuard(w, {"approve_loan": APPROVE}, on_escalate="interrupt"), checkpointer=InMemorySaver())
    approve, refuse = {"configurable": {"thread_id": "t-approve"}}, {"configurable": {"thread_id": "t-refuse"}}

    paused = graph.invoke(_calls(("approve_loan", BIG)), approve)
    (pending,) = paused["__interrupt__"]
    assert pending.value["warrant"] == "escalate" and pending.value["subject"] == "LN-2" and pending.value["clause"] == "4.3"
    assert ran == [] and records() == [], "nothing runs and nothing is recorded while the graph waits for a human"

    done = graph.invoke(Command(resume={"approve": True, "reviewer": "asha@bank.example"}), approve)
    assert ran == ["LN-2"] and done["messages"][-1].content == "approved LN-2"
    graph.invoke(_calls(("approve_loan", {**BIG, "loan_id": "LN-4"})), refuse)
    refused = graph.invoke(Command(resume={"approve": False, "reviewer": "asha@bank.example"}), refuse)
    assert ran == ["LN-2"] and "a human reviewer did not approve it" in refused["messages"][-1].content

    acted, acted_verdict, held, held_verdict = records()
    assert (acted["decision"]["status"], acted["mandate"]["result"], acted["human"]) == ("acted", "escalate", {"required": True, "note": "approved at the graph interrupt"})
    assert acted_verdict["record_type"] == "human_verdict" and acted_verdict["references"]["decision_record_id"] == acted["record_id"]
    assert (acted_verdict["human"]["reviewer"], acted_verdict["human"]["verdict"]) == ("asha@bank.example", "approve")
    assert (held["decision"]["status"], held["decision"]["subject"], held_verdict["human"]["verdict"]) == ("withheld", "LN-4", "reject")
    assert all(r.ok for r in verify_records([acted, acted_verdict, held, held_verdict]))


def test_langgraph_async_wrapper_and_bad_options(ledger):
    from warrant.adapters.langgraph import WarrantToolGuard

    w, records = ledger
    graph, ran = _graph(WarrantToolGuard(w, {"approve_loan": APPROVE}))
    out = asyncio.run(graph.ainvoke(_calls(("approve_loan", GOOD), ("approve_loan", WEAK))))
    assert ran == ["LN-1"] and [m.status for m in out["messages"][-2:]] == ["success", "error"]
    assert sorted(r["decision"]["status"] for r in records()) == ["acted", "withheld"]
    with pytest.raises(ValueError, match="on_escalate"):
        WarrantToolGuard(w, {"approve_loan": APPROVE}, on_escalate="ask")
    with pytest.raises(ValueError, match="decisions is empty"):
        WarrantToolGuard(w, {})


# -- Claude Agent SDK -----------------------------------------------------------

TOOL = "mcp__bank__approve_loan"


def _hook_input(event, tool_name, tool_input, call_id, **extra):
    return {"hook_event_name": event, "session_id": "s-1", "transcript_path": "/tmp/t", "cwd": "/tmp", "tool_name": tool_name,
            "tool_input": tool_input, "tool_use_id": call_id, **extra}


def _claude(w, **options):
    pytest.importorskip("claude_agent_sdk")
    from warrant.adapters.claude_agent import WarrantHooks

    guard = WarrantHooks(w, {TOOL: APPROVE}, **options)
    hooks = guard.hooks()
    run = lambda event, data: asyncio.run(hooks[event][-1].hooks[0](data, data.get("tool_use_id"), {"signal": None}))  # noqa: E731
    return guard, run


def test_claude_hooks_are_well_formed_and_keep_existing_hooks(ledger):
    from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

    from warrant.adapters.claude_agent import WarrantHooks

    async def mine(data, tool_use_id, context):
        return {}

    hooks = WarrantHooks(ledger[0], {TOOL: APPROVE}).hooks({"PreToolUse": [HookMatcher(matcher="Bash", hooks=[mine])]})
    assert sorted(hooks) == ["PostToolUse", "PostToolUseFailure", "PreToolUse", "Stop"]
    assert [m.matcher for m in hooks["PreToolUse"]] == ["Bash", None] and hooks["PreToolUse"][0].hooks == [mine]
    assert ClaudeAgentOptions(hooks=hooks).hooks is hooks


def test_claude_allow_passes_through_and_records_after_the_tool_runs(ledger):
    from claude_agent_sdk import AssistantMessage, TextBlock

    w, records = ledger
    guard, run = _claude(w, pricer=lambda provider, model, tin, tout: (tin * 0.25 + tout * 1.25) / 1000)
    assert run("PreToolUse", _hook_input("PreToolUse", "Read", {"file_path": "/etc/passwd"}, "c0")) == {}
    assert run("PreToolUse", _hook_input("PreToolUse", TOOL, GOOD, "c2")) == {}, "allow never overrides the host's own permission flow"
    assert records() == [], "nothing is recorded until the tool has run"

    guard.observe(AssistantMessage(content=[TextBlock(text="checking")], model="claude-opus-5", usage={"input_tokens": 1200, "output_tokens": 300}, session_id="s-1"))
    run("PostToolUse", _hook_input("PostToolUse", "Read", {"file_path": "x"}, "c0", tool_response="file text"))
    run("PostToolUse", _hook_input("PostToolUse", "mcp__bank__bureau_pull", {"loan_id": "LN-1"}, "c1", tool_response={"score": 748}))
    run("PostToolUse", _hook_input("PostToolUse", TOOL, GOOD, "c2", tool_response={"ok": True}))
    (decision,) = records()
    assert decision["decision"] == {"class": "credit.approve", "action": "approve", "subject": "LN-1", "status": "acted"}
    assert [e["name"] for e in decision["evidence"]] == ["mcp__bank__bureau_pull", f"{TOOL}.result", "anthropic/claude-opus-5"], "host file tools are not evidence by default"
    assert decision["cost"]["amount"] == 0.675 and decision["cost"]["breakdown"][0]["tokens_in"] == 1200


def test_claude_deny_and_escalate_block_with_a_reason_and_record_withheld(ledger):
    w, records = ledger
    _, run = _claude(w)
    denied = run("PreToolUse", _hook_input("PreToolUse", TOOL, WEAK, "c1"))["hookSpecificOutput"]
    escalated = run("PreToolUse", _hook_input("PreToolUse", TOOL, BIG, "c2"))["hookSpecificOutput"]
    unreadable = run("PreToolUse", _hook_input("PreToolUse", TOOL, {"amount": 5}, "c3"))["hookSpecificOutput"]
    assert denied == {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": denied["permissionDecisionReason"]}
    assert "policy CR-07 clause 4.1 does not allow it" in denied["permissionDecisionReason"]
    assert escalated["permissionDecision"] == "deny" and "requires a human to decide" in escalated["permissionDecisionReason"]
    assert unreadable["permissionDecision"] == "deny" and "could not read the decision" in unreadable["permissionDecisionReason"]
    assert [(r["decision"]["subject"], r["decision"]["status"], r["mandate"]["result"]) for r in records()] == [("LN-3", "withheld", "deny"), ("LN-2", "withheld", "escalate")]


def test_claude_ask_defers_to_the_host_and_records_either_way(ledger):
    w, records = ledger
    _, run = _claude(w, on_escalate="ask")
    for call_id, loan in (("c1", "LN-A"), ("c2", "LN-B")):
        out = run("PreToolUse", _hook_input("PreToolUse", TOOL, {**BIG, "loan_id": loan}, call_id))
        assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert records() == []
    run("PostToolUse", _hook_input("PostToolUse", TOOL, {**BIG, "loan_id": "LN-A"}, "c1", tool_response="done"))   # the human said yes
    run("Stop", {"hook_event_name": "Stop", "session_id": "s-1", "transcript_path": "/tmp/t", "cwd": "/tmp", "stop_hook_active": False})  # and never approved c2
    approved, never = records()
    assert (approved["decision"]["subject"], approved["decision"]["status"], approved["human"]["note"]) == ("LN-A", "acted", "approved in the host's permission prompt")
    assert (never["decision"]["subject"], never["decision"]["status"], never["human"]["note"]) == ("LN-B", "withheld", "not approved in the host's permission prompt")


def test_claude_a_failed_tool_is_a_failed_decision_without_the_error_text(ledger):
    w, records = ledger
    _, run = _claude(w)
    run("PostToolUseFailure", _hook_input("PostToolUseFailure", TOOL, GOOD, "c1", error="core banking timeout for PAN ABCDE1234F"))
    run("PostToolUseFailure", _hook_input("PostToolUseFailure", "Bash", {"command": "ls"}, "c2", error="boom"))
    (failed,) = records()
    assert failed["decision"]["status"] == "failed" and failed["decision"]["summary"] == "ToolCallFailed raised before the action completed"
    assert "ABCDE1234F" not in str(failed)
    with pytest.raises(ValueError, match="on_escalate"):
        _claude(w, on_escalate="interrupt")


# -- OpenAI Agents SDK -----------------------------------------------------------


def _openai(w, **tool_options):
    pytest.importorskip("agents")
    from warrant.adapters.openai_agents import WarrantToolGuard
    from agents import set_tracing_disabled

    set_tracing_disabled(True)
    guard = WarrantToolGuard(w, {"approve_loan": APPROVE})
    ran = []

    @guard.tool(**tool_options)
    async def approve_loan(loan_id: str, amount: int, bureau_score: int, foir: float) -> str:
        """Approve a loan."""
        from warrant.client import current_decision
        assert current_decision() is None, "the application tool runs outside Warrant's decision scope"
        ran.append(loan_id)
        if loan_id == "LN-ERR":
            raise RuntimeError("core banking timeout for PAN ABCDE1234F")
        return f"approved {loan_id}"

    @guard.tool
    def bureau_pull(loan_id: str) -> dict:
        """Pull the bureau report."""
        return {"loan_id": loan_id, "score": 748}

    return (approve_loan, bureau_pull), ran


def _openai_run(tools, turns, context=None):
    from agents import Agent, RunConfig, Runner
    from agents.testing import ScriptedModel, assistant_message, function_call

    model = ScriptedModel([[function_call(name, args, call_id=call_id)] for name, args, call_id in turns] + [[assistant_message("done")]])
    agent = Agent(name="credit-agent", model=model, tools=list(tools))
    return asyncio.run(Runner.run(agent, "test", context=context, run_config=RunConfig(tracing_disabled=True)))


def test_openai_agents_allows_and_records_only_current_run_evidence(ledger):
    w, records = ledger
    tools, ran = _openai(w)
    context = {}
    _openai_run(tools, [("bureau_pull", {"loan_id": "LN-9"}, "previous")], context)
    _openai_run(tools, [("bureau_pull", {"loan_id": "LN-1"}, "lookup"), ("approve_loan", GOOD, "approve")], context)
    assert ran == ["LN-1"]
    (decision,) = records()
    assert decision["decision"] == {"class": "credit.approve", "action": "approve", "subject": "LN-1", "status": "acted"}
    assert decision["mandate"]["clause"] == "4.2" and decision["cost"]["cost_centre"] == "retail-lending"
    assert [e["name"] for e in decision["evidence"]] == ["bureau_pull", "approve_loan.result"]
    assert decision["evidence"][0]["uri"] == "tool://bureau_pull#lookup"
    assert all(r.ok for r in verify_records([decision]))


def test_openai_agents_blocks_deny_escalate_unreadable_and_retry(ledger):
    w, records = ledger
    tools, ran = _openai(w)
    unreadable = {**GOOD, "loan_id": ""}
    result = _openai_run(tools, [("approve_loan", WEAK, "deny"), ("approve_loan", WEAK, "retry"),
                                 ("approve_loan", BIG, "escalate"), ("approve_loan", unreadable, "invalid")])
    assert ran == []
    from agents.items import ToolCallOutputItem
    outputs = [str(item.output) for item in result.new_items if isinstance(item, ToolCallOutputItem)]
    assert len(outputs) == 4
    assert "Do not retry" in outputs[0] and "Do not retry" in outputs[1]
    assert "requires a human" in outputs[2] and "could not read the decision" in outputs[3]
    decisions = records()
    assert [(d["decision"]["subject"], d["decision"]["status"], d["mandate"]["result"]) for d in decisions] == [
        ("LN-3", "withheld", "deny"), ("LN-3", "withheld", "deny"), ("LN-2", "withheld", "escalate")]
    assert decisions[-1]["human"] == {"required": True}


def test_openai_agents_records_failure_before_sdk_converts_error(ledger):
    w, records = ledger
    tools, ran = _openai(w)
    _openai_run(tools, [("approve_loan", {**GOOD, "loan_id": "LN-ERR"}, "fail")])
    assert ran == ["LN-ERR"]
    (failed,) = records()
    assert failed["decision"]["status"] == "failed"
    assert failed["decision"]["summary"] == "ToolCallFailed raised before the action completed"
    assert "ABCDE1234F" not in str(failed)


def test_openai_agents_preserves_host_guardrails(ledger):
    pytest.importorskip("agents")
    from agents import ToolGuardrailFunctionOutput, ToolInputGuardrail
    w, records = ledger

    def host_blocks(data):
        return ToolGuardrailFunctionOutput.reject_content("host said no")

    host = ToolInputGuardrail(host_blocks)
    tools, ran = _openai(w, tool_input_guardrails=[host])
    assert tools[0].tool_input_guardrails[0] is host
    _openai_run(tools, [("approve_loan", GOOD, "approve")])
    assert ran == [] and records() == []


def test_openai_agents_host_approval_never_overrides_warrant(ledger):
    pytest.importorskip("agents")
    from agents import Agent, RunConfig, Runner
    from agents.testing import ScriptedModel, assistant_message, function_call

    w, records = ledger
    tools, ran = _openai(w, needs_approval=True)
    assert tools[0].needs_approval is True

    async def one(args, call_id, approve):
        model = ScriptedModel([[function_call("approve_loan", args, call_id=call_id)], [assistant_message("done")]])
        agent = Agent(name="credit-agent", model=model, tools=list(tools))
        config = RunConfig(tracing_disabled=True)
        result = await Runner.run(agent, "test", run_config=config)
        (pending,) = result.interruptions
        assert ran == []
        state = result.to_state()
        if approve:
            state.approve(pending)
        else:
            state.reject(pending)
        await Runner.run(agent, state, run_config=config)

    asyncio.run(one(GOOD, "rejected", False))
    assert ran == [] and records() == []
    asyncio.run(one(WEAK, "approved-by-host", True))
    assert ran == []
    (denied,) = records()
    assert denied["decision"]["status"] == "withheld" and denied["mandate"]["result"] == "deny"


def test_openai_agents_guardrail_blocks_same_invocation_after_retry(ledger):
    pytest.importorskip("agents")
    import json
    from agents import Agent, ToolInputGuardrailData
    from agents.tool_context import ToolContext

    w, records = ledger
    tools, ran = _openai(w)
    approve = tools[0]
    context = ToolContext(context=None, tool_name=approve.name, tool_arguments=json.dumps(WEAK), tool_call_id="same")
    data = ToolInputGuardrailData(context=context, agent=Agent(name="test", tools=[approve]))
    guardrail = approve.tool_input_guardrails[-1]
    async def attempt():
        denied = await guardrail.run(data)
        assert denied.behavior["type"] == "reject_content"
        # Even if a framework mistakenly retries the same call with a changed
        # payload, both the guardrail and the wrapped callable refuse it.
        context.tool_arguments = json.dumps(GOOD)
        retry = await guardrail.run(data)
        assert retry.behavior["type"] == "reject_content"
        result = await approve.on_invoke_tool(context, context.tool_arguments)
        assert "Do not retry" in result

    asyncio.run(attempt())
    assert ran == []
    (denied,) = records()
    assert denied["decision"]["subject"] == "LN-3" and denied["decision"]["status"] == "withheld"


def test_openai_agents_context_parameter_sync_and_raw_schema(ledger):
    pytest.importorskip("agents")
    from agents.tool_context import ToolContext
    from warrant.adapters.openai_agents import WarrantToolGuard

    w, records = ledger
    guard = WarrantToolGuard(w, {"named_tool": APPROVE})
    seen = []

    @guard.tool(name_override="named_tool", failure_error_function=None)
    def tool_with_context(ctx: ToolContext, loan_id: str, amount: int, bureau_score: int, foir: float) -> str:
        """A tool with an SDK context."""
        seen.append((ctx.context, loan_id))
        return "ok"

    assert set(tool_with_context.params_json_schema["properties"]) == set(GOOD)
    application_context = {"name": "test"}
    _openai_run([tool_with_context], [("named_tool", GOOD, "call1")], application_context)
    assert seen == [(application_context, "LN-1")]
    (recorded,) = records()
    assert recorded["decision"]["status"] == "acted"


def test_openai_agents_preserves_custom_and_disabled_failure_handling(ledger):
    pytest.importorskip("agents")
    from agents.items import ToolCallOutputItem
    w, records = ledger

    def custom(_context, error):
        assert isinstance(error, RuntimeError)
        return "host error formatter"

    tools, ran = _openai(w, failure_error_function=custom)
    args = {**GOOD, "loan_id": "LN-ERR"}
    result = _openai_run(tools, [("approve_loan", args, "fail1")])
    assert [item.output for item in result.new_items if isinstance(item, ToolCallOutputItem)] == ["host error formatter"]
    assert ran == ["LN-ERR"]
    tools, ran = _openai(w, failure_error_function=None)
    from agents.exceptions import UserError
    with pytest.raises(UserError, match="core banking timeout") as error:
        _openai_run(tools, [("approve_loan", args, "fail2")])
    assert isinstance(error.value.__cause__, RuntimeError), "the SDK preserves its normal unhandled-error path"
    assert ran == ["LN-ERR"]
    assert [r["decision"]["status"] for r in records()] == ["failed", "failed"]
    assert "ABCDE1234F" not in str(records())


def test_openai_agents_concurrent_runs_keep_evidence_separate(ledger):
    pytest.importorskip("agents")
    from agents import Agent, RunConfig, Runner
    from agents.testing import ScriptedModel, assistant_message, function_call
    w, records = ledger
    tools, ran = _openai(w)
    context = {}

    async def run(loan, call_id):
        model = ScriptedModel([[function_call("bureau_pull", {"loan_id": loan}, call_id=call_id)],
                              [function_call("approve_loan", {**GOOD, "loan_id": loan}, call_id="decision")],
                              [assistant_message("done")]])
        return await Runner.run(Agent(name="credit-agent", model=model, tools=list(tools)), "test", context=context,
                                run_config=RunConfig(tracing_disabled=True))

    async def both():
        await asyncio.gather(run("LN-A", "lookup-A"), run("LN-B", "lookup-B"))

    asyncio.run(both())
    assert sorted(ran) == ["LN-A", "LN-B"]
    by_subject = {d["decision"]["subject"]: d for d in records()}
    assert by_subject["LN-A"]["evidence"][0]["uri"] == "tool://bureau_pull#lookup-A"
    assert by_subject["LN-B"]["evidence"][0]["uri"] == "tool://bureau_pull#lookup-B"
    assert all(len(d["evidence"]) == 2 for d in by_subject.values())
