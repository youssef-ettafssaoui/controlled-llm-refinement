#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Offline smoke test for strict_cross_model_factorial_benchmark_v5.py.

The test monkeypatches Ollama, so it needs no server and no downloaded model.
It validates control flow and methodological invariants, not language quality.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import pandas as pd

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "nash_mpl_cache"))
Path(os.environ["MPLCONFIGDIR"]).mkdir(parents=True, exist_ok=True)
try:
    import ollama as _ollama_dependency  # noqa: F401
except ModuleNotFoundError:
    # The framework imports ollama at module load. Inject a minimal module so
    # this explicitly-offline test can run even before dependencies are installed.
    ollama_stub = types.ModuleType("ollama")
    ollama_stub.chat = lambda **_: None
    ollama_stub.list = lambda: None
    sys.modules["ollama"] = ollama_stub
import strict_cross_model_factorial_benchmark_v5 as m  # noqa: E402


class FakeMessage:
    def __init__(self, content: str):
        self.content = content

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class FakeChatResponse:
    """Object-shaped Ollama response deliberately has no .get() method."""

    def __init__(self, content: str, prompt_tokens: int = 23, completion_tokens: int = 11):
        self.message = FakeMessage(content)
        self.prompt_eval_count = prompt_tokens
        self.eval_count = completion_tokens
        self.done_reason = "stop"

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class FakeModelRecord:
    def __init__(self, name: str):
        self.model = name
        self.digest = f"sha256:{hashlib.sha256(name.encode()).hexdigest()}"
        self.size = 1_234_567
        self.modified_at = "2026-01-01T00:00:00Z"


class FakeListResponse:
    def __init__(self, names: Sequence[str]):
        self.models = [FakeModelRecord(name) for name in names]


class FakeOllamaBackend:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.invalid_temperatures: Set[float] = set()
        self.invalid_eval_models: Set[str] = set()
        self.fail_once: Optional[Tuple[int, str]] = None
        self.force_nondeterministic_generation = False
        self.generation_nonce = 0

    @staticmethod
    def _messages(kwargs: Dict[str, Any]) -> Tuple[str, str]:
        messages = kwargs.get("messages") or []
        system = next(
            (entry.get("content", "") for entry in messages if entry.get("role") == "system"),
            "",
        )
        user = next(
            (entry.get("content", "") for entry in messages if entry.get("role") == "user"),
            "",
        )
        return system, user

    def chat(self, **kwargs: Any) -> FakeChatResponse:
        model = str(kwargs.get("model"))
        options = kwargs.get("options") or {}
        seed = int(options.get("seed", 0))
        temperature = float(options.get("temperature", 0.0))
        structured = kwargs.get("format") is not None
        system, user = self._messages(kwargs)
        self.calls.append(
            {
                "model": model,
                "seed": seed,
                "temperature": temperature,
                "structured": structured,
                "system": system,
                "user": user,
            }
        )

        if structured:
            should_fail_once = (
                self.fail_once is not None
                and seed == self.fail_once[0]
                and self.fail_once[1] in user
            )
            if (
                model in self.invalid_eval_models
                or temperature in self.invalid_temperatures
                or should_fail_once
            ):
                return FakeChatResponse("not valid JSON")

            digest = int(hashlib.sha256(f"{seed}|{user}".encode()).hexdigest()[:8], 16)
            base = 3.0 + (digest % 9) / 10.0
            scores = {
                criterion: round(min(4.7, base + index * 0.05), 2)
                for index, criterion in enumerate(m.EVALUATION_CRITERIA)
            }
            payload = {
                "scores": scores,
                "remarks": {
                    criterion: f"offline remark: {criterion}"
                    for criterion in m.EVALUATION_CRITERIA
                },
                "diagnostics": {
                    "has_meta_commentary": False,
                    "citation_mismatch_detected": False,
                    "unsupported_claims_detected": False,
                    "redundancy_detected": False,
                    "main_weakness": "Add one more concrete source.",
                },
                "recommendation": {
                    "next_focus_criterion": "Factuality",
                    "acceptability": "revise",
                    "revision_instruction": "Add verifiable evidence.",
                },
            }
            return FakeChatResponse(json.dumps(payload))

        self.generation_nonce += 1
        nonce_text = (
            f" backend nonce {self.generation_nonce}."
            if self.force_nondeterministic_generation
            else ""
        )
        text = (
            f"Generated answer from {model} with deterministic seed {seed}. "
            "It gives a direct explanation, a concrete example, a limitation, "
            f"and a cautious evidence statement.{nonce_text}"
        )
        return FakeChatResponse(text)


