#!/usr/bin/env python3
"""Extract deterministic qualitative case studies from a completed campaign.

The script never calls Ollama and never changes the campaign data. It reads the
per-block JSONL journals written under Q*/run_*/ and produces:

* qualitative_cases.json: complete machine-readable trajectories;
* qualitative_cases.md: a readable audit report with full text;
* qualitative_case_index.csv: one-row summaries of selected trajectories;
* qualitative_case_candidates.csv: all eligible trajectories, for auditability.

Selection is fixed before narrative interpretation:

1. Representative efficiency case: the eligible No Ensemble trajectory whose
   blind score gain is closest to the eligible No Ensemble median.
2. Guard mechanism case: a paired Full/No Regression Guard block in which the
   same proposal is rejected by Full for a critical regression and accepted by
   No Regression Guard. If several exist, a positive-delta divergence closest
   to the median positive delta is selected. Deterministic fallbacks are used
   when the ideal pattern is absent.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


CRITERIA = [
    "Factuality",
    "Coherence",
    "Evidentiary Support",
    "Depth of Analysis",
    "Linguistic Robustness",
]


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
    return records


def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def scalar(value: Any, default: Optional[float] = None) -> Optional[float]:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def integer(value: Any, default: int = 0) -> int:
    parsed = scalar(value)
    return int(parsed) if parsed is not None else default


def answer_hash(candidate: Mapping[str, Any]) -> str:
    existing = str(candidate.get("candidate_answer_sha256", ""))
    if existing:
        return existing
    text = str(candidate.get("candidate_answer", ""))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_key(record: Mapping[str, Any]) -> Tuple[int, int, str]:
    return (
        integer(record.get("question_index")),
        integer(record.get("run_id")),
        str(record.get("config", "")),
    )


def load_campaign(root: Path) -> List[Dict[str, Any]]:
    trajectories: List[Dict[str, Any]] = []
    block_dirs = sorted(
        {path.parent for path in root.glob("Q*/run_*/candidate_logs.jsonl")},
        key=lambda path: (integer(path.parent.name[1:]), integer(path.name.split("_")[-1])),
    )
    if not block_dirs:
        raise RuntimeError(
            f"No Q*/run_*/candidate_logs.jsonl files found under {root.resolve()}"
        )

    for block in block_dirs:
        required = {
            "finals": block / "final_outputs.jsonl",
            "iterations": block / "iteration_logs.jsonl",
            "candidates": block / "candidate_logs.jsonl",
            "summary": block / "ablation_summary.csv",
        }
        missing = [str(path) for path in required.values() if not path.exists()]
        if missing:
            raise RuntimeError(f"Incomplete block {block}: missing {missing}")

        finals = {record_key(item): item for item in read_jsonl(required["finals"])}
        iterations = {
            record_key(item): item for item in read_jsonl(required["iterations"])
        }
        candidates = {
            record_key(item): item for item in read_jsonl(required["candidates"])
        }
        summaries = {
            record_key(item): item for item in read_csv_rows(required["summary"])
        }

        direct_keys = [key for key in finals if key[2] == "Direct LLM"]
        if len(direct_keys) != 1:
            raise RuntimeError(f"{block}: expected one Direct LLM record")
        direct = finals[direct_keys[0]]
        direct_measurement = direct.get("blind_measurement", {})

        for key, candidate_record in candidates.items():
            if key not in iterations or key not in finals or key not in summaries:
                raise RuntimeError(f"{block}: unmatched trajectory record {key}")
            history = list(iterations[key].get("history", []))
            attempts = list(candidate_record.get("candidate_log", []))
            if not history:
                raise RuntimeError(f"{block}: trajectory {key} has no initial state")
            summary = summaries[key]
            final = finals[key]
            trajectories.append(
                {
                    "question_index": key[0],
                    "run_id": key[1],
                    "config": key[2],
                    "domain": final.get("domain"),
                    "split": final.get("split"),
                    "question": final.get("question"),
                    "block_directory": str(block),
                    "history": history,
                    "candidate_log": attempts,
                    "final_output": final,
                    "summary": summary,
                    "blind_initial_scores": dict(direct_measurement.get("scores", {})),
                    "blind_initial_score": scalar(final.get("initial_score")),
                    "blind_final_score": scalar(final.get("final_score")),
                    "blind_score_gain": scalar(final.get("score_gain"), 0.0),
                    "has_accepted": any(bool(item.get("accepted")) for item in attempts),
                    "has_rejected": any(not bool(item.get("accepted")) for item in attempts),
                }
            )
    return trajectories


def representative_no_ensemble(
    trajectories: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any]:
    pool = [
        item
        for item in trajectories
        if item["config"] == "No Ensemble"
        and item.get("has_accepted")
        and item.get("has_rejected")
    ]
    fallback_note = ""
    if not pool:
        pool = [item for item in trajectories if item["config"] == "No Ensemble"]
        fallback_note = "fallback: no No Ensemble trajectory contained both decisions"
    if not pool:
        raise RuntimeError("No Ensemble trajectory not found")
    gains = [float(item.get("blind_score_gain") or 0.0) for item in pool]
    median_gain = statistics.median(gains)
    chosen = min(
        pool,
        key=lambda item: (
            abs(float(item.get("blind_score_gain") or 0.0) - median_gain),
            int(item["question_index"]),
            int(item["run_id"]),
        ),
    )
    return {
        "label": "Case 1 — Representative No Ensemble trajectory",
        "selection_rule": (
            "Eligible No Ensemble trajectory with at least one accepted and one "
            "rejected proposal; blind gain closest to the eligible median."
            + (f" {fallback_note}." if fallback_note else "")
        ),
        "selection_reference_value": median_gain,
        "trajectory": chosen,
    }


def _candidate_by_iteration(
    trajectory: Mapping[str, Any], iteration: int
) -> Optional[Mapping[str, Any]]:
    return next(
        (
            candidate
            for candidate in trajectory.get("candidate_log", [])
            if integer(candidate.get("iteration")) == iteration
        ),
        None,
    )


def paired_guard_case(
    trajectories: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    by_block_config = {
        (int(item["question_index"]), int(item["run_id"]), str(item["config"])): item
        for item in trajectories
    }
    exact: List[Dict[str, Any]] = []
    guard_only: List[Dict[str, Any]] = []
    blocks = sorted({(key[0], key[1]) for key in by_block_config})
    for question_index, run_id in blocks:
        full = by_block_config.get((question_index, run_id, "Full"))
        no_guard = by_block_config.get(
            (question_index, run_id, "No Regression Guard")
        )
        if not full or not no_guard:
            continue
        for full_candidate in full.get("candidate_log", []):
            if full_candidate.get("decision_reason") != "critical_regression":
                continue
            iteration = integer(full_candidate.get("iteration"))
            paired_candidate = _candidate_by_iteration(no_guard, iteration)
            base = {
                "full": full,
                "no_guard": no_guard,
                "iteration": iteration,
                "full_candidate": full_candidate,
                "no_guard_candidate": paired_candidate,
                "delta": float(full_candidate.get("delta", 0.0)),
            }
            guard_only.append(base)
            if (
                paired_candidate
                and answer_hash(full_candidate) == answer_hash(paired_candidate)
                and bool(paired_candidate.get("accepted"))
            ):
                exact.append(base)

    fallback_note = ""
    pool = exact
    if not pool:
        pool = guard_only
        fallback_note = (
            "fallback: no identical proposal was rejected by Full and accepted by "
            "No Regression Guard; selected a Full critical-regression event and its "
            "matched block instead"
        )
    if not pool:
        # Final deterministic fallback: a paired block whose Full trajectory is
        # representative by blind gain. This keeps the report usable while making
        # the absence of an observed guard event explicit.
        paired = []
        for question_index, run_id in blocks:
            full = by_block_config.get((question_index, run_id, "Full"))
            no_guard = by_block_config.get(
                (question_index, run_id, "No Regression Guard")
            )
            if full and no_guard:
                paired.append(
                    {
                        "full": full,
                        "no_guard": no_guard,
                        "iteration": None,
                        "full_candidate": None,
                        "no_guard_candidate": None,
                        "delta": float(full.get("blind_score_gain") or 0.0),
                    }
                )
        if not paired:
            raise RuntimeError("No paired Full/No Regression Guard blocks found")
        median_gain = statistics.median(item["delta"] for item in paired)
        selected = min(
            paired,
            key=lambda item: (
                abs(item["delta"] - median_gain),
                int(item["full"]["question_index"]),
                int(item["full"]["run_id"]),
            ),
        )
        fallback_note = "fallback: no critical-regression rejection was observed"
        reference = median_gain
    else:
        positive = [item for item in pool if item["delta"] >= 0.0]
        selection_pool = positive or pool
        reference = statistics.median(item["delta"] for item in selection_pool)
        selected = min(
            selection_pool,
            key=lambda item: (
                abs(item["delta"] - reference),
                int(item["full"]["question_index"]),
                int(item["full"]["run_id"]),
                int(item["iteration"] or 0),
            ),
        )
    return {
        "label": "Case 2 — Paired regression-guard mechanism",
        "selection_rule": (
            "Same question and run under Full and No Regression Guard; prefer an "
            "identical positive-delta proposal rejected only for a critical "
            "regression, with delta closest to the eligible median."
            + (f" {fallback_note}." if fallback_note else "")
        ),
        "selection_reference_value": reference,
        "divergence_iteration": selected["iteration"],
        "full_candidate": selected["full_candidate"],
        "no_guard_candidate": selected["no_guard_candidate"],
        "trajectories": [selected["full"], selected["no_guard"]],
    }


def retained_state_before(
    history: Sequence[Mapping[str, Any]], iteration: int
) -> Mapping[str, Any]:
    eligible = [item for item in history if integer(item.get("iteration")) < iteration]
    if not eligible:
        return history[0]
    return max(eligible, key=lambda item: integer(item.get("iteration")))


def compact_trajectory(trajectory: Mapping[str, Any]) -> Dict[str, Any]:
    history = list(trajectory["history"])
    attempts: List[Dict[str, Any]] = []
    for candidate in trajectory["candidate_log"]:
        iteration = integer(candidate.get("iteration"))
        retained = retained_state_before(history, iteration)
        attempts.append(
            {
                "iteration": iteration,
                "focus_criterion": candidate.get("focus_criterion"),
                # This is the feedback that actually entered the next generator prompt.
                "guiding_critique": dict(retained.get("critique", {})),
                "retained_answer_before_proposal": retained.get("answer", ""),
                "candidate_answer": candidate.get("candidate_answer", ""),
                "current_scores": dict(candidate.get("current_scores", {})),
                "proposal_scores": dict(candidate.get("scores", {})),
                "current_overall": candidate.get("current_score"),
                "proposal_overall": candidate.get("overall_score"),
                "delta": candidate.get("delta"),
                "accepted": bool(candidate.get("accepted")),
                "decision_reason": candidate.get("decision_reason"),
                "critical_regressions": list(
                    candidate.get("critical_regressions", [])
                ),
                # This feedback evaluates the proposal after it was generated.
                "proposal_critique": dict(candidate.get("remarks", {})),
                "diagnostics": dict(candidate.get("diagnostics", {})),
                "recommendation": dict(candidate.get("recommendation", {})),
            }
        )
    final_output = trajectory["final_output"]
    final_history = history[-1]
    return {
        "question_index": trajectory["question_index"],
        "run_id": trajectory["run_id"],
        "config": trajectory["config"],
        "domain": trajectory.get("domain"),
        "split": trajectory.get("split"),
        "question": trajectory.get("question"),
        "initial_state": {
            "answer": history[0].get("answer", ""),
            "loop_scores": dict(history[0].get("scores", {})),
            "loop_critique": dict(history[0].get("critique", {})),
            "loop_overall": history[0].get("overall_score"),
            "blind_scores": trajectory.get("blind_initial_scores", {}),
            "blind_overall": trajectory.get("blind_initial_score"),
        },
        "attempts": attempts,
        "retained_final_state": {
            "answer": final_output.get("final_answer", final_history.get("answer", "")),
            "loop_scores": dict(final_history.get("scores", {})),
            "loop_overall": final_history.get("overall_score"),
            "retained_iteration": final_history.get("iteration"),
            "blind_scores": dict(final_output.get("blind_final_scores", {})),
            "blind_raw_scores": dict(final_output.get("blind_final_raw_scores", {})),
            "blind_penalty_vector": dict(
                final_output.get("blind_final_penalty_vector", {})
            ),
            "blind_overall": trajectory.get("blind_final_score"),
            "blind_gain": trajectory.get("blind_score_gain"),
            "blind_remarks": dict(final_output.get("blind_final_remarks", {})),
            "blind_diagnostics": dict(
                final_output.get("blind_final_diagnostics", {})
            ),
        },
        "final_decision": {
            "stopping_reason": trajectory["summary"].get("stopping_reason"),
            "refinement_attempts": integer(
                trajectory["summary"].get("refinement_attempts")
            ),
            "accepted_revisions": integer(
                trajectory["summary"].get("accepted_revisions")
            ),
            "rejected_candidates": integer(
                trajectory["summary"].get("rejected_candidates")
            ),
            "operational_tokens": integer(
                trajectory["summary"].get("operational_tokens")
            ),
        },
        "source_directory": trajectory.get("block_directory"),
    }


def fmt(value: Any, digits: int = 4) -> str:
    number = scalar(value)
    return "NA" if number is None else f"{number:.{digits}f}"


def md_escape(value: Any) -> str:
    return str(value or "").replace("|", "\\|")


def write_markdown(path: Path, payload: Mapping[str, Any]) -> None:
    lines: List[str] = [
        "# Qualitative case-study audit",
        "",
        "These examples were selected by deterministic rules specified before "
        "narrative interpretation. They are illustrative and do not replace the "
        "question-level statistical analysis.",
        "",
    ]
    for case in payload["cases"]:
        lines.extend(
            [
                f"## {case['label']}",
                "",
                f"**Selection rule.** {case['selection_rule']}",
                "",
            ]
        )
        if case.get("divergence_iteration") is not None:
            lines.append(
                f"Preselected divergence iteration: {case['divergence_iteration']}."
            )
            lines.append("")
        for trajectory in case["trajectories"]:
            lines.extend(
                [
                    f"### Q{trajectory['question_index']}, run {trajectory['run_id']} — "
                    f"{trajectory['config']}",
                    "",
                    f"**Domain:** {trajectory.get('domain', '')}",
                    "",
                    f"**Question:** {trajectory.get('question', '')}",
                    "",
                    "#### Decision trace",
                    "",
                    "| Iteration | Focus | Current | Proposal | Delta | Decision | Reason |",
                    "|---:|---|---:|---:|---:|---|---|",
                ]
            )
            for attempt in trajectory["attempts"]:
                lines.append(
                    "| {iteration} | {focus} | {current} | {proposal} | {delta} | "
                    "{decision} | {reason} |".format(
                        iteration=attempt["iteration"],
                        focus=md_escape(attempt.get("focus_criterion")),
                        current=fmt(attempt.get("current_overall")),
                        proposal=fmt(attempt.get("proposal_overall")),
                        delta=fmt(attempt.get("delta")),
                        decision="accepted" if attempt.get("accepted") else "rejected",
                        reason=md_escape(attempt.get("decision_reason")),
                    )
                )
            lines.extend(
                [
                    "",
                    "#### Five-criterion evolution (adjusted loop scores, 1–5)",
                    "",
                    "| Iteration | State | " + " | ".join(CRITERIA) + " |",
                    "|---:|---|" + "---:|" * len(CRITERIA),
                ]
            )
            initial_scores = trajectory["initial_state"]["loop_scores"]
            lines.append(
                "| 0 | retained A0 | "
                + " | ".join(fmt(initial_scores.get(c), 2) for c in CRITERIA)
                + " |"
            )
            for attempt in trajectory["attempts"]:
                proposal_scores = attempt["proposal_scores"]
                state = "proposal accepted" if attempt["accepted"] else "proposal rejected"
                lines.append(
                    f"| {attempt['iteration']} | {state} | "
                    + " | ".join(fmt(proposal_scores.get(c), 2) for c in CRITERIA)
                    + " |"
                )
            final = trajectory["retained_final_state"]
            decision = trajectory["final_decision"]
            lines.extend(
                [
                    "",
                    "#### Initial response",
                    "",
                    str(trajectory["initial_state"]["answer"]),
                    "",
                    "#### Initial Loop Evaluator critique used to guide refinement",
                    "",
                ]
            )
            for criterion, remark in trajectory["initial_state"]["loop_critique"].items():
                lines.append(f"- **{criterion}:** {remark}")
            for attempt in trajectory["attempts"]:
                lines.extend(
                    [
                        "",
                        f"#### Iteration {attempt['iteration']} proposal "
                        f"({'accepted' if attempt['accepted'] else 'rejected'})",
                        "",
                        str(attempt["candidate_answer"]),
                        "",
                        "**Post-proposal Loop Evaluator critique:**",
                        "",
                    ]
                )
                for criterion, remark in attempt["proposal_critique"].items():
                    lines.append(f"- **{criterion}:** {remark}")
                if attempt["critical_regressions"]:
                    lines.append("")
                    lines.append(
                        "**Recorded critical regressions:** "
                        + json.dumps(attempt["critical_regressions"], ensure_ascii=False)
                    )
            lines.extend(
                [
                    "",
                    "#### Retained final response and stopping decision",
                    "",
                    str(final["answer"]),
                    "",
                    f"Blind outcome: {fmt(final['blind_overall'])}; "
                    f"gain from shared A0: {fmt(final['blind_gain'])}. "
                    f"Stopping reason: `{decision['stopping_reason']}`. "
                    f"Attempts: {decision['refinement_attempts']}; accepted revisions: "
                    f"{decision['accepted_revisions']}; rejected proposals: "
                    f"{decision['rejected_candidates']}; operational tokens: "
                    f"{decision['operational_tokens']}.",
                    "",
                ]
            )
    path.write_text("\n".join(lines), encoding="utf-8")


def write_csv(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    materialized = list(rows)
    if not materialized:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(materialized[0].keys()))
        writer.writeheader()
        writer.writerows(materialized)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract deterministic qualitative cases from final campaign logs"
    )
    parser.add_argument(
        "--results-dir",
        required=True,
        type=Path,
        help="Campaign root containing Q*/run_* folders",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("Qualitative_Cases"),
        help="Destination directory (default: Qualitative_Cases)",
    )
    args = parser.parse_args()

    trajectories = load_campaign(args.results_dir)
    case1 = representative_no_ensemble(trajectories)
    case2 = paired_guard_case(trajectories)
    cases = [
        {
            "label": case1["label"],
            "selection_rule": case1["selection_rule"],
            "selection_reference_value": case1["selection_reference_value"],
            "trajectories": [compact_trajectory(case1["trajectory"])],
        },
        {
            "label": case2["label"],
            "selection_rule": case2["selection_rule"],
            "selection_reference_value": case2["selection_reference_value"],
            "divergence_iteration": case2["divergence_iteration"],
            "trajectories": [
                compact_trajectory(item) for item in case2["trajectories"]
            ],
        },
    ]
    payload = {
        "selection_is_deterministic": True,
        "selection_uses_blind_outcomes_only_for_median_representativeness": True,
        "interpretation_note": (
            "Illustrative process evidence only; not an additional statistical test. "
            "Loop scores are evaluator-assessed and factuality is not source-verified."
        ),
        "cases": cases,
    }

    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "qualitative_cases.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_markdown(args.output_dir / "qualitative_cases.md", payload)

    selected_rows: List[Dict[str, Any]] = []
    for case in cases:
        for trajectory in case["trajectories"]:
            selected_rows.append(
                {
                    "case": case["label"],
                    "question_index": trajectory["question_index"],
                    "run_id": trajectory["run_id"],
                    "config": trajectory["config"],
                    "domain": trajectory.get("domain"),
                    "blind_initial_score": trajectory["initial_state"].get(
                        "blind_overall"
                    ),
                    "blind_final_score": trajectory["retained_final_state"].get(
                        "blind_overall"
                    ),
                    "blind_gain": trajectory["retained_final_state"].get("blind_gain"),
                    "refinement_attempts": trajectory["final_decision"][
                        "refinement_attempts"
                    ],
                    "accepted_revisions": trajectory["final_decision"][
                        "accepted_revisions"
                    ],
                    "rejected_candidates": trajectory["final_decision"][
                        "rejected_candidates"
                    ],
                    "stopping_reason": trajectory["final_decision"]["stopping_reason"],
                    "source_directory": trajectory["source_directory"],
                }
            )
    write_csv(args.output_dir / "qualitative_case_index.csv", selected_rows)

    candidate_rows = []
    for trajectory in trajectories:
        candidate_rows.append(
            {
                "question_index": trajectory["question_index"],
                "run_id": trajectory["run_id"],
                "config": trajectory["config"],
                "domain": trajectory.get("domain"),
                "blind_gain": trajectory.get("blind_score_gain"),
                "has_accepted": trajectory.get("has_accepted"),
                "has_rejected": trajectory.get("has_rejected"),
                "critical_regression_count": sum(
                    item.get("decision_reason") == "critical_regression"
                    for item in trajectory["candidate_log"]
                ),
                "attempts": len(trajectory["candidate_log"]),
            }
        )
    write_csv(
        args.output_dir / "qualitative_case_candidates.csv", candidate_rows
    )

    print(f"Loaded {len(trajectories)} iterative trajectories")
    print(f"Selected {len(selected_rows)} trajectories across {len(cases)} cases")
    print(f"Wrote outputs to {args.output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
