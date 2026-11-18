"""Export toolscout run traces as REWARD-FREE trajectory datasets.

toolscout is the ROLLOUT source (rollout → reward → training), NOT the trainer. This module emits raw
materials only: the trajectory splits (sft_turns / planner tool-ops / judge), per-run intrinsic LABELS
(coverage/fabrication facts), per-run objective METRICS, and — the ATLAS contribution — the per-run RUBRIC
plus its deterministic per-criterion FACTS and the opt-in judge's per-criterion OBSERVATIONS (labels). No
reward scalar is attached (`reward=None` to rlm-harness's exporters); reward composition, the rubric's `dᵢ`
scoring, credit assignment, and GRPO/SFT live in the SEPARATE fine-tuning project.

`sft_turns` has two shapes, both rlm-harness's (`export_sft_turns`): the default format-agnostic
`{input: {initial, history}, output: {reasoning, code}}` per root turn, or — `sft_render="adapter"` (traces
written by rlm-harness >= 2.0.0) — the EXACT request each planner call was sent: `messages` rebuilt by dspy's
own adapter and hash-`verified` (multi-turn for an action call: the system message, three messages per earlier
turn, then the current user message), with the raw completion as `assistant`, plus the `extract` fallback call
when the iteration budget ran out. Traces written by rlm-harness 1.26 or earlier yield no adapter records; export
them with the version that wrote them. The
planner's output type `TaskOutcome` is a flat pydantic model (no `$defs`), so no `custom_types` is needed.
The adapter mode imports dspy; the default does not.

Usage: python -m toolscout.rl_export [--sft-render adapter] "traces/*.jsonl" dataset.json
"""

from __future__ import annotations

import glob
import json

from rlm_harness.dataset import export_actions, export_sft_turns, run_label_bundle
from rlm_harness.trace import (
    CAUSE_CIRCUIT_BROKEN,
    CAUSE_ENDPOINT,
    CAUSE_INVALID,
    group_by_run,
    load_events,
    payload_cause,
)

# The four ISL/ITL/PTC meta-tools are the PLANNER's toolspace ops; rubric_judge is the opt-in judge tool.
META_TOOLS = ("list_servers", "load_server", "describe_tools", "call_tool")
JUDGE_TOOL = "rubric_judge"
_DEFAULT_MAX_ITERATIONS = 30


def _meta(events: list[dict]) -> dict:
    for e in events:
        if e.get("type") == "run_start":
            return e.get("payload", {}).get("meta") or {}
    return {}


def _resolve_max_iterations(events: list[dict]) -> int:
    m = _meta(events).get("max_iterations")
    return m if isinstance(m, int) and m > 0 else _DEFAULT_MAX_ITERATIONS


def load_runs(*trace_paths: str) -> dict[str, list[dict]]:
    events: list[dict] = []
    for path in trace_paths:
        events.extend(load_events(path))
    return group_by_run(events)


def run_labels(events: list[dict]) -> dict:
    """Intrinsic OUTCOME labels for one run — facts, NOT a reward. Derived from the ASSEMBLED outcome so
    coverage + fabrication read the deterministic trace, never the planner's self-report."""
    from .assemble import outcome_from_events

    assembled = outcome_from_events(events)
    if assembled is None:
        return {"finalized": False, "cannot_complete": False, "servers_loaded": 0, "tools_used": 0,
                "unbacked_servers": 0, "unbacked_tools": 0, "judge_ran": False}
    return {
        "finalized": True,
        # A principled DECLINE (the planner judged the toolspace cannot serve the task) — a FACT mirroring
        # a clean negative trajectory, NOT a reward. The trainer decides what to do with it.
        "cannot_complete": bool(assembled.cannot_complete),
        "servers_loaded": len(assembled.servers_loaded),
        "tools_used": len(assembled.tools_used),
        "unbacked_servers": len(assembled.unbacked_servers),
        "unbacked_tools": len(assembled.unbacked_tools),
        "judge_ran": bool(assembled.judge_observations),
    }


def _judges(events: list[dict]) -> list[dict]:
    """Every `rubric_judge` tool_call payload, in order."""
    return [e["payload"] for e in events
            if e["type"] == "tool_call" and (e["payload"] or {}).get("tool") == JUDGE_TOOL]