BACKEND = FakeOllamaBackend()
KNOWN_MODELS = {
    m.RESPONDER_MODEL,
    m.EVALUATOR_MODEL,
    m.BLIND_EVAL_MODEL,
    "qwen2.5:7b",
    "mistral-nemo:12b",
    "gemma3:12b",
    "llama3.2:3b",
    "same-model",
}
m.ollama.chat = BACKEND.chat
m.ollama.list = lambda: FakeListResponse(sorted(KNOWN_MODELS))

SMOKE_ROOT = Path(tempfile.mkdtemp(prefix="nash_final_smoke_"))
FAILURES: List[str] = []


def check(label: str, condition: Any) -> None:
    passed = bool(condition)
    print(f"[{'OK  ' if passed else 'FAIL'}] {label}")
    if not passed:
        FAILURES.append(label)


def expect_raises(label: str, exception_type: type[BaseException], callback: Any) -> None:
    try:
        callback()
    except exception_type:
        check(label, True)
    except Exception as exc:  # pragma: no cover - diagnostic path
        check(f"{label} (raised {type(exc).__name__}, expected {exception_type.__name__})", False)
    else:
        check(label, False)


print(f"Smoke-test workspace: {SMOKE_ROOT}")
print("=" * 78)
print("STEP 1 — modern Ollama object responses and model metadata")
print("=" * 78)

model_record = m.check_ollama_model_available(m.RESPONDER_MODEL)
check("object-shaped ollama.list() is supported", model_record["name"] == m.RESPONDER_MODEL)
check("model digest comes from the list record", str(model_record["digest"]).startswith("sha256:"))
m.reset_accounting()
m.start_seed_block(1000)
direct_text = m.generate_initial_answer("Object response test?")
check("object-shaped chat response is supported without response.get()", "Generated answer" in direct_text)
check("call attempts and successful calls are both journalled", m._run_token_usage["calls"] == 1 and m._run_token_usage["successful_calls"] == 1)
check("num_ctx is explicit in the call journal", m._llm_call_journal[-1]["num_ctx"] == m.OLLAMA_NUM_CTX)


print("\n" + "=" * 78)
print("STEP 2 — complete paired ablation block")
print("=" * 78)

BACKEND.calls.clear()
suite_dir = SMOKE_ROOT / "suite"
baseline, results, frame = m.run_ablation_suite(
    "Offline paired-block validation question?",
    suite_dir,
    question_index=3,
    run_id=2,
    domain="Smoke",
    max_iterations=2,
)
by_config = {result["config"]: result for result in results}
check("summary contains Direct LLM plus four ablations", len(frame) == 5)
check(
    "public configuration names are final",
    set(frame["config"])
    == {"Direct LLM", "Full", "No Regression Guard", "No Ensemble", "No Strict Eval"},
)
shared_initials = {result["history"][0]["answer"] for result in results}
check("all four ablations reuse the exact same A0", shared_initials == {baseline["answer"]})
check("all five rows share one blind initial score", frame["initial_score"].nunique() == 1)
check("all five reported measurements use one effective seed", frame["comparison_seed_effective"].nunique() == 1)
direct_row = frame[frame["config"] == "Direct LLM"].iloc[0]
check("Direct LLM has zero refinement attempts", direct_row["refinement_attempts"] == 0)
check("Direct LLM has exactly one evaluated version", direct_row["evaluated_versions"] == 1)
check("operational cost excludes blind-measurement tokens", (frame["operational_tokens"] <= frame["total_tokens"]).all())
check("deprecated use_pareto is absent from the public CSV", "use_pareto" not in frame.columns)
check("question and domain metadata are preserved", frame["question"].iloc[0].endswith("?") and frame["domain"].iloc[0] == "Smoke")

