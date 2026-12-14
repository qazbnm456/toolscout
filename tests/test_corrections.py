"""Correction provenance (rlm-harness >= 2.2) through the real `cli.solve_task` path.

Where the toolspace or the opt-in judge, rather than the model, rejects, changes or judges what the
model produced, a `correction` lands at `turn` scope, and the run's `correction_check`s say who
checked. A trainer filters turns on the reason codes, so this pins them."""

from __future__ import annotations

import asyncio
import json

from rlm_harness import RLMConfig, configure
from rlm_harness.testing import ScriptedInterpreter, call, scripted_lm, submit
from rlm_harness.trace import load_events

import toolscout.agent
import toolscout.judge_tool
from toolscout import cli
from toolscout.catalog import demo_catalog
from toolscout.config import ToolscoutConfig
from toolscout.rl_export import export_dataset

_VERDICT = json.dumps({"observations": [
    {"criterion": "task_fulfillment", "note": "answer matches", "met": True},
    {"criterion": "grounding", "note": "cite the tool", "met": False},
], "summary": "one gap"})


def _solve(tmp_path, monkeypatch, steps, planner_turns, *, judge=False, judge_reply=_VERDICT):
    configure(RLMConfig(main_model="x", sub_model="x", interpreter="mock", observe=False,
                        max_iterations=30),
              main_lm=scripted_lm(planner_turns), sub_lm=scripted_lm([{"reasoning": "r", "outcome": "{}"}]))
    monkeypatch.setattr(toolscout.agent, "setup", lambda config: config)   # keep the scripted LMs
    monkeypatch.setattr(toolscout.judge_tool, "_judge_chat", lambda config: lambda prompt: judge_reply)
    cfg = ToolscoutConfig(main_model="x", sub_model="x", interpreter="mock", enable_skills=False,
                          enable_judge=judge, max_iterations=30)
    path = str(tmp_path / "run.jsonl")
    asyncio.run(cli.solve_task("add six and seven", cfg, trace_path=path, run_id="run",
                               catalog=demo_catalog(), interpreter=ScriptedInterpreter(steps)))
    return load_events(path, "run")


def _corrections(events):
    return [e["payload"] for e in events if e["type"] == "correction"]


def _is_submit_check(payload):
    return (payload.get("detail") or {}).get("checker") == "submit"


def _checks(events):
    """toolscout's own checks; the kit's per-attempt SUBMIT check (rlm-harness 2.3+) is separate."""
    return [(e["payload"]["actor"], e["payload"]["completed"]) for e in events
            if e["type"] == "correction_check" and not _is_submit_check(e["payload"])]


def _submit_checks(events):
    return [(e["payload"]["actor"], e["payload"]["completed"]) for e in events
            if e["type"] == "correction_check" and _is_submit_check(e["payload"])]