def run_metrics(events: list[dict]) -> dict:
    """Objective EFFORT metrics — the raw material a trainer shapes into a reward. Facts, never a score."""
    from .rubric import trace_facts

    facts = trace_facts(events)
    cap = _resolve_max_iterations(events)
    steps = sum(1 for e in events if e["type"] == "main_step")
    ts = [e["ts"] for e in events if isinstance(e.get("ts"), (int, float))]
    return {
        "steps": steps,
        "list_servers_calls": sum(1 for e in events if e["type"] == "tool_call"
                                  and e["payload"].get("tool") == "list_servers"),
        "load_calls": facts["load_count"],
        "describe_calls": facts["describe_count"],
        "call_ok": facts["call_ok_count"],
        "call_fail": facts["call_fail_count"],
        "arg_errors": facts["arg_error_count"],
        "backend_errors": facts["backend_error_count"],
        "predispatch_rejects": facts["predispatch_reject_count"],
        "specialist_escalations": sum(1 for e in events if e["type"] == "sub_call"),
        # BY CAUSE. `ok=False` from a model tool means three different things — the validator
        # rejected the reply, the endpoint failed, or the breaker short-circuited WITHOUT calling
        # the model — and this counted all of them, plus every break, as a "judge call". A break
        # invoked neither the model nor the validator, so counting it as a call overstates the
        # effort a judge actually cost. The other counters in this dict already partition their
        # population; this one was the only unfiltered call count.
        "judge_calls": sum(1 for p_ in _judges(events)
                           if payload_cause(p_) != CAUSE_CIRCUIT_BROKEN),
        "judge_declines": sum(1 for p_ in _judges(events) if payload_cause(p_) == CAUSE_INVALID),
        "judge_endpoint_errors": sum(1 for p_ in _judges(events)
                                     if payload_cause(p_) == CAUSE_ENDPOINT),
        "judge_circuit_breaks": sum(1 for p_ in _judges(events)
                                    if payload_cause(p_) == CAUSE_CIRCUIT_BROKEN),
        "skill_reads": sum(1 for e in events if e["type"] == "tool_call"
                           and e["payload"].get("tool") == "read_skill"),
        "elapsed_s": round(max(ts) - min(ts), 3) if len(ts) >= 2 else None,
        "hit_iteration_cap": steps >= cap,
    }


def rubric_signal(events: list[dict]) -> dict:
    """The ATLAS rubric surface for one run — the per-criterion FACTS + opt-in judge OBSERVATIONS + the
    rubric itself. All LABELS: the trainer computes `dᵢ∈[0,1]` and aggregates; this kit never does."""
    from .assemble import outcome_from_events
    from .rubric import rubric_from_meta

    assembled = outcome_from_events(events)
    return {
        "rubric": [c.model_dump() for c in rubric_from_meta(events).criteria],
        "criteria_facts": [f.model_dump() for f in (assembled.criteria_facts if assembled else [])],
        "judge_observations": assembled.judge_observations if assembled else [],
    }


SFT_RENDERS = (None, "adapter")


def export_dataset(runs: dict[str, list[dict]], *, sft_render: str | None = None) -> dict:
    """Build the REWARD-FREE trajectory bundle. The PLANNER is the RLM root (ONE multi-turn policy —
    `sft_turns` for SFT, `planner`/`actions` for RL); its toolspace ops split from the opt-in judge tool.
    Records carry `reward=None`; the rubric signal rides alongside as per-run LABELS.

    `sft_render` picks the `sft_turns` shape (see the module doc): None (default, format-agnostic) or
    "adapter" (the exact request each planner/extract call was sent; a trace written by rlm-harness 1.26 or
    earlier yields no records for it, with a warning from rlm-harness)."""
    if sft_render not in SFT_RENDERS:
        raise ValueError(f"sft_render must be one of {SFT_RENDERS}, not {sft_render!r}")
    actions = export_actions(runs, reward=None)
    tool_acts = [a for a in actions if a["kind"] == "tool"]
    return {
        "actions": actions,
        "planner": [a for a in actions if a["kind"] == "planner"],
        "toolspace_ops": [a for a in tool_acts if a.get("tool") in META_TOOLS],
        "judge": [a for a in tool_acts if a.get("tool") == JUDGE_TOOL],
        "sft_turns": export_sft_turns(runs, render=sft_render),
        # The three per-run LABEL surfaces ride via rlm-harness's shared run_label_bundle (the canonical
        # {surface: {run_id: fn(events)}} seam) — one bundle shape across consumers; `reward` is a
        # refused surface name (it raises). Output is byte-identical to the old comprehensions
        # (rubric_signal here also nests the opt-in judge's per-criterion observations).
        **run_label_bundle(runs, labels=run_labels, metrics=run_metrics, rubric_signal=rubric_signal),
    }


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m toolscout.rl_export",
                                 description="Export toolscout traces as a REWARD-FREE dataset bundle.")
    ap.add_argument("trace", nargs="+", help="trace file glob(s)")
    ap.add_argument("out", help="output json path")
    ap.add_argument("--sft-render", choices=["adapter"], default=None,
                    help="sft_turns as the exact request the planner's adapter sent (rlm-harness >= 2.0 traces)")
    args = ap.parse_args(argv)
    out = args.out
    paths = [p for g in args.trace for p in glob.glob(g)]
    runs = load_runs(*paths)
    bundle = export_dataset(runs, sft_render=args.sft_render)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(bundle, fh, ensure_ascii=False, indent=2, default=str)
    finalized = sum(1 for lab in bundle["labels"].values() if lab["finalized"])
    print(f"runs={len(runs)} ({finalized} finalized) | actions={len(bundle['actions'])} "
          f"(toolspace_ops={len(bundle['toolspace_ops'])}, judge={len(bundle['judge'])}) | "
          f"sft_turns={len(bundle['sft_turns'])} | reward-free -> {out}")


if __name__ == "__main__":
    main()