for name, result in by_config.items():
    check(f"{name}: at least one candidate was evaluated", len(result["candidate_log"]) >= 1)
    first = result["candidate_log"][0]
    check(f"{name}: explicit decision_reason is journalled", first["decision_reason"] in {"accepted", "below_gamma", "critical_regression", "evaluator_veto"})
    check(f"{name}: raw scores and penalties are journalled", set(first["raw_scores"]) == set(m.EVALUATION_CRITERIA) and set(first["penalty_vector"]) == set(m.EVALUATION_CRITERIA))
    check(f"{name}: ensemble provenance is journalled", "ensemble_success_count" in first and "ensemble_degraded" in first)

expected_file_counts = {
    "final_outputs.jsonl": 5,
    "iteration_logs.jsonl": 4,
    "candidate_logs.jsonl": 4,
}
for filename, expected_count in expected_file_counts.items():
    path = suite_dir / filename
    check(f"{filename} exists", path.exists())
    count = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    check(f"{filename} has exactly {expected_count} records", count == expected_count)
check("call_journal.jsonl exists", (suite_dir / "call_journal.jsonl").exists())

blind_calls = [
    call for call in BACKEND.calls if call["model"] == m.BLIND_EVAL_MODEL and call["structured"]
]
check("one successful blind call was made for each of five answers", len(blind_calls) == 5)
check("all five blind calls used exactly one common seed", len({call["seed"] for call in blind_calls}) == 1)


print("\n" + "=" * 78)
print("STEP 3 — acceptance and stopping semantics")
print("=" * 78)

current_scores = {criterion: 3.8 for criterion in m.EVALUATION_CRITERIA}
regressing_scores = dict(current_scores)
regressing_scores["Factuality"] = 3.2
regressing_scores["Coherence"] = 4.8
regressing_scores["Depth of Analysis"] = 4.8
regressing_scores["Linguistic Robustness"] = 4.8
decision = m.acceptance_decision(
    m.calculate_overall_score(current_scores),
    m.calculate_overall_score(regressing_scores),
    current_scores,
    regressing_scores,
    use_regression_guard=True,
)
check("critical regression is rejected despite scalar improvement", not decision["accepted"] and decision["decision_reason"] == "critical_regression")
check("critical regression details name Factuality", decision["critical_regressions"][0]["criterion"] == "Factuality")
unguarded = m.acceptance_decision(
    m.calculate_overall_score(current_scores),
    m.calculate_overall_score(regressing_scores),
    current_scores,
    regressing_scores,
    use_regression_guard=False,
)
check("No Regression Guard uses the scalar gain rule", unguarded["accepted"])

rejection_detector = m.DynamicEquilibriumDetector(window_size=3, tolerance=0.01, max_retries=2)
rejection_detector.update(0.03, False)
rejection_detector.update(0.03, False)
check("SC2 reports rejection_streak specifically", rejection_detector.should_stop() == (True, "rejection_streak"))
average_detector = m.DynamicEquilibriumDetector(window_size=3, tolerance=0.01, max_retries=99)
for delta in (0.005, -0.01, 0.008):
    average_detector.update(delta, False)
check("SC2 reports low_moving_average specifically", average_detector.should_stop() == (True, "low_moving_average"))
check("SC1 returns None only at complete 5/5 saturation", m.determine_focus_criterion({criterion: 5.0 for criterion in m.EVALUATION_CRITERIA}) is None)


print("\n" + "=" * 78)
print("STEP 4 — strict ensemble and synchronized blind retries")
print("=" * 78)

BACKEND.invalid_temperatures = {0.3, 0.5}
expect_raises(
    "confirmatory ensemble refuses a 1/3 partial result",
    RuntimeError,
    lambda: m.ensemble_evaluation("Q?", "A", minimum_successful=3),
)
BACKEND.invalid_temperatures.clear()