def test_a_judge_verdict_and_a_coerced_call_reach_the_adapter_export_per_turn(tmp_path, monkeypatch):
    events = _solve(
        tmp_path, monkeypatch, judge=True,
        steps=[
            call("load_server", server="math"),
            call("call_tool", server="math", tool="add", args={"a": "6", "b": 7}),   # "6" is coerced
            call("rubric_judge", draft="13, from math:add"),
            submit({"outcome": {"answer": "13", "servers_loaded": ["math"], "tools_used": ["add"]}}),
        ],
        planner_turns=[
            {"reasoning": "load", "code": "load_server('math')"},
            {"reasoning": "compute", "code": "r = call_tool('math','add',{'a':'6','b':7})"},
            {"reasoning": "check", "code": "print(rubric_judge('13, from math:add'))"},
            {"reasoning": "submit", "code": "SUBMIT(outcome=...)"},
        ])

    by_reason = {c["reason"]: c for c in _corrections(events)}
    assert set(by_reason) == {"call_args_coerced", "rubric_judge_unmet"}
    coerced, unmet = by_reason["call_args_coerced"], by_reason["rubric_judge_unmet"]
    assert (coerced["actor"], coerced["kind"], coerced["applied"]) == ("application", "content_change", True)
    assert coerced["detail"] == {"params": ["a"]}
    assert (unmet["actor"], unmet["kind"], unmet["applied"]) == ("model_tool", "validation_feedback", False)
    assert unmet["detail"] == {"criteria": ["grounding"], "unmet": 1}
    assert all(c["scope"] == "turn" and c.get("call_key") for c in (coerced, unmet))

    # Run-wide checks for the toolspace, begun and completed; one turn-scope pair per judge verdict.
    assert _checks(events) == [("validator", False), ("application", False), ("model_tool", False),
                               ("model_tool", True), ("validator", True), ("application", True)]

    recs = export_dataset({"run": events}, sft_render="adapter")["sft_turns"]
    actions = [r for r in recs if r["kind"] == "action"]
    turn_reasons = [[c["reason"] for c in r["provenance"]["turn"]] for r in actions]
    assert turn_reasons == [[], ["call_args_coerced"], ["rubric_judge_unmet"], []]
    assert all(r["provenance"]["known"] is True and r["call_key"] for r in actions)
    assert {(c["actor"], c["completed"]) for c in actions[0]["provenance"]["checks"]} >= {
        ("validator", True), ("application", True), ("model_tool", True)}


def test_a_clean_run_is_checked_with_no_correction(tmp_path, monkeypatch):
    events = _solve(
        tmp_path, monkeypatch,
        steps=[call("load_server", server="math"),
               call("call_tool", server="math", tool="add", args={"a": 6, "b": 7}),
               submit({"outcome": {"answer": "13"}})],
        planner_turns=[{"reasoning": "load", "code": "load_server('math')"},
                       {"reasoning": "compute", "code": "call_tool('math','add',{'a':6,'b':7})"},
                       {"reasoning": "submit", "code": "SUBMIT(outcome=...)"}])
    assert _corrections(events) == []
    assert _checks(events) == [("validator", False), ("application", False),
                               ("validator", True), ("application", True)]
    # The kit checks the SUBMIT attempt itself, as a validator check toolscout's run-wide one does not shadow.
    submits = _submit_checks(events)
    assert submits and submits[0] == ("validator", False) and submits[-1] == ("validator", True)
    # rlm-harness 2.4+: earlier iterations replay only their `iteration` label, and the export rebuilds that
    # layout, so every adapter record of a fresh trace verifies.
    assert [e["payload"].get("history_inputs") for e in events if e["type"] == "rlm_setup"] == [["iteration"]]
    recs = export_dataset({"run": events}, sft_render="adapter")["sft_turns"]
    assert recs and all(r["verified"] is True for r in recs if r["kind"] == "action")


def test_rejections_are_feedback_and_backend_failures_are_not_corrections(tmp_path, monkeypatch):
    events = _solve(
        tmp_path, monkeypatch,
        steps=[call("call_tool", server="math", tool="add", args={"a": 1, "b": 2}),   # not loaded
               call("load_server", server="nope"),
               call("load_server", server="math"),
               call("describe_tools", names=[]),
               call("call_tool", server="nope", tool="add", args={}),
               call("call_tool", server="math", tool="sub", args={}),
               call("call_tool", server="math", tool="add", args={"a": "x", "b": 2}),
               submit({"outcome": {"answer": "3"}})],
        planner_turns=[{"reasoning": str(i), "code": "pass"} for i in range(7)]
        + [{"reasoning": "submit", "code": "SUBMIT(outcome=...)"}])
    got = [(c["actor"], c["kind"], c["applied"], c["reason"]) for c in _corrections(events)]
    fb = ("validator", "validation_feedback", False)
    assert got == [(*fb, r) for r in ("call_not_loaded", "load_unknown_server", "describe_empty",
                                      "call_unknown_server", "call_unknown_tool", "call_arg_error")]