BACKEND.calls.clear()
BACKEND.fail_once = (123, "FAIL_ONCE")
m.reset_accounting()
measured = m.blind_measurement_batch(
    "Synchronized retry?",
    {"A": "ordinary A", "B": "FAIL_ONCE", "C": "ordinary C"},
    comparison_seed=123,
    max_rounds=2,
)
BACKEND.fail_once = None
check("a partial first round causes a complete second round", all(item["measurement_round"] == 2 for item in measured.values()))
check("reported outputs all use the second round's common seed", {item["comparison_seed_effective"] for item in measured.values()} == {124})
retry_calls = [call for call in BACKEND.calls if call["model"] == m.BLIND_EVAL_MODEL]
check("every answer was measured in both rounds", len(retry_calls) == 6)
check("round seeds are synchronized across all answers", [call["seed"] for call in retry_calls] == [123, 123, 123, 124, 124, 124])

BACKEND.invalid_eval_models = {m.EVALUATOR_MODEL}
expect_raises(
    "persistent internal-evaluator failure raises instead of imputing 3/5",
    RuntimeError,
    lambda: m.evaluate_answer("Q?", "A", use_ensemble=False, max_attempts=2),
)
BACKEND.invalid_eval_models.clear()


print("\n" + "=" * 78)
print("STEP 5 — explicit roles under a model-name collision")
print("=" * 78)

old_responder, old_evaluator = m.RESPONDER_MODEL, m.EVALUATOR_MODEL
m.RESPONDER_MODEL = m.EVALUATOR_MODEL = "same-model"
m.reset_accounting()
m.start_seed_block(9000)
try:
    m.run_adaptive_pipeline("Same-model role test?", max_iterations=1, use_ensemble=False)
    check("generator calls remain in the generator bucket", m._role_usage["generator"]["calls"] > 0)
    check("evaluator calls remain in the loop-evaluator bucket", m._role_usage["loop_evaluator"]["calls"] > 0)
finally:
    m.RESPONDER_MODEL, m.EVALUATOR_MODEL = old_responder, old_evaluator


print("\n" + "=" * 78)
print("STEP 6 — atomic persistence")
print("=" * 78)

atomic_target = SMOKE_ROOT / "atomic.txt"
m.atomic_write_text(atomic_target, "old valid content")
original_replace = m.os.replace


def raising_replace(source: Any, target: Any) -> None:
    raise OSError("simulated replace failure")


m.os.replace = raising_replace
try:
    expect_raises(
        "atomic write surfaces a replacement failure",
        OSError,
        lambda: m.atomic_write_text(atomic_target, "new incomplete content"),
    )
finally:
    m.os.replace = original_replace
check("a failed atomic replacement preserves the previous file", atomic_target.read_text() == "old valid content")

old_final_outputs = (suite_dir / "final_outputs.jsonl").read_bytes()
BACKEND.invalid_eval_models = {m.EVALUATOR_MODEL}
try:
    try:
        m.run_ablation_suite(
            "Offline paired-block validation question?",
            suite_dir,
            question_index=3,
            run_id=2,
            max_iterations=1,
        )
    except RuntimeError:
        pass
finally:
    BACKEND.invalid_eval_models.clear()
check("a failed rerun leaves the prior successful JSONL untouched", (suite_dir / "final_outputs.jsonl").read_bytes() == old_final_outputs)


print("\n" + "=" * 78)
print("STEP 7 — question-level statistics, sensitivity and manifest")
print("=" * 78)

synthetic_rows: List[Dict[str, Any]] = []
config_scores = {
    "Direct LLM": 0.50,
    "Full": 0.64,
    "No Regression Guard": 0.62,
    "No Ensemble": 0.70,
    "No Strict Eval": 0.58,
}
for question_index in range(1, 5):
    for run_id in (1, 2):
        for config, base_score in config_scores.items():
            score = base_score + question_index * 0.005 + run_id * 0.001
            row: Dict[str, Any] = {
                "question_index": question_index,
                "run_id": run_id,
                "domain": "Domain A" if question_index <= 2 else "Domain B",
                "split": "confirmatory",
                "question": f"Synthetic question {question_index}?",
                "config": config,
                "initial_score": 0.50,
                "final_score": score,
                "score_gain": score - 0.50,
                "internal_initial_score": 0.51,
                "internal_final_score": score,
                "internal_score_gain": score - 0.51,
                "best_score": score,
                "best_iteration": 1,
                "refinement_attempts": 2 if config != "Direct LLM" else 0,
                "evaluated_versions": 3 if config != "Direct LLM" else 1,
                "accepted_states": 2 if config != "Direct LLM" else 1,
                "accepted_revisions": 1 if config != "Direct LLM" else 0,
                "accepted_candidates": 1 if config != "Direct LLM" else 0,
                "rejected_candidates": 1 if config != "Direct LLM" else 0,
                "total_candidates": 2 if config != "Direct LLM" else 0,
                "generator_calls": 3 if config != "Direct LLM" else 1,
                "evaluator_calls": 9 if config != "Direct LLM" else 1,
                "operational_tokens": 1000 if config == "Direct LLM" else 9000,
                "total_tokens": 1200 if config == "Direct LLM" else 9500,
                "wall_time_s": 1.0,
            }
            raw_value = 1.0 + 4.0 * score
            for criterion in m.EVALUATION_CRITERIA:
                slug = m._criterion_column(criterion)
                row[f"blind_raw_{slug}"] = raw_value
                row[f"blind_penalty_{slug}"] = 0.0
            synthetic_rows.append(row)
synthetic = pd.DataFrame(synthetic_rows)
stats_dir = SMOKE_ROOT / "stats"
summary = m.build_mean_std_summary(synthetic, stats_dir)
tests = m.run_wilcoxon_tests(synthetic, stats_dir, bootstrap_resamples=250)
sensitivity = m.run_measurement_penalty_sensitivity(synthetic, stats_dir)
domain_summary = m.build_domain_summary(synthetic, stats_dir)
best_count = m.build_best_count_table(synthetic)
efficiency = m.build_efficiency_table(synthetic)
m.create_human_validation_template(synthetic, stats_dir, raters_per_answer=1)
m.plot_global_ablation_results(synthetic, stats_dir / "plots")
check("descriptive summary declares question-level statistical units", set(summary["statistical_unit"]) == {"question_mean_across_runs"})
check("three primary pre-specified comparisons are present", (tests["role"] == "primary_pre_specified").sum() == 3)
check("primary tests use four question-level pairs, not eight run rows", set(tests.loc[tests["role"] == "primary_pre_specified", "n_pairs"]) == {4})
check("Holm p-values are populated only for primary tests", tests.loc[tests["role"] == "primary_pre_specified", "holm_p_value"].notna().all() and tests.loc[tests["role"] == "secondary_exploratory", "holm_p_value"].isna().all())
check("effect sizes and bootstrap intervals are emitted", {"cohens_dz", "rank_biserial_r", "ci95_low", "ci95_high"}.issubset(tests.columns))
check("penalty sensitivity is explicitly measurement-only", set(sensitivity["scope"]) == {"measurement_only_fixed_outputs_not_full_loop"})
check("domain summary preserves both synthetic domains", set(domain_summary["domain"]) == {"Domain A", "Domain B"})
check("best-count and efficiency tables contain all five conditions", len(best_count) == 5 and len(efficiency) == 5)
check("global quality and cost plots are generated", (stats_dir / "plots" / "global_final_quality.png").exists() and (stats_dir / "plots" / "global_quality_cost_tradeoff.png").exists())
check("blinded human-validation template is generated", (stats_dir / "human_validation_blinded_template.csv").exists())

manifest = m.write_configuration_manifest(stats_dir / "manifest", questions=["Q1", "Q2"])
check("manifest records source and question hashes", bool(manifest["code_sha256"]) and bool(manifest["questions_sha256"]))
check("manifest records model digest from ollama.list()", str(manifest["blind_eval_model_digest"]).startswith("sha256:"))
check("manifest records package and hardware fields", "package_versions" in manifest and "gpu_inventory" in manifest)


print("\n" + "=" * 78)
print("STEP 8 - factorial design, public loaders and interaction analysis")
print("=" * 78)