def test_the_repeat_guard_is_feedback(tmp_path, monkeypatch):
    same = call("call_tool", server="math", tool="add", args={"a": 1, "b": 2})
    events = _solve(
        tmp_path, monkeypatch,
        steps=[call("load_server", server="math"), same, same, same, same, submit({"outcome": {"answer": "3"}})],
        planner_turns=[{"reasoning": str(i), "code": "pass"} for i in range(5)]
        + [{"reasoning": "submit", "code": "SUBMIT(outcome=...)"}])
    (c,) = _corrections(events)
    assert c["reason"] == "call_repeat_refused" and c["detail"] == {"attempt": 4, "limit": 3}


def test_an_unusable_judge_reply_leaves_its_check_incomplete(tmp_path, monkeypatch):
    events = _solve(
        tmp_path, monkeypatch, judge=True, judge_reply="not json",
        steps=[call("rubric_judge", draft="13"), submit({"outcome": {"answer": "13"}})],
        planner_turns=[{"reasoning": "check", "code": "print(rubric_judge('13'))"},
                       {"reasoning": "submit", "code": "SUBMIT(outcome=...)"}])
    assert _corrections(events) == []
    assert [c for c in _checks(events) if c[0] == "model_tool"] == [("model_tool", False)]


def test_describe_tools_capping_is_a_change_and_an_unresolved_name_is_feedback(tmp_path, monkeypatch):
    events = _solve(
        tmp_path, monkeypatch,
        steps=[call("load_server", server="math"),
               call("describe_tools", names=["add"] * 9),             # one over the batch of 8
               call("describe_tools", names=["add", "echo", "nope"]),  # echo's server isn't loaded
               submit({"outcome": {"answer": "3"}})],
        planner_turns=[{"reasoning": str(i), "code": "pass"} for i in range(3)]
        + [{"reasoning": "submit", "code": "SUBMIT(outcome=...)"}])
    got = [(c["actor"], c["applied"], c["reason"], c.get("detail")) for c in _corrections(events)]
    assert got == [("application", True, "describe_batch_capped", {"requested": 9, "described": 8}),
                   ("validator", False, "describe_unresolved", {"not_loaded": 1, "missing": 1})]


def test_changed_params_never_raises_on_a_value_whose_comparison_raises():
    from toolscout.toolspace import _changed_params

    class Boom:
        def __ne__(self, other):
            raise ValueError("ambiguous")

    same = Boom()
    assert _changed_params({"v": same}, {"v": same}) == []          # the same object ran: unchanged
    assert _changed_params({"v": Boom()}, {"v": Boom()}) == ["v"]   # can't tell: counted as changed
    assert _changed_params({"a": "6", "b": 3, "c": None}, {"a": 6, "b": 3.0, "d": 1}) == ["a"]


def test_a_name_shared_with_an_unloaded_server_is_not_unresolved():
    """Two servers expose `search`; the model loaded one and described `search`. It got the schema it
    needed, so nothing was refused, though the other server's `search` is still unloaded."""
    from rlm_harness import TraceRecorder

    from toolscout.catalog import Param, StaticCatalog, ToolSpec
    from toolscout.toolspace import Toolspace, make_describe_tools_tool, make_load_server_tool

    def spec(server):
        return ToolSpec(server, "search", "Search.", [Param("q", "str")], lambda q: [])

    cat = StaticCatalog({"docs": ("docs", [spec("docs")]), "wiki": ("wiki", [spec("wiki")])})
    ts = Toolspace(cat, ToolscoutConfig(main_model="x", sub_model="x"))
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = f"{d}/t.jsonl"
        with TraceRecorder(path, run_id="r"):
            make_load_server_tool(ts)("docs")
            make_describe_tools_tool(ts)(["search"])
            make_describe_tools_tool(ts)(["search", "nope"])
        got = [(c["reason"], c.get("detail")) for c in _corrections(load_events(path, "r"))]
    assert got == [("describe_unresolved", {"not_loaded": 0, "missing": 1})]