BACKEND.calls.clear()
BACKEND.force_nondeterministic_generation = True
factorial_dir = SMOKE_ROOT / "factorial_suite"
factorial_baseline, factorial_results, factorial_frame = m.run_factorial_suite(
    "Offline factorial validation question?",
    factorial_dir,
    question_index=7,
    run_id=1,
    domain="Smoke Factorial",
    max_iterations=4,
    use_ensemble=False,
    require_prefix_match=True,
)
BACKEND.force_nondeterministic_generation = False
factorial_names = {
    "Direct LLM",
    "Cross Dynamic",
    "Same Dynamic",
    "Cross Hard-Cap",
    "Same Hard-Cap",
}
check("factorial suite emits the five pre-specified conditions", set(factorial_frame["config"]) == factorial_names)
check(
    "factorial cells reuse exactly one shared A0",
    {item["history"][0]["answer"] for item in factorial_results}
    == {factorial_baseline["answer"]},
)
check(
    "cross and same loop evaluators are logged explicitly",
    set(factorial_frame.loc[factorial_frame["config"] != "Direct LLM", "evaluator_mode"])
    == {"cross_model", "same_model"},
)
check(
    "dynamic and hard-cap stopping policies are both present",
    set(factorial_frame.loc[factorial_frame["config"] != "Direct LLM", "stopping_policy"])
    == {"dynamic", "hard_cap_only"},
)
check(
    "matched dynamic and hard-cap prefixes pass the strict audit",
    factorial_frame.loc[factorial_frame["config"] != "Direct LLM", "prefix_match"].all(),
)
iterative_factorial = factorial_frame[
    factorial_frame["config"] != "Direct LLM"
]
check(
    "factorial pairs are derived from one physical master per evaluator mode",
    iterative_factorial.groupby("evaluator_mode")["shared_master_id"].nunique().eq(1).all()
    and iterative_factorial.groupby("evaluator_mode").size().eq(2).all(),
)
check(
    "only Dynamic rows are marked as derived prefixes",
    set(
        iterative_factorial.loc[
            iterative_factorial["derived_from_shared_master"], "stopping_policy"
        ]
    )
    == {"dynamic"},
)
check(
    "nondeterministic backend cannot split a shared factorial pair",
    all(
        dynamic["candidate_log"][index]["candidate_answer_sha256"]
        == hard_cap["candidate_log"][index]["candidate_answer_sha256"]
        for mode in ("cross_model", "same_model")
        for dynamic in [
            next(
                item
                for item in factorial_results
                if item["evaluator_mode"] == mode
                and item["stopping_policy"] == "dynamic"
            )
        ]
        for hard_cap in [
            next(
                item
                for item in factorial_results
                if item["evaluator_mode"] == mode
                and item["stopping_policy"] == "hard_cap_only"
            )
        ]
        for index in range(len(dynamic["candidate_log"]))
    ),
)
check(
    "dynamic prefix cost never exceeds its hard-cap master cost",
    all(
        dynamic["cost_log"]["total_tokens"]
        <= hard_cap["cost_log"]["total_tokens"]
        and dynamic["cost_log"]["refinement_attempts"]
        <= hard_cap["cost_log"]["refinement_attempts"]
        for mode in ("cross_model", "same_model")
        for dynamic in [
            next(
                item
                for item in factorial_results
                if item["evaluator_mode"] == mode
                and item["stopping_policy"] == "dynamic"
            )
        ]
        for hard_cap in [
            next(
                item
                for item in factorial_results
                if item["evaluator_mode"] == mode
                and item["stopping_policy"] == "hard_cap_only"
            )
        ]
    ),
)
check("factorial block writes its dedicated summary", (factorial_dir / "factorial_summary.csv").exists())

benchmark_dir = SMOKE_ROOT / "benchmark_inputs"
benchmark_dir.mkdir(parents=True, exist_ok=True)
mt_path = benchmark_dir / "mt.jsonl"
mt_path.write_text(
    json.dumps(
        {
            "question_id": 101,
            "category": "writing",
            "turns": ["Write a concise memo.", "Now revise it."],
            "reference": ["Reference one", "Reference two"],
        }
    )
    + "\n",
    encoding="utf-8",
)
mt_specs = m.load_public_benchmark(
    "mt_bench_first_turn", benchmark_file=mt_path
)
check("MT-Bench loader uses only the first turn", mt_specs[0]["question"] == "Write a concise memo." and mt_specs[0]["source_turn"] == 1)
check("MT-Bench identity and category are preserved", mt_specs[0]["benchmark_id"] == "101" and mt_specs[0]["domain"] == "writing")

flask_path = benchmark_dir / "flask.jsonl"
flask_path.write_text(
    json.dumps(
        {
            "id": "hard-1",
            "instruction": "Explain the mechanism under uncertainty.",
            "domain": "science",
            "difficulty": "hard",
            "skill_set": ["robustness", "reasoning"],
        }
    )
    + "\n",
    encoding="utf-8",
)
flask_specs = m.load_public_benchmark("flask_hard", benchmark_file=flask_path)
check("FLASK-Hard loader accepts official-style instruction records", flask_specs[0]["question"].startswith("Explain") and flask_specs[0]["benchmark_id"] == "hard-1")
check("FLASK-Hard metadata is retained", flask_specs[0]["difficulty"] == "hard" and flask_specs[0]["skills"] == ["robustness", "reasoning"])

campaign_dir = SMOKE_ROOT / "factorial_campaign"
campaign_summary, campaign_failures = m.run_factorial_campaign(
    flask_specs,
    campaign_dir,
    n_runs=1,
    max_iterations=3,
    use_ensemble=False,
    require_prefix_match=True,
)
check("one-question factorial campaign completes without failed blocks", len(campaign_summary) == 5 and campaign_failures.empty)
check("factorial campaign writes global results and interaction analysis", (campaign_dir / "global_factorial_results.csv").exists() and (campaign_dir / "factorial_interaction.csv").exists())
check("public benchmark subgroup summaries are generated", (campaign_dir / "public_benchmark_summary.csv").exists() and (campaign_dir / "public_benchmark_skill_summary.csv").exists())

factorial_rows: List[Dict[str, Any]] = []
factorial_scores = {
    "Direct LLM": 0.55,
    "Cross Dynamic": 0.70,
    "Same Dynamic": 0.66,
    "Cross Hard-Cap": 0.68,
    "Same Hard-Cap": 0.67,
}
for question_index in range(1, 5):
    for run_id in (1, 2):
        for config, base_score in factorial_scores.items():
            is_direct = config == "Direct LLM"
            is_dynamic = "Dynamic" in config
            factorial_rows.append(
                {
                    "question_index": question_index,
                    "run_id": run_id,
                    "config": config,
                    "final_score": base_score + 0.001 * question_index,
                    "initial_score": 0.55,
                    "score_gain": base_score - 0.55,
                    "refinement_attempts": 0 if is_direct else (3 if is_dynamic else 8),
                    "operational_tokens": 1000 if is_direct else (8000 if is_dynamic else 16000),
                    "total_tokens": 1200 if is_direct else (8500 if is_dynamic else 16500),
                    "best_iteration": 0 if is_direct else 1,
                }
            )
factorial_synthetic = pd.DataFrame(factorial_rows)
factorial_stats_dir = SMOKE_ROOT / "factorial_stats"
factorial_tests, factorial_interaction, factorial_cost = m.run_factorial_tests(
    factorial_synthetic,
    factorial_stats_dir,
    bootstrap_resamples=250,
)
check("four primary factorial contrasts receive Holm correction", len(factorial_tests) == 4 and factorial_tests["holm_p_value"].notna().all())
check("difference-in-differences interaction is emitted", len(factorial_interaction) == 1 and factorial_interaction.iloc[0]["mean_interaction"] > 0)
check("dynamic stopping cost contrasts cover both evaluator modes", set(factorial_cost["evaluator_mode"]) == {"cross_model", "same_model"})


print("\n" + "=" * 78)
print(f"RESULT: {len(FAILURES)} failure(s)")
print("=" * 78)
if FAILURES:
    for failure in FAILURES:
        print(f"  - {failure}")
    print(f"Smoke-test artifacts retained at {SMOKE_ROOT}")
    raise SystemExit(1)

print("All checks passed.")
shutil.rmtree(SMOKE_ROOT)
raise SystemExit(0)
