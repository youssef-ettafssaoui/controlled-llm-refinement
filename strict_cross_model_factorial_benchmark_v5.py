#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Strict Cross-Model Evaluation Framework for Iterative LLM Response Refinement,
factorial ablation and public-benchmark edition.

This version implements the pre-confirmatory protocol used in the manuscript:

* one shared initial answer per (question, run), reused by every condition;
* shared physical master trajectories for every Dynamic/Hard-Cap pair;
* a fixed, independent blind judge applied synchronously to all final outputs;
* a scalar minimum-gain rule with a critical-criterion regression guard;
* strict failure handling (no invented neutral scores);
* explicit accepted/rejected candidate journals and stopping sub-causes;
* question-level inference, Holm correction, effect sizes and bootstrap CIs;
* atomic persistence and a reproducibility manifest.
* a paired 2 x 2 Cross/Same Evaluator x Dynamic/Hard-Cap experiment;
* local or downloaded FLASK-Hard and MT-Bench first-turn loaders;
* factorial interaction tests, prefix audits and benchmark metadata.

Install:
    pip install ollama numpy pandas matplotlib seaborn scipy

Recommended models:
    ollama pull qwen2.5:7b
    ollama pull mistral-nemo:12b
    ollama pull gemma3:12b
    ollama pull llama3.2:3b       # robustness configuration only
    ollama serve

The blind judge defaults to gemma3:12b so it does not share a model family with
the main generator/evaluator or the lightweight robustness generator. Override
any model with the corresponding environment variable or CLI option.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import importlib.metadata
import json
import os
import platform
import random
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

os.environ.setdefault(
    "MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "cross-model-matplotlib-cache")
)

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns
from scipy import stats

try:
    import ollama
except ModuleNotFoundError:  # permits --help and offline structural tests
    ollama = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

RESPONDER_MODEL = os.getenv("RESPONDER_MODEL", "qwen2.5:7b")
EVALUATOR_MODEL = os.getenv("EVALUATOR_MODEL", "mistral-nemo:12b")
BLIND_EVAL_MODEL = os.getenv("BLIND_EVAL_MODEL", "gemma3:12b")
CROSS_EVALUATOR_MODEL = os.getenv("CROSS_EVALUATOR_MODEL", EVALUATOR_MODEL)
SAME_EVALUATOR_MODEL = os.getenv("SAME_EVALUATOR_MODEL", RESPONDER_MODEL)

OLLAMA_SEED = int(os.getenv("OLLAMA_SEED", "42"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "8192"))
BLIND_EVAL_TEMPERATURE = float(os.getenv("BLIND_EVAL_TEMPERATURE", "0.1"))

MAX_ITERATIONS = int(os.getenv("MAX_ITERATIONS", "8"))
GAMMA = float(os.getenv("GAMMA", "0.02"))
EPSILON = float(os.getenv("EPSILON", "0.01"))
K_WINDOW = int(os.getenv("K_WINDOW", "3"))
R_MAX = int(os.getenv("R_MAX", "3"))
MIN_ITERATIONS = int(os.getenv("MIN_ITERATIONS", "3"))
STABILIZATION_EPSILON = float(os.getenv("STABILIZATION_EPSILON", "0.05"))
STABILIZATION_QUALITY_FLOOR = float(
    os.getenv("STABILIZATION_QUALITY_FLOOR", "0.50")
)
MAX_CRITERION_SPREAD = float(os.getenv("MAX_CRITERION_SPREAD", "0.30"))
SC4_QUALITY_FLOOR = float(os.getenv("SC4_QUALITY_FLOOR", "0.80"))
SC4_PATIENCE = int(os.getenv("SC4_PATIENCE", "1"))

ENSEMBLE_TEMPERATURES = (0.1, 0.3, 0.5)
# Confirmatory runs require the intended 3/3 ensemble. A pilot may override
# this explicitly, but every degraded evaluation is journalled.
ENSEMBLE_MIN_SUCCESSFUL = int(os.getenv("ENSEMBLE_MIN_SUCCESSFUL", "3"))

CRITICAL_CRITERIA = ["Factuality", "Evidentiary Support"]
CRITICAL_CRITERIA_TOLERANCE = float(
    os.getenv("CRITICAL_CRITERIA_TOLERANCE", "0.05")
)

USE_REGRESSION_GUARD = True
USE_ENSEMBLE = True
STRICT_EVALUATOR_MODE = True
N_RUNS = int(os.getenv("N_RUNS", "3"))

STOPPING_POLICIES = {"dynamic", "hard_cap_only"}
PUBLIC_BENCHMARK_URLS = {
    "mt_bench_first_turn": (
        "https://raw.githubusercontent.com/lm-sys/FastChat/main/"
        "fastchat/llm_judge/data/mt_bench/question.jsonl"
    ),
    "flask_hard": (
        "https://raw.githubusercontent.com/kaistAI/FLASK/main/"
        "evaluation_set/flask_hard_evaluation.jsonl"
    ),
}

# Deprecated compatibility alias only. Public CSV/JSON fields use
# use_regression_guard, never use_pareto.
USE_PARETO = USE_REGRESSION_GUARD

EVALUATION_CRITERIA = [
    "Factuality",
    "Coherence",
    "Evidentiary Support",
    "Depth of Analysis",
    "Linguistic Robustness",
]

PENALTY_SCHEDULE = {
    "has_meta_commentary": {
        "Linguistic Robustness": 0.50,
        "Coherence": 0.25,
    },
    "citation_mismatch_detected": {
        "Factuality": 0.50,
        "Evidentiary Support": 0.50,
    },
    "unsupported_claims_detected": {
        "Factuality": 0.50,
        "Evidentiary Support": 0.50,
    },
    "redundancy_detected": {"Linguistic Robustness": 0.25},
}

OLLAMA_OPTIONS_RESPONDER = {
    "temperature": 0.4,
    "top_p": 0.9,
    "num_predict": 1200,
    "num_ctx": OLLAMA_NUM_CTX,
}
OLLAMA_OPTIONS_EVALUATOR = {
    "temperature": 0.1,
    "top_p": 0.8,
    "num_predict": 800,
    "num_ctx": OLLAMA_NUM_CTX,
}


STANDARD_RUBRICS = {
    "Factuality": {
        "1": "Contains hallucinations or serious factual errors",
        "2": "Multiple significant factual errors",
        "3": "Mostly factual but with minor inaccuracies",
        "4": "Factually correct with only occasional minor errors",
        "5": "Completely factual and verifiable, with no errors",
    },
    "Coherence": {
        "1": "Disorganised and difficult to follow",
        "2": "Weak structure with major gaps",
        "3": "Adequate structure but uneven transitions",
        "4": "Well structured with logical flow",
        "5": "Exceptionally coherent and naturally progressive",
    },
    "Evidentiary Support": {
        "1": "No support or invented examples",
        "2": "Generic or non-credible support",
        "3": "Relevant examples but few specific sources",
        "4": "Concrete examples and credible attribution",
        "5": "Specific, authoritative evidence for every sub-argument",
    },
    "Depth of Analysis": {
        "1": "Superficial description",
        "2": "Basic explanation with little depth",
        "3": "Moderate analysis with limited nuance",
        "4": "In-depth analysis with counter-arguments",
        "5": "Original, nuanced synthesis resolving non-obvious tensions",
    },
    "Linguistic Robustness": {
        "1": "Confusing or unprofessional",
        "2": "Frequent clarity or precision problems",
        "3": "Generally clear with some imprecision",
        "4": "Clear, precise and professional",
        "5": "Exceptionally precise, concise and publication-ready",
    },
}

STRICT_RUBRICS = {
    "Factuality": {
        "1": "Critical factual errors invalidate the response",
        "2": "Multiple significant errors or unsupported factual assertions",
        "3": "Mostly correct but at least one verifiable issue remains",
        "4": "Accurate and defensible, although some claims lack precise sourcing",
        "5": "Publication grade: every factual claim is traceable and survives expert scrutiny",
    },
    "Coherence": {
        "1": "No discernible argumentative structure",
        "2": "Major logical gaps or abrupt transitions",
        "3": "Adequate structure with at least one disconnected part",
        "4": "Clear, well-organised argumentative progression",
        "5": "Publication grade: no restructuring would be required",
    },
    "Evidentiary Support": {
        "1": "No evidence or unverifiable examples",
        "2": "Only generic references without specifics",
        "3": "Some named evidence but limited precision or quantitative support",
        "4": "Credible attribution and at least one concrete quantitative or legal source",
        "5": "Publication grade: multiple primary sources directly support every sub-argument",
    },
    "Depth of Analysis": {
        "1": "Surface-level description only",
        "2": "Explains what but not why or how",
        "3": "Some depth but mainly obvious conclusions",
        "4": "Nuanced analysis engaging assumptions and counter-arguments",
        "5": "Publication grade: original synthesis with non-obvious tensions and resolutions",
    },
    "Linguistic Robustness": {
        "1": "Language obscures meaning",
        "2": "Inconsistent register or recurring clarity problems",
        "3": "Generally clear but occasionally imprecise",
        "4": "Clear, precise, professional and terminologically correct",
        "5": "Publication grade: rigorous, concise and copy-edit ready",
    },
}

# Backward-compatible names used in older notebooks.
standard_rubrics = STANDARD_RUBRICS
strict_rubrics = STRICT_RUBRICS

EVALUATION_SCHEMA = {
    "type": "object",
    "properties": {
        "scores": {
            "type": "object",
            "properties": {
                c: {"type": "number", "minimum": 1, "maximum": 5}
                for c in EVALUATION_CRITERIA
            },
            "required": EVALUATION_CRITERIA,
        },
        "remarks": {
            "type": "object",
            "properties": {c: {"type": "string"} for c in EVALUATION_CRITERIA},
            "required": EVALUATION_CRITERIA,
        },
        "diagnostics": {
            "type": "object",
            "properties": {
                "has_meta_commentary": {"type": "boolean"},
                "citation_mismatch_detected": {"type": "boolean"},
                "unsupported_claims_detected": {"type": "boolean"},
                "redundancy_detected": {"type": "boolean"},
                "main_weakness": {"type": "string"},
            },
            "required": [
                "has_meta_commentary",
                "citation_mismatch_detected",
                "unsupported_claims_detected",
                "redundancy_detected",
                "main_weakness",
            ],
        },
        "recommendation": {
            "type": "object",
            "properties": {
                "next_focus_criterion": {
                    "type": "string",
                    "enum": EVALUATION_CRITERIA,
                },
                "acceptability": {
                    "type": "string",
                    "enum": ["accept", "revise", "reject"],
                },
                "revision_instruction": {"type": "string"},
            },
            "required": [
                "next_focus_criterion",
                "acceptability",
                "revision_instruction",
            ],
        },
    },
    "required": ["scores", "remarks", "diagnostics", "recommendation"],
}


# ---------------------------------------------------------------------------
# Reproducible seeds, accounting and call journal
# ---------------------------------------------------------------------------

_USAGE_KEYS = ("total", "prompt", "completion", "calls", "successful_calls")


def _empty_usage() -> Dict[str, int]:
    return {key: 0 for key in _USAGE_KEYS}


_run_token_usage: Dict[str, int] = _empty_usage()
_role_usage: Dict[str, Dict[str, int]] = {
    "generator": _empty_usage(),
    "loop_evaluator": _empty_usage(),
    "measurement": _empty_usage(),
}
_llm_call_journal: List[Dict[str, Any]] = []

_SEED_ROLE_OFFSET = {"generator": 100, "loop_evaluator": 200, "measurement": 300}
_seed_block_state: Dict[str, Any] = {
    "block_seed": None,
    "generator": 0,
    "loop_evaluator": 0,
    "measurement": 0,
}


def start_seed_block(block_seed: int) -> None:
    global _seed_block_state
    _seed_block_state = {
        "block_seed": int(block_seed),
        "generator": 0,
        "loop_evaluator": 0,
        "measurement": 0,
    }


def current_block_seed() -> int:
    value = _seed_block_state.get("block_seed")
    return OLLAMA_SEED if value is None else int(value)


def _next_call_seed(call_role: Optional[str]) -> int:
    role = call_role or ""
    block_seed = _seed_block_state.get("block_seed")
    if block_seed is None or role not in _SEED_ROLE_OFFSET:
        return OLLAMA_SEED
    seed = int(block_seed) + _SEED_ROLE_OFFSET[role] + int(_seed_block_state[role])
    _seed_block_state[role] += 1
    return seed


def _usage_snapshot(usage: Optional[Mapping[str, int]] = None) -> Dict[str, int]:
    source = usage if usage is not None else _run_token_usage
    return {key: int(source.get(key, 0)) for key in _USAGE_KEYS}


def _usage_delta(after: Mapping[str, int], before: Mapping[str, int]) -> Dict[str, int]:
    return {key: int(after.get(key, 0)) - int(before.get(key, 0)) for key in _USAGE_KEYS}


def reset_accounting() -> None:
    global _run_token_usage, _role_usage, _llm_call_journal
    _run_token_usage = _empty_usage()
    _role_usage = {
        "generator": _empty_usage(),
        "loop_evaluator": _empty_usage(),
        "measurement": _empty_usage(),
    }
    _llm_call_journal = []


def _response_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from dict responses and modern Ollama Pydantic objects."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        value = obj.get(name, default)
    else:
        value = getattr(obj, name, default)
    return default if value is None else value


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def call_ollama_chat(
    model_name: str,
    system_prompt: str,
    user_prompt: str,
    options: Optional[Mapping[str, Any]] = None,
    json_schema: Optional[Mapping[str, Any]] = None,
    call_role: Optional[str] = None,
    seed_override: Optional[int] = None,
) -> str:
    """Call Ollama, journal the exact seed and account attempts/tokens by role."""
    if ollama is None:
        raise RuntimeError(
            "The 'ollama' Python package is not installed. Run `pip install ollama` "
            "before executing model calls."
        )
    options_dict = dict(options or {})
    seed = int(seed_override) if seed_override is not None else _next_call_seed(call_role)
    options_dict["seed"] = seed

    messages = [
        {"role": "system", "content": system_prompt.strip()},
        {"role": "user", "content": user_prompt.strip()},
    ]
    kwargs: Dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "options": options_dict,
        "stream": False,
    }
    if json_schema is not None:
        kwargs["format"] = dict(json_schema)

    role_bucket = _role_usage.get(call_role or "")
    _run_token_usage["calls"] += 1
    if role_bucket is not None:
        role_bucket["calls"] += 1

    journal_entry: Dict[str, Any] = {
        "call_index": len(_llm_call_journal) + 1,
        "model": model_name,
        "call_role": call_role,
        "seed": seed,
        "temperature": options_dict.get("temperature"),
        "top_p": options_dict.get("top_p"),
        "num_ctx": options_dict.get("num_ctx"),
        "num_predict": options_dict.get("num_predict"),
        "structured_output": json_schema is not None,
        "system_prompt_sha256": _sha256_text(system_prompt.strip()),
        "user_prompt_sha256": _sha256_text(user_prompt.strip()),
        "system_prompt_chars": len(system_prompt.strip()),
        "user_prompt_chars": len(user_prompt.strip()),
        "success": False,
    }
    _llm_call_journal.append(journal_entry)

    try:
        response = ollama.chat(**kwargs)
        message = _response_field(response, "message", {})
        content = _response_field(message, "content", "") or ""
        prompt_tokens = int(_response_field(response, "prompt_eval_count", 0) or 0)
        completion_tokens = int(_response_field(response, "eval_count", 0) or 0)
        total_tokens = prompt_tokens + completion_tokens

        _run_token_usage["prompt"] += prompt_tokens
        _run_token_usage["completion"] += completion_tokens
        _run_token_usage["total"] += total_tokens
        _run_token_usage["successful_calls"] += 1
        if role_bucket is not None:
            role_bucket["prompt"] += prompt_tokens
            role_bucket["completion"] += completion_tokens
            role_bucket["total"] += total_tokens
            role_bucket["successful_calls"] += 1

        journal_entry.update(
            {
                "success": True,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "done_reason": _response_field(response, "done_reason", None),
                "response_chars": len(content),
            }
        )
        return content
    except Exception as exc:
        journal_entry["error"] = f"{type(exc).__name__}: {exc}"
        raise


# ---------------------------------------------------------------------------
# Agents and structured evaluation
# ---------------------------------------------------------------------------


def generate_initial_answer(question: str) -> str:
    return call_ollama_chat(
        RESPONDER_MODEL,
        """
You are an expert academic writer.
Answer the question directly with a clear, structured, evidence-aware response.
Do not invent references. If exact evidence is uncertain, state the uncertainty.
Do not include meta-comments about your writing process.
Return only the final answer.
""",
        question,
        OLLAMA_OPTIONS_RESPONDER,
        call_role="generator",
    )


def agent_1_responder(
    question: str,
    previous_answer: str,
    critique: Mapping[str, Any] | str,
    focus_criterion: str,
    best_answer: Optional[str] = None,
    revert_and_retry: bool = False,
) -> str:
    options = dict(OLLAMA_OPTIONS_RESPONDER)
    options["temperature"] = 0.7 if revert_and_retry else 0.4
    answer_to_refine = best_answer if revert_and_retry and best_answer else previous_answer
    mode = "substantially different" if revert_and_retry else "targeted"
    system_prompt = f"""
You are an expert academic writer producing a {mode} revision.
The primary criterion to improve is: {focus_criterion}.
Preserve correct content; improve structure, evidence, depth and precision where needed.
Do not invent citations or sources. Use cautious wording when evidence is uncertain.
Do not mention the revision process, the evaluator, or being an AI.
Return only the answer to the original question.
"""
    user_prompt = f"""
Original question:
{question}

Answer to refine:
{answer_to_refine}

Evaluator critique:
{json.dumps(critique, ensure_ascii=False) if isinstance(critique, Mapping) else critique}

Produce the improved answer.
"""
    return call_ollama_chat(
        RESPONDER_MODEL,
        system_prompt,
        user_prompt,
        options,
        call_role="generator",
    )


def agent_2_dynamic_evaluator(
    question: str,
    answer: str,
    focus_criterion: Optional[str] = None,
    temperature: float = 0.1,
    model: Optional[str] = None,
    strict_mode: Optional[bool] = None,
    call_role: str = "loop_evaluator",
    seed_override: Optional[int] = None,
) -> str:
    model_name = model or EVALUATOR_MODEL
    strict = STRICT_EVALUATOR_MODE if strict_mode is None else bool(strict_mode)
    rubrics = STRICT_RUBRICS if strict else STANDARD_RUBRICS
    options = dict(OLLAMA_OPTIONS_EVALUATOR)
    options["temperature"] = float(temperature)
    focus_text = f"\nPay special attention to {focus_criterion}." if focus_criterion else ""
    system_prompt = f"""
You are a strict academic evaluator in {'STRICT' if strict else 'STANDARD'} mode.
Apply these rubrics consistently:
{json.dumps(rubrics, ensure_ascii=False, indent=2)}

Rules:
1. Score every criterion from 1 to 5; decimals are allowed.
2. Penalize unsupported claims and unverifiable citations.
3. A score of 5 requires fully satisfying the corresponding rubric.
4. Detect meta-commentary, citation mismatch, unsupported claims and redundancy.
5. Select exactly one next focus criterion.
6. acceptability='accept' only when average raw score >=3.8 and no critical flaw;
   use 'reject' for a critical flaw, otherwise 'revise'.
7. Return only JSON matching the supplied schema.{focus_text}
"""
    return call_ollama_chat(
        model_name,
        system_prompt,
        f"Question:\n{question}\n\nAnswer to evaluate:\n{answer}",
        options,
        json_schema=EVALUATION_SCHEMA,
        call_role=call_role,
        seed_override=seed_override,
    )


def parse_evaluation(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.strip())
    except (json.JSONDecodeError, TypeError):
        match = re.search(r"\{.*\}", str(raw), flags=re.DOTALL)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    if not isinstance(parsed, dict):
        return None
    scores = parsed.get("scores")
    remarks = parsed.get("remarks")
    diagnostics = parsed.get("diagnostics")
    recommendation = parsed.get("recommendation")
    if not all(isinstance(x, dict) for x in (scores, remarks, diagnostics, recommendation)):
        return None
    try:
        for criterion in EVALUATION_CRITERIA:
            value = float(scores[criterion])
            if not 1.0 <= value <= 5.0:
                return None
            scores[criterion] = value
            if criterion not in remarks:
                return None
    except (KeyError, TypeError, ValueError):
        return None
    if recommendation.get("next_focus_criterion") not in EVALUATION_CRITERIA:
        recommendation["next_focus_criterion"] = min(scores, key=scores.get)
    if recommendation.get("acceptability") not in {"accept", "revise", "reject"}:
        recommendation["acceptability"] = "revise"
    return parsed


def apply_diagnostic_penalties(
    eval_data: Mapping[str, Any], penalty_multiplier: float = 1.0
) -> Dict[str, Any]:
    result = dict(eval_data)
    raw_scores = {
        criterion: float(result.get("scores", {}).get(criterion, 1.0))
        for criterion in EVALUATION_CRITERIA
    }
    adjusted = dict(raw_scores)
    penalty_vector = {criterion: 0.0 for criterion in EVALUATION_CRITERIA}
    diagnostics = result.get("diagnostics", {})
    for flag, deductions in PENALTY_SCHEDULE.items():
        if diagnostics.get(flag, False):
            for criterion, amount in deductions.items():
                deduction = float(amount) * float(penalty_multiplier)
                penalty_vector[criterion] += deduction
                adjusted[criterion] = max(1.0, adjusted[criterion] - deduction)
    result["raw_scores"] = raw_scores
    result["penalty_vector"] = penalty_vector
    result["adjusted_scores"] = adjusted
    result["scores"] = adjusted
    result["penalty_multiplier"] = float(penalty_multiplier)
    return result


def ensemble_evaluation(
    question: str,
    answer: str,
    focus_criterion: Optional[str] = None,
    strict_mode: Optional[bool] = None,
    minimum_successful: Optional[int] = None,
    evaluator_model: Optional[str] = None,
) -> Tuple[Dict[str, Any], int]:
    minimum = ENSEMBLE_MIN_SUCCESSFUL if minimum_successful is None else int(minimum_successful)
    evaluations: List[Dict[str, Any]] = []
    errors: List[str] = []
    calls = 0
    for temperature in ENSEMBLE_TEMPERATURES:
        calls += 1
        try:
            raw = agent_2_dynamic_evaluator(
                question,
                answer,
                focus_criterion=focus_criterion,
                temperature=temperature,
                strict_mode=strict_mode,
                model=evaluator_model,
            )
            parsed = parse_evaluation(raw)
            if parsed is None:
                errors.append(f"temperature={temperature}: invalid JSON")
            else:
                evaluations.append(parsed)
        except Exception as exc:
            errors.append(f"temperature={temperature}: {type(exc).__name__}: {exc}")

    if len(evaluations) < minimum:
        raise RuntimeError(
            f"ensemble_evaluation obtained {len(evaluations)}/{len(ENSEMBLE_TEMPERATURES)} "
            f"valid evaluations; minimum={minimum}. Errors: {'; '.join(errors)}"
        )

    scores: Dict[str, float] = {}
    remarks: Dict[str, str] = {}
    for criterion in EVALUATION_CRITERIA:
        scores[criterion] = float(
            np.median([item["scores"][criterion] for item in evaluations])
        )
        remarks[criterion] = " | ".join(
            item.get("remarks", {}).get(criterion, "") for item in evaluations
        ).strip(" |")

    bool_keys = [
        "has_meta_commentary",
        "citation_mismatch_detected",
        "unsupported_claims_detected",
        "redundancy_detected",
    ]
    diagnostics = {
        key: any(item.get("diagnostics", {}).get(key, False) for item in evaluations)
        for key in bool_keys
    }
    diagnostics["main_weakness"] = next(
        (
            item.get("diagnostics", {}).get("main_weakness", "")
            for item in evaluations
            if item.get("diagnostics", {}).get("main_weakness")
        ),
        "",
    )
    priority = {"reject": 0, "revise": 1, "accept": 2}
    acceptability = min(
        [item.get("recommendation", {}).get("acceptability", "revise") for item in evaluations],
        key=lambda value: priority.get(value, 1),
    )
    focus_votes = [
        item.get("recommendation", {}).get("next_focus_criterion")
        for item in evaluations
        if item.get("recommendation", {}).get("next_focus_criterion")
        in EVALUATION_CRITERIA
    ]
    next_focus = (
        Counter(focus_votes).most_common(1)[0][0]
        if focus_votes
        else min(scores, key=scores.get)
    )
    revision_instruction = next(
        (
            item.get("recommendation", {}).get("revision_instruction", "")
            for item in evaluations
            if item.get("recommendation", {}).get("revision_instruction")
        ),
        "",
    )
    aggregated = {
        "scores": scores,
        "remarks": remarks,
        "diagnostics": diagnostics,
        "recommendation": {
            "next_focus_criterion": next_focus,
            "acceptability": acceptability,
            "revision_instruction": revision_instruction,
        },
        "ensemble_success_count": len(evaluations),
        "ensemble_requested_count": len(ENSEMBLE_TEMPERATURES),
        "ensemble_degraded": len(evaluations) != len(ENSEMBLE_TEMPERATURES),
        "ensemble_errors": errors,
    }
    return aggregated, calls


def evaluate_answer(
    question: str,
    answer: str,
    focus_criterion: Optional[str] = None,
    use_ensemble: Optional[bool] = None,
    strict_mode: Optional[bool] = None,
    max_attempts: int = 3,
    evaluator_model: Optional[str] = None,
) -> Tuple[Dict[str, Any], int]:
    ensemble = USE_ENSEMBLE if use_ensemble is None else bool(use_ensemble)
    if ensemble:
        data, calls = ensemble_evaluation(
            question,
            answer,
            focus_criterion=focus_criterion,
            strict_mode=strict_mode,
            evaluator_model=evaluator_model,
        )
        return apply_diagnostic_penalties(data), calls

    errors: List[str] = []
    for attempt in range(1, max_attempts + 1):
        try:
            raw = agent_2_dynamic_evaluator(
                question,
                answer,
                focus_criterion=focus_criterion,
                strict_mode=strict_mode,
                model=evaluator_model,
            )
            parsed = parse_evaluation(raw)
            if parsed is not None:
                parsed["ensemble_success_count"] = 1
                parsed["ensemble_requested_count"] = 1
                parsed["ensemble_degraded"] = False
                parsed["ensemble_errors"] = []
                return apply_diagnostic_penalties(parsed), attempt
            errors.append(f"attempt {attempt}: invalid JSON")
        except Exception as exc:
            errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
    raise RuntimeError(
        f"evaluate_answer failed {max_attempts}/{max_attempts} attempts: {'; '.join(errors)}"
    )


# ---------------------------------------------------------------------------
# Scoring, acceptance and stopping conditions
# ---------------------------------------------------------------------------


def calculate_overall_score(
    scores: Mapping[str, float], weights: Optional[Sequence[float]] = None
) -> float:
    """Normalize criterion scores from 1..5 to 0..1 and aggregate them."""
    values = np.asarray(
        [(float(scores.get(c, 1.0)) - 1.0) / 4.0 for c in EVALUATION_CRITERIA],
        dtype=float,
    )
    if weights is None:
        return float(values.mean())
    weight_array = np.asarray(weights, dtype=float)
    if len(weight_array) != len(values) or not np.isfinite(weight_array).all():
        raise ValueError("weights must contain one finite value per criterion")
    total = float(weight_array.sum())
    if total <= 0:
        raise ValueError("weights must have a positive sum")
    return float(np.dot(values, weight_array / total))


def normalized_score_dict(scores: Mapping[str, float]) -> Dict[str, float]:
    return {
        criterion: (float(scores.get(criterion, 1.0)) - 1.0) / 4.0
        for criterion in EVALUATION_CRITERIA
    }


def clean_final_answer(answer: str) -> str:
    """Remove a leading revision-process preamble without altering body content."""
    patterns = [
        r"\A\s*This revised version\b.*?(?:\n\s*\n|\Z)",
        r"\A\s*This version strengthens\b.*?(?:\n\s*\n|\Z)",
        r"\A\s*I have improved\b.*?(?:\n\s*\n|\Z)",
        r"\A\s*Here is the (?:improved|revised)\b.*?(?:\n\s*\n|\Z)",
        r"\A\s*The (?:following )?(?:revised|improved) answer\b.*?(?:\n\s*\n|\Z)",
        r"\A\s*As an AI\b.*?(?:\n\s*\n|\Z)",
    ]
    cleaned = answer or ""
    for pattern in patterns:
        cleaned = re.sub(pattern, "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    return cleaned.strip()


def determine_focus_criterion(
    scores: Mapping[str, float], weights: Optional[Sequence[float]] = None
) -> Optional[str]:
    """Return the weakest criterion, or None only at true 5/5 saturation."""
    if not scores:
        return None
    if all(float(scores.get(c, 0.0)) >= 5.0 for c in EVALUATION_CRITERIA):
        return None
    normalized = normalized_score_dict(scores)
    if weights is None:
        return min(EVALUATION_CRITERIA, key=lambda c: normalized[c])
    if len(weights) != len(EVALUATION_CRITERIA):
        raise ValueError("weights must match EVALUATION_CRITERIA")
    return min(
        EVALUATION_CRITERIA,
        key=lambda c: normalized[c] * float(weights[EVALUATION_CRITERIA.index(c)]),
    )


def determine_focus_criterion_from_eval(
    eval_data: Mapping[str, Any],
    scores: Mapping[str, float],
    weights: Optional[Sequence[float]] = None,
) -> Optional[str]:
    if scores and all(float(scores.get(c, 0.0)) >= 5.0 for c in EVALUATION_CRITERIA):
        return None
    suggested = (
        eval_data.get("recommendation", {}).get("next_focus_criterion", "")
        if isinstance(eval_data, Mapping)
        else ""
    )
    if suggested in EVALUATION_CRITERIA:
        return str(suggested)
    return determine_focus_criterion(scores, weights)


def acceptance_decision(
    current_score: float,
    new_score: float,
    current_scores: Mapping[str, float],
    new_scores: Mapping[str, float],
    *,
    use_regression_guard: bool = True,
    gamma: float = GAMMA,
    critical_tolerance: Optional[float] = None,
) -> Dict[str, Any]:
    """Return an auditable scalar-gain plus critical-regression decision."""
    tolerance = (
        CRITICAL_CRITERIA_TOLERANCE
        if critical_tolerance is None
        else float(critical_tolerance)
    )
    delta = float(new_score) - float(current_score)
    regressions: List[Dict[str, float]] = []
    if use_regression_guard:
        for criterion in CRITICAL_CRITERIA:
            current_raw = float(current_scores.get(criterion, 1.0))
            new_raw = float(new_scores.get(criterion, 1.0))
            normalized_delta = (new_raw - current_raw) / 4.0
            if normalized_delta < -tolerance:
                regressions.append(
                    {
                        "criterion": criterion,
                        "current_raw": current_raw,
                        "new_raw": new_raw,
                        "normalized_delta": normalized_delta,
                        "allowed_normalized_regression": tolerance,
                    }
                )
    if regressions:
        reason = "critical_regression"
        accepted = False
    elif delta < float(gamma):
        reason = "below_gamma"
        accepted = False
    else:
        reason = "accepted"
        accepted = True
    return {
        "accepted": accepted,
        "decision_reason": reason,
        "delta": delta,
        "gamma": float(gamma),
        "critical_tolerance": tolerance,
        "critical_regressions": regressions,
    }


def accept_edit(
    current_score: float,
    new_score: float,
    current_scores: Optional[Sequence[float]] = None,
    new_scores: Optional[Sequence[float]] = None,
    gamma: float = GAMMA,
    use_pareto: Optional[bool] = None,
    critical_tolerance: Optional[float] = None,
    use_regression_guard: Optional[bool] = None,
) -> bool:
    """Compatibility wrapper; public terminology is regression guard."""
    guard = (
        USE_REGRESSION_GUARD
        if use_regression_guard is None and use_pareto is None
        else bool(use_regression_guard if use_regression_guard is not None else use_pareto)
    )
    if current_scores is None or new_scores is None:
        return float(new_score) - float(current_score) >= float(gamma)
    current_map = {
        criterion: 1.0 + 4.0 * float(current_scores[i])
        for i, criterion in enumerate(EVALUATION_CRITERIA)
    }
    new_map = {
        criterion: 1.0 + 4.0 * float(new_scores[i])
        for i, criterion in enumerate(EVALUATION_CRITERIA)
    }
    return bool(
        acceptance_decision(
            current_score,
            new_score,
            current_map,
            new_map,
            use_regression_guard=guard,
            gamma=gamma,
            critical_tolerance=critical_tolerance,
        )["accepted"]
    )


def check_for_stabilization(
    previous_scores: Mapping[str, float],
    current_scores: Mapping[str, float],
    epsilon: float = STABILIZATION_EPSILON,
) -> bool:
    if not previous_scores or not current_scores:
        return False
    return all(
        abs(float(current_scores.get(c, 0.0)) - float(previous_scores.get(c, 0.0)))
        <= float(epsilon)
        for c in EVALUATION_CRITERIA
    )


class DynamicEquilibriumDetector:
    """SC2 detector with independently observable rejection and gain branches."""

    def __init__(
        self,
        window_size: int = K_WINDOW,
        tolerance: float = EPSILON,
        max_retries: int = R_MAX,
    ) -> None:
        self.window_size = int(window_size)
        self.tolerance = float(tolerance)
        self.max_retries = int(max_retries)
        self.all_attempt_gains: List[float] = []
        self.accepted_gains: List[float] = []
        self.consecutive_retries = 0

    def update(self, delta: float, accepted: bool) -> None:
        self.all_attempt_gains.append(float(delta))
        self.all_attempt_gains = self.all_attempt_gains[-self.window_size :]
        if accepted:
            self.accepted_gains.append(float(delta))
            self.accepted_gains = self.accepted_gains[-self.window_size :]
            self.consecutive_retries = 0
        else:
            self.consecutive_retries += 1

    def should_stop(self) -> Tuple[bool, Optional[str]]:
        if self.consecutive_retries >= self.max_retries:
            return True, "rejection_streak"
        if len(self.all_attempt_gains) >= self.window_size:
            if float(np.mean(self.all_attempt_gains)) < self.tolerance:
                return True, "low_moving_average"
        return False, None


def check_for_intelligent_equilibrium(
    history: Sequence[Mapping[str, Any]],
    candidate_log: Optional[Sequence[Mapping[str, Any]]] = None,
    min_score_threshold: float = SC4_QUALITY_FLOOR,
    max_score_spread: float = MAX_CRITERION_SPREAD,
    patience_threshold: int = SC4_PATIENCE,
) -> Tuple[bool, str]:
    """SC4: high, balanced retained state plus exhausted attempt patience."""
    if not history:
        return False, ""
    if candidate_log is not None:
        streak = 0
        for candidate in candidate_log:
            if bool(candidate.get("accepted", False)) and float(
                candidate.get("delta", float("-inf"))
            ) >= GAMMA:
                streak = 0
            else:
                streak += 1
    else:
        if len(history) < 2:
            return False, ""
        streak = 0
        for index in range(len(history) - 1, 0, -1):
            if float(history[index]["overall_score"]) <= float(
                history[index - 1]["overall_score"]
            ):
                streak += 1
            else:
                break
    if streak <= int(patience_threshold):
        return False, ""
    retained = history[-1]
    overall = float(retained["overall_score"])
    normalized = list(normalized_score_dict(retained["scores"]).values())
    spread = max(normalized) - min(normalized)
    if overall < float(min_score_threshold):
        return False, f"patience exhausted but quality={overall:.4f} is below the floor"
    if spread > float(max_score_spread):
        return False, f"patience exhausted but criterion spread={spread:.4f} is too wide"
    return (
        True,
        f"{streak} attempts without an accepted gain; quality={overall:.4f}; "
        f"spread={spread:.4f}",
    )


def project_to_simplex(vector: Sequence[float]) -> List[float]:
    """Euclidean projection onto the probability simplex."""
    values = np.asarray(vector, dtype=float)
    if values.ndim != 1 or len(values) == 0:
        raise ValueError("vector must be one-dimensional and non-empty")
    ordered = np.sort(values)[::-1]
    cumulative = np.cumsum(ordered)
    eligible = np.nonzero(ordered * np.arange(1, len(values) + 1) > cumulative - 1.0)[0]
    rho = int(eligible[-1])
    theta = float((cumulative[rho] - 1.0) / (rho + 1))
    return np.maximum(values - theta, 0.0).tolist()


def adapt_weights(
    weights: Sequence[float],
    current_scores: Sequence[float],
    targets: Sequence[float],
    learning_rate: float = 0.1,
    iteration_count: Optional[int] = None,
    tau_param: Optional[float] = None,
) -> List[float]:
    if not (len(weights) == len(current_scores) == len(targets)):
        raise ValueError("weights, current_scores and targets must have equal length")
    if iteration_count is not None:
        factor = 1.0 / np.sqrt(max(int(iteration_count), 1))
    elif tau_param is not None:
        factor = 1.0 / np.sqrt(float(tau_param))
    else:
        factor = 1.0
    proposal = [
        float(w) + float(learning_rate) * factor * (float(t) - float(s))
        for w, s, t in zip(weights, current_scores, targets)
    ]
    return project_to_simplex(proposal)


def _evaluation_log_fields(eval_data: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "raw_scores": dict(eval_data.get("raw_scores", {})),
        "penalty_vector": dict(eval_data.get("penalty_vector", {})),
        "adjusted_scores": dict(eval_data.get("scores", {})),
        "diagnostics": dict(eval_data.get("diagnostics", {})),
        "recommendation": dict(eval_data.get("recommendation", {})),
        "ensemble_success_count": int(eval_data.get("ensemble_success_count", 1)),
        "ensemble_requested_count": int(eval_data.get("ensemble_requested_count", 1)),
        "ensemble_degraded": bool(eval_data.get("ensemble_degraded", False)),
        "ensemble_errors": list(eval_data.get("ensemble_errors", [])),
    }


def _trajectory_cost_checkpoint(
    *,
    role_before: Mapping[str, Mapping[str, int]],
    run_before: Mapping[str, int],
    journal_start: int,
    started: float,
) -> Dict[str, Any]:
    """Snapshot counterfactual deployment cost at one master-trajectory prefix."""
    role_after = {
        role: _usage_snapshot(bucket) for role, bucket in _role_usage.items()
    }
    role_delta = {
        role: _usage_delta(role_after[role], role_before[role])
        for role in role_after
    }
    run_delta = _usage_delta(_usage_snapshot(), run_before)
    return {
        "run_usage": run_delta,
        "role_usage": role_delta,
        "call_journal_start": int(journal_start),
        "call_journal_end": len(_llm_call_journal),
        "wall_time": time.time() - started,
    }


def run_adaptive_pipeline(
    question: str,
    max_iterations: int = MAX_ITERATIONS,
    initial_answer: Optional[str] = None,
    *,
    use_regression_guard: Optional[bool] = None,
    use_ensemble: Optional[bool] = None,
    strict_mode: Optional[bool] = None,
    critical_tolerance: Optional[float] = None,
    evaluator_model: Optional[str] = None,
    stopping_policy: str = "dynamic",
) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Run one auditable refinement trajectory and return the retained best answer."""
    guard = USE_REGRESSION_GUARD if use_regression_guard is None else bool(use_regression_guard)
    ensemble = USE_ENSEMBLE if use_ensemble is None else bool(use_ensemble)
    strict = STRICT_EVALUATOR_MODE if strict_mode is None else bool(strict_mode)
    active_evaluator_model = evaluator_model or EVALUATOR_MODEL
    if stopping_policy not in STOPPING_POLICIES:
        raise ValueError(
            f"unknown stopping_policy={stopping_policy!r}; "
            f"expected one of {sorted(STOPPING_POLICIES)}"
        )
    tolerance = (
        CRITICAL_CRITERIA_TOLERANCE
        if critical_tolerance is None
        else float(critical_tolerance)
    )
    role_before = {role: _usage_snapshot(bucket) for role, bucket in _role_usage.items()}
    run_before = _usage_snapshot()
    journal_start = len(_llm_call_journal)
    started = time.time()

    if initial_answer is None:
        errors: List[str] = []
        for attempt in range(1, 3):
            try:
                initial_answer = generate_initial_answer(question)
                if initial_answer.strip():
                    break
                errors.append(f"attempt {attempt}: empty response")
            except Exception as exc:
                errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
        if not initial_answer:
            raise RuntimeError("initial generation failed: " + "; ".join(errors))
    initial_answer = clean_final_answer(initial_answer)

    initial_eval, _ = evaluate_answer(
        question,
        initial_answer,
        use_ensemble=ensemble,
        strict_mode=strict,
        evaluator_model=active_evaluator_model,
    )
    initial_overall = calculate_overall_score(initial_eval["scores"])
    initial_log: Dict[str, Any] = {
        "iteration": 0,
        "answer": initial_answer,
        "scores": dict(initial_eval["scores"]),
        "critique": dict(initial_eval.get("remarks", {})),
        "overall_score": initial_overall,
        "accepted": True,
        "delta": 0.0,
        "decision_reason": "initial_state",
        "focus_criterion": None,
        "generator_model": RESPONDER_MODEL,
        "evaluator_model": active_evaluator_model,
        "stopping_policy": stopping_policy,
        "use_regression_guard": guard,
        "use_ensemble": ensemble,
        "strict_mode": strict,
        **_evaluation_log_fields(initial_eval),
    }
    history: List[Dict[str, Any]] = [initial_log]
    initial_cost_checkpoint = _trajectory_cost_checkpoint(
        role_before=role_before,
        run_before=run_before,
        journal_start=journal_start,
        started=started,
    )
    candidate_log: List[Dict[str, Any]] = []
    current = initial_log
    best = dict(initial_log)
    detector = DynamicEquilibriumDetector()
    revert_next = False
    dynamic_stop_iteration: Optional[int] = None
    dynamic_stop_reason: Optional[str] = None
    stopping_reason = (
        f"SC5_hard_cap:max_iterations={int(max_iterations)};"
        f"policy={stopping_policy}"
    )

    for iteration in range(1, int(max_iterations) + 1):
        focus = determine_focus_criterion_from_eval(current, current["scores"])
        if focus is None:
            stopping_reason = "SC1_saturation:all_criteria_at_5"
            if dynamic_stop_iteration is None:
                dynamic_stop_iteration = len(candidate_log)
                dynamic_stop_reason = stopping_reason
            break

        generated: Optional[str] = None
        generation_errors: List[str] = []
        for attempt in range(1, 3):
            try:
                generated = agent_1_responder(
                    question,
                    current["answer"],
                    current.get("critique", {}),
                    focus,
                    best_answer=best["answer"],
                    revert_and_retry=revert_next,
                )
                if generated and generated.strip():
                    break
                generation_errors.append(f"attempt {attempt}: empty response")
            except Exception as exc:
                generation_errors.append(
                    f"attempt {attempt}: {type(exc).__name__}: {exc}"
                )
                generated = None
        if not generated:
            raise RuntimeError(
                f"revision generation failed at iteration {iteration}: "
                + "; ".join(generation_errors)
            )
        generated = clean_final_answer(generated)

        proposal_eval, _ = evaluate_answer(
            question,
            generated,
            focus_criterion=focus,
            use_ensemble=ensemble,
            strict_mode=strict,
            evaluator_model=active_evaluator_model,
        )
        proposal_scores = dict(proposal_eval["scores"])
        proposal_overall = calculate_overall_score(proposal_scores)
        decision = acceptance_decision(
            current["overall_score"],
            proposal_overall,
            current["scores"],
            proposal_scores,
            use_regression_guard=guard,
            gamma=GAMMA,
            critical_tolerance=tolerance,
        )
        if proposal_eval.get("recommendation", {}).get("acceptability") == "reject":
            decision["accepted"] = False
            decision["decision_reason"] = "evaluator_veto"

        stable = check_for_stabilization(
            current["scores"], proposal_scores, STABILIZATION_EPSILON
        )
        candidate: Dict[str, Any] = {
            "iteration": iteration,
            "candidate_answer": generated,
            "current_answer_sha256": _sha256_text(current["answer"]),
            "candidate_answer_sha256": _sha256_text(generated),
            "current_scores": dict(current["scores"]),
            "scores": proposal_scores,
            "overall_score": proposal_overall,
            "current_score": float(current["overall_score"]),
            "delta": float(decision["delta"]),
            "accepted": bool(decision["accepted"]),
            "decision_reason": decision["decision_reason"],
            "gamma": decision["gamma"],
            "critical_tolerance": decision["critical_tolerance"],
            "critical_regressions": decision["critical_regressions"],
            "focus_criterion": focus,
            "scores_stabilized": stable,
            "remarks": dict(proposal_eval.get("remarks", {})),
            "generator_model": RESPONDER_MODEL,
            "evaluator_model": active_evaluator_model,
            "stopping_policy": stopping_policy,
            "use_regression_guard": guard,
            "use_ensemble": ensemble,
            "strict_mode": strict,
            **_evaluation_log_fields(proposal_eval),
        }
        candidate_log.append(candidate)
        detector.update(candidate["delta"], candidate["accepted"])

        if candidate["accepted"]:
            current = {
                "iteration": iteration,
                "answer": generated,
                "scores": proposal_scores,
                "critique": dict(proposal_eval.get("remarks", {})),
                "overall_score": proposal_overall,
                "accepted": True,
                "delta": candidate["delta"],
                "decision_reason": "accepted",
                "focus_criterion": focus,
                "generator_model": RESPONDER_MODEL,
                "evaluator_model": active_evaluator_model,
                "stopping_policy": stopping_policy,
                "use_regression_guard": guard,
                "use_ensemble": ensemble,
                "strict_mode": strict,
                **_evaluation_log_fields(proposal_eval),
            }
            history.append(current)
            if proposal_overall > float(best["overall_score"]):
                best = dict(current)
            revert_next = False
        else:
            revert_next = True

        candidate["cost_checkpoint"] = _trajectory_cost_checkpoint(
            role_before=role_before,
            run_before=run_before,
            journal_start=journal_start,
            started=started,
        )

        if iteration < MIN_ITERATIONS:
            continue

        iteration_dynamic_reason: Optional[str] = None
        sc2_fired, sc2_cause = detector.should_stop()
        if sc2_fired:
            iteration_dynamic_reason = f"SC2_dynamic_convergence:{sc2_cause}"
        else:
            retained_normalized = list(
                normalized_score_dict(current["scores"]).values()
            )
            retained_spread = max(retained_normalized) - min(retained_normalized)
            if (
                stable
                and float(current["overall_score"]) >= STABILIZATION_QUALITY_FLOOR
                and retained_spread <= MAX_CRITERION_SPREAD
            ):
                iteration_dynamic_reason = (
                    "SC3_stabilization:"
                    f"epsilon={STABILIZATION_EPSILON};spread={retained_spread:.4f}"
                )
            else:
                sc4_fired, sc4_detail = check_for_intelligent_equilibrium(
                    history, candidate_log=candidate_log
                )
                if sc4_fired:
                    iteration_dynamic_reason = (
                        f"SC4_intelligent_convergence:{sc4_detail}"
                    )

        if iteration_dynamic_reason is not None and dynamic_stop_iteration is None:
            dynamic_stop_iteration = iteration
            dynamic_stop_reason = iteration_dynamic_reason
        if stopping_policy == "dynamic" and iteration_dynamic_reason is not None:
            stopping_reason = iteration_dynamic_reason
            break

    role_after = {role: _usage_snapshot(bucket) for role, bucket in _role_usage.items()}
    role_delta = {
        role: _usage_delta(role_after[role], role_before[role]) for role in role_after
    }
    run_delta = _usage_delta(_usage_snapshot(), run_before)
    best["answer"] = clean_final_answer(best["answer"])
    cost_log: Dict[str, Any] = {
        "total_tokens": run_delta["total"],
        "prompt_tokens": run_delta["prompt"],
        "completion_tokens": run_delta["completion"],
        "all_call_attempts": run_delta["calls"],
        "all_successful_calls": run_delta["successful_calls"],
        "generator_call_attempts": role_delta["generator"]["calls"],
        "generator_successful_calls": role_delta["generator"]["successful_calls"],
        "loop_evaluator_call_attempts": role_delta["loop_evaluator"]["calls"],
        "loop_evaluator_successful_calls": role_delta["loop_evaluator"]["successful_calls"],
        "generator_calls": role_delta["generator"]["calls"],
        "evaluator_calls": role_delta["loop_evaluator"]["calls"],
        "role_usage": role_delta,
        "wall_time": time.time() - started,
        "operational_wall_time": time.time() - started,
        "stopping_reason": stopping_reason,
        "stopping_policy": stopping_policy,
        "evaluator_model": active_evaluator_model,
        # Exact, non-overlapping definitions.
        "refinement_attempts": len(candidate_log),
        "evaluated_versions": 1 + len(candidate_log),
        "accepted_states": len(history),
        "accepted_revisions": max(len(history) - 1, 0),
        "rejected_candidates": sum(not c["accepted"] for c in candidate_log),
        "best_iteration": int(best["iteration"]),
        # Compatibility alias: an iteration means one refinement attempt.
        "total_iterations": len(candidate_log),
        "call_journal_start": journal_start,
        "call_journal_end": len(_llm_call_journal),
        "dynamic_stop_iteration": (
            int(dynamic_stop_iteration)
            if dynamic_stop_iteration is not None
            else len(candidate_log)
        ),
        "dynamic_stop_reason": dynamic_stop_reason or (
            f"SC5_hard_cap:max_iterations={int(max_iterations)};policy=dynamic"
        ),
        "shared_master_trajectory": stopping_policy == "hard_cap_only",
        "initial_cost_checkpoint": initial_cost_checkpoint,
    }
    return best["answer"], history, candidate_log, cost_log


# ---------------------------------------------------------------------------
# Independent blind measurement and synchronized retry protocol
# ---------------------------------------------------------------------------


def _blind_measurement_once(
    question: str, answer: str, *, seed: int
) -> Tuple[Dict[str, Any], float]:
    raw = agent_2_dynamic_evaluator(
        question,
        answer,
        focus_criterion=None,
        temperature=BLIND_EVAL_TEMPERATURE,
        model=BLIND_EVAL_MODEL,
        strict_mode=True,
        call_role="measurement",
        seed_override=int(seed),
    )
    parsed = parse_evaluation(raw)
    if parsed is None:
        raise RuntimeError("blind judge returned invalid structured output")
    parsed["ensemble_success_count"] = 1
    parsed["ensemble_requested_count"] = 1
    parsed["ensemble_degraded"] = False
    parsed["ensemble_errors"] = []
    adjusted = apply_diagnostic_penalties(parsed)
    return adjusted, calculate_overall_score(adjusted["scores"])


def blind_measurement_batch(
    question: str,
    answers: Mapping[str, str],
    *,
    comparison_seed: int,
    max_rounds: int = 3,
) -> Dict[str, Dict[str, Any]]:
    """
    Measure a complete comparison block under one common judge seed.

    If any answer fails in a round, every answer is re-measured in the next
    round with the next common seed. Partial rounds are retained only in the
    audit metadata and never mixed into the reported comparison.
    """
    if not answers:
        raise ValueError("answers must not be empty")
    labels = list(answers)
    cumulative_usage = {label: _empty_usage() for label in labels}
    cumulative_wall_time = {label: 0.0 for label in labels}
    round_audit: List[Dict[str, Any]] = []

    for round_index in range(int(max_rounds)):
        effective_seed = int(comparison_seed) + round_index
        provisional: Dict[str, Dict[str, Any]] = {}
        failures: Dict[str, str] = {}
        for label in labels:
            before = _usage_snapshot(_role_usage["measurement"])
            call_started = time.time()
            journal_before = len(_llm_call_journal)
            try:
                eval_data, score = _blind_measurement_once(
                    question, answers[label], seed=effective_seed
                )
                provisional[label] = {"eval_data": eval_data, "score": score}
            except Exception as exc:
                failures[label] = f"{type(exc).__name__}: {exc}"
            after = _usage_snapshot(_role_usage["measurement"])
            cumulative_wall_time[label] += time.time() - call_started
            for journal_entry in _llm_call_journal[journal_before:]:
                journal_entry["measurement_label"] = label
                journal_entry["measurement_round"] = round_index + 1
                journal_entry["comparison_seed_requested"] = int(comparison_seed)
            delta = _usage_delta(after, before)
            for key in _USAGE_KEYS:
                cumulative_usage[label][key] += delta[key]

        round_audit.append(
            {
                "round": round_index + 1,
                "seed": effective_seed,
                "successful_labels": sorted(provisional),
                "failures": failures,
            }
        )
        if not failures and len(provisional) == len(labels):
            results: Dict[str, Dict[str, Any]] = {}
            for label in labels:
                results[label] = {
                    **provisional[label],
                    "call_count": round_index + 1,
                    "usage": cumulative_usage[label],
                    "wall_time": cumulative_wall_time[label],
                    "comparison_seed_requested": int(comparison_seed),
                    "comparison_seed_effective": effective_seed,
                    "measurement_round": round_index + 1,
                    "round_audit": round_audit,
                }
            return results

    failure_summary = "; ".join(
        f"round {record['round']} seed={record['seed']}: {record['failures']}"
        for record in round_audit
    )
    raise RuntimeError(
        "blind_measurement_batch could not obtain a complete synchronized "
        f"measurement block after {max_rounds} rounds: {failure_summary}"
    )


def blind_measurement_evaluation(
    question: str,
    answer: str,
    max_attempts: int = 3,
    seed_override: Optional[int] = None,
) -> Tuple[Dict[str, Any], float, int]:
    """Backward-compatible single-answer wrapper around synchronized measurement."""
    seed = current_block_seed() + 301 if seed_override is None else int(seed_override)
    result = blind_measurement_batch(
        question,
        {"answer": answer},
        comparison_seed=seed,
        max_rounds=max_attempts,
    )["answer"]
    eval_data = dict(result["eval_data"])
    eval_data["comparison_seed_effective"] = result["comparison_seed_effective"]
    eval_data["measurement_round"] = result["measurement_round"]
    return eval_data, float(result["score"]), int(result["call_count"])


# ---------------------------------------------------------------------------
# Atomic persistence and environment manifest
# ---------------------------------------------------------------------------


def _json_default(value: Any) -> Any:
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, Path):
        return str(value)
    if pd.isna(value):
        return None
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def atomic_write_bytes(path: str | Path, payload: bytes) -> None:
    """Replace a file atomically; a failed replace leaves the old file intact."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            raise


def atomic_write_text(path: str | Path, text_value: str) -> None:
    atomic_write_bytes(path, text_value.encode("utf-8"))


def atomic_write_json(path: str | Path, value: Any) -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, default=_json_default) + "\n",
    )


def write_jsonl_atomic(path: str | Path, records: Iterable[Mapping[str, Any]]) -> None:
    payload = "".join(
        json.dumps(record, ensure_ascii=False, default=_json_default) + "\n"
        for record in records
    )
    atomic_write_text(path, payload)


def atomic_write_dataframe(path: str | Path, frame: pd.DataFrame) -> None:
    atomic_write_text(path, frame.to_csv(index=False))


def _installed_model_records() -> List[Dict[str, Any]]:
    if ollama is None:
        raise RuntimeError(
            "The 'ollama' Python package is not installed. Run `pip install ollama`."
        )
    response = ollama.list()
    models = _response_field(response, "models", []) or []
    records: List[Dict[str, Any]] = []
    for entry in models:
        name = _response_field(entry, "model", None) or _response_field(entry, "name", None)
        if name:
            records.append(
                {
                    "name": str(name),
                    "digest": _response_field(entry, "digest", None),
                    "size": _response_field(entry, "size", None),
                    "modified_at": str(_response_field(entry, "modified_at", "")) or None,
                }
            )
    return records


def check_ollama_model_available(model_name: str) -> Dict[str, Any]:
    """Validate availability using both dict and modern object-shaped list responses."""
    try:
        records = _installed_model_records()
    except Exception as exc:
        raise RuntimeError(
            f"Cannot reach Ollama while checking {model_name!r}: {exc}. "
            "Start it with `ollama serve`."
        ) from exc
    for record in records:
        if record["name"] == model_name:
            return record
    available = ", ".join(sorted(record["name"] for record in records)) or "none"
    raise RuntimeError(
        f"Ollama model {model_name!r} is not installed. Run `ollama pull {model_name}`. "
        f"Available models: {available}"
    )


def _safe_package_version(package: str) -> Optional[str]:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def _safe_command(command: Sequence[str]) -> Optional[str]:
    try:
        completed = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        output = (completed.stdout or completed.stderr).strip()
        return output or None
    except (OSError, subprocess.SubprocessError):
        return None


def write_configuration_manifest(
    output_folder: str | Path,
    questions: Optional[Sequence[Any]] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    folder = Path(output_folder)
    folder.mkdir(parents=True, exist_ok=True)
    source_path = Path(__file__).resolve()
    try:
        source_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
    except OSError:
        source_hash = None
    question_payload = json.dumps(questions or [], ensure_ascii=False, sort_keys=True)
    try:
        installed = _installed_model_records()
    except Exception as exc:
        installed = [{"error": f"{type(exc).__name__}: {exc}"}]
    digest_by_name = {
        record.get("name"): record.get("digest")
        for record in installed
        if record.get("name")
    }
    manifest: Dict[str, Any] = {
        "framework": "Strict Cross-Model Evaluation Framework",
        "created_utc": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "python_version": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "package_versions": {
            package: _safe_package_version(package)
            for package in ["ollama", "numpy", "pandas", "matplotlib", "seaborn", "scipy"]
        },
        "responder_model": RESPONDER_MODEL,
        "evaluator_model": EVALUATOR_MODEL,
        "cross_evaluator_model": CROSS_EVALUATOR_MODEL,
        "same_evaluator_model": SAME_EVALUATOR_MODEL,
        "blind_eval_model": BLIND_EVAL_MODEL,
        "responder_model_digest": digest_by_name.get(RESPONDER_MODEL),
        "evaluator_model_digest": digest_by_name.get(EVALUATOR_MODEL),
        "cross_evaluator_model_digest": digest_by_name.get(CROSS_EVALUATOR_MODEL),
        "same_evaluator_model_digest": digest_by_name.get(SAME_EVALUATOR_MODEL),
        "blind_eval_model_digest": digest_by_name.get(BLIND_EVAL_MODEL),
        "installed_models": installed,
        "ollama_seed": OLLAMA_SEED,
        "ollama_num_ctx": OLLAMA_NUM_CTX,
        "max_iterations": MAX_ITERATIONS,
        "gamma": GAMMA,
        "epsilon": EPSILON,
        "k_window": K_WINDOW,
        "r_max": R_MAX,
        "min_iterations": MIN_ITERATIONS,
        "ensemble_temperatures": list(ENSEMBLE_TEMPERATURES),
        "ensemble_min_successful": ENSEMBLE_MIN_SUCCESSFUL,
        "critical_criteria": CRITICAL_CRITERIA,
        "critical_criteria_tolerance": CRITICAL_CRITERIA_TOLERANCE,
        "penalty_schedule": PENALTY_SCHEDULE,
        "code_sha256": source_hash,
        "questions_sha256": hashlib.sha256(question_payload.encode("utf-8")).hexdigest(),
        "n_questions": len(questions or []),
        "git_commit": _safe_command(["git", "rev-parse", "HEAD"]),
        "git_status": _safe_command(["git", "status", "--short"]),
        "gpu_inventory": _safe_command(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"]
        ),
        "metric_definitions": {
            "refinement_attempts": "number of proposed revisions evaluated after A0",
            "evaluated_versions": "A0 plus every evaluated proposal",
            "accepted_states": "A0 plus accepted revisions retained in history",
            "accepted_revisions": "accepted states minus A0",
            "best_iteration": "proposal index at which the internally best retained state appeared",
            "operational_tokens": "shared A0 generation plus generator and loop-evaluator tokens; excludes research-only blind measurement",
        },
    }
    if extra:
        manifest["extra"] = dict(extra)
    atomic_write_json(folder / "configuration.json", manifest)
    return manifest


# ---------------------------------------------------------------------------
# Ablation protocol
# ---------------------------------------------------------------------------


ABLATION_CONFIGS: List[Tuple[str, bool, bool, bool]] = [
    ("Full", True, True, True),
    ("No Regression Guard", False, True, True),
    ("No Ensemble", True, False, True),
    ("No Strict Eval", True, True, False),
]


def build_factorial_configs(
    *,
    cross_evaluator_model: Optional[str] = None,
    same_evaluator_model: Optional[str] = None,
    use_ensemble: bool = False,
) -> List[Dict[str, Any]]:
    """Return the pre-specified 2 x 2 evaluator-by-stopping design."""
    cross_model = cross_evaluator_model or CROSS_EVALUATOR_MODEL
    same_model = same_evaluator_model or SAME_EVALUATOR_MODEL
    if cross_model == RESPONDER_MODEL:
        raise ValueError(
            "cross_evaluator_model must differ from RESPONDER_MODEL for the Cross Model ablation"
        )
    if same_model != RESPONDER_MODEL:
        raise ValueError(
            "same_evaluator_model must equal RESPONDER_MODEL for the Same Model ablation"
        )
    common = {
        "use_regression_guard": True,
        "use_ensemble": bool(use_ensemble),
        "strict_mode": True,
    }
    return [
        {
            "name": "Cross Dynamic",
            "evaluator_model": cross_model,
            "evaluator_mode": "cross_model",
            "stopping_policy": "dynamic",
            **common,
        },
        {
            "name": "Same Dynamic",
            "evaluator_model": same_model,
            "evaluator_mode": "same_model",
            "stopping_policy": "dynamic",
            **common,
        },
        {
            "name": "Cross Hard-Cap",
            "evaluator_model": cross_model,
            "evaluator_mode": "cross_model",
            "stopping_policy": "hard_cap_only",
            **common,
        },
        {
            "name": "Same Hard-Cap",
            "evaluator_model": same_model,
            "evaluator_mode": "same_model",
            "stopping_policy": "hard_cap_only",
            **common,
        },
    ]


def _legacy_config_dicts() -> List[Dict[str, Any]]:
    return [
        {
            "name": name,
            "use_regression_guard": guard,
            "use_ensemble": ensemble,
            "strict_mode": strict,
            "evaluator_model": EVALUATOR_MODEL,
            "evaluator_mode": "cross_model",
            "stopping_policy": "dynamic",
        }
        for name, guard, ensemble, strict in ABLATION_CONFIGS
    ]


def _audit_factorial_prefixes(
    results: Sequence[Dict[str, Any]], *, require_match: bool
) -> List[Dict[str, Any]]:
    """Audit the matched dynamic/fixed prefix for each evaluator mode."""
    audits: List[Dict[str, Any]] = []
    for evaluator_mode in ("cross_model", "same_model"):
        dynamic = next(
            (
                item
                for item in results
                if item.get("evaluator_mode") == evaluator_mode
                and item.get("stopping_policy") == "dynamic"
            ),
            None,
        )
        hard_cap = next(
            (
                item
                for item in results
                if item.get("evaluator_mode") == evaluator_mode
                and item.get("stopping_policy") == "hard_cap_only"
            ),
            None,
        )
        if dynamic is None or hard_cap is None:
            continue
        dynamic_candidates = dynamic["candidate_log"]
        hard_candidates = hard_cap["candidate_log"]
        compared = min(len(dynamic_candidates), len(hard_candidates))
        mismatch_iteration: Optional[int] = None
        for index in range(compared):
            left = dynamic_candidates[index]
            right = hard_candidates[index]
            signature_left = (
                left.get("candidate_answer_sha256"),
                left.get("focus_criterion"),
                left.get("accepted"),
                round(float(left.get("overall_score", 0.0)), 12),
            )
            signature_right = (
                right.get("candidate_answer_sha256"),
                right.get("focus_criterion"),
                right.get("accepted"),
                round(float(right.get("overall_score", 0.0)), 12),
            )
            if signature_left != signature_right:
                mismatch_iteration = index + 1
                break
        prefix_match = mismatch_iteration is None and len(dynamic_candidates) <= len(
            hard_candidates
        )
        audit = {
            "evaluator_mode": evaluator_mode,
            "dynamic_config": dynamic["config"],
            "hard_cap_config": hard_cap["config"],
            "dynamic_attempts": len(dynamic_candidates),
            "hard_cap_attempts": len(hard_candidates),
            "compared_attempts": compared,
            "prefix_match": prefix_match,
            "first_mismatch_iteration": mismatch_iteration,
        }
        audits.append(audit)
        for result in (dynamic, hard_cap):
            result["prefix_match"] = prefix_match
            result["prefix_compared_attempts"] = compared
            result["prefix_first_mismatch_iteration"] = mismatch_iteration
        if require_match and not prefix_match:
            raise RuntimeError(
                "matched-prefix audit failed for "
                f"{evaluator_mode} at iteration {mismatch_iteration}"
            )
    return audits


def _sum_usage(*usages: Mapping[str, int]) -> Dict[str, int]:
    return {
        key: sum(int(usage.get(key, 0)) for usage in usages) for key in _USAGE_KEYS
    }


def run_experiment_config(
    question: str,
    config_name: str,
    initial_answer: str,
    *,
    use_regression_guard: bool,
    use_ensemble: bool,
    strict_mode: bool,
    max_iterations: int = MAX_ITERATIONS,
    evaluator_model: Optional[str] = None,
    stopping_policy: str = "dynamic",
) -> Dict[str, Any]:
    final_answer, history, candidate_log, cost_log = run_adaptive_pipeline(
        question,
        max_iterations=max_iterations,
        initial_answer=initial_answer,
        use_regression_guard=use_regression_guard,
        use_ensemble=use_ensemble,
        strict_mode=strict_mode,
        evaluator_model=evaluator_model,
        stopping_policy=stopping_policy,
    )
    if not history:
        raise RuntimeError(f"{config_name}: pipeline returned no evaluated state")
    best_internal = max(history, key=lambda item: float(item["overall_score"]))
    return {
        "config": config_name,
        "final_answer": final_answer,
        "history": history,
        "candidate_log": candidate_log,
        "cost_log": cost_log,
        "internal_initial_score": float(history[0]["overall_score"]),
        "internal_final_score": float(best_internal["overall_score"]),
        "internal_score_gain": float(best_internal["overall_score"])
        - float(history[0]["overall_score"]),
        "best_iteration": int(best_internal["iteration"]),
        "use_regression_guard": bool(use_regression_guard),
        "use_ensemble": bool(use_ensemble),
        "strict_mode": bool(strict_mode),
        "evaluator_model": evaluator_model or EVALUATOR_MODEL,
        "evaluator_mode": (
            "same_model"
            if (evaluator_model or EVALUATOR_MODEL) == RESPONDER_MODEL
            else "cross_model"
        ),
        "stopping_policy": stopping_policy,
    }


def derive_dynamic_result_from_master(
    master_result: Mapping[str, Any], dynamic_config_name: str
) -> Dict[str, Any]:
    """Derive Dynamic from the exact physical Hard-Cap master trajectory."""
    master = copy.deepcopy(dict(master_result))
    master_cost = master["cost_log"]
    stop_iteration = int(master_cost.get("dynamic_stop_iteration", 0))
    stop_reason = str(master_cost.get("dynamic_stop_reason") or "")
    candidates = [
        item
        for item in master["candidate_log"]
        if int(item.get("iteration", 0)) <= stop_iteration
    ]
    history = [
        item
        for item in master["history"]
        if int(item.get("iteration", 0)) <= stop_iteration
    ]
    if not history:
        raise RuntimeError("shared master trajectory has no retained initial state")

    if candidates:
        checkpoint = candidates[-1].get("cost_checkpoint")
    else:
        checkpoint = master_cost.get("initial_cost_checkpoint")
    if not isinstance(checkpoint, Mapping):
        raise RuntimeError("shared master trajectory is missing its prefix cost checkpoint")

    run_usage = dict(checkpoint["run_usage"])
    role_usage = copy.deepcopy(dict(checkpoint["role_usage"]))
    best = max(history, key=lambda item: float(item["overall_score"]))
    for item in history:
        item["stopping_policy"] = "dynamic"
        item["shared_master_trajectory"] = True
    for item in candidates:
        item["stopping_policy"] = "dynamic"
        item["shared_master_trajectory"] = True

    dynamic_cost = copy.deepcopy(master_cost)
    dynamic_cost.update(
        {
            "total_tokens": int(run_usage.get("total", 0)),
            "prompt_tokens": int(run_usage.get("prompt", 0)),
            "completion_tokens": int(run_usage.get("completion", 0)),
            "all_call_attempts": int(run_usage.get("calls", 0)),
            "all_successful_calls": int(run_usage.get("successful_calls", 0)),
            "generator_call_attempts": int(role_usage["generator"]["calls"]),
            "generator_successful_calls": int(
                role_usage["generator"]["successful_calls"]
            ),
            "loop_evaluator_call_attempts": int(
                role_usage["loop_evaluator"]["calls"]
            ),
            "loop_evaluator_successful_calls": int(
                role_usage["loop_evaluator"]["successful_calls"]
            ),
            "generator_calls": int(role_usage["generator"]["calls"]),
            "evaluator_calls": int(role_usage["loop_evaluator"]["calls"]),
            "role_usage": role_usage,
            "wall_time": float(checkpoint["wall_time"]),
            "operational_wall_time": float(checkpoint["wall_time"]),
            "stopping_reason": stop_reason,
            "stopping_policy": "dynamic",
            "refinement_attempts": len(candidates),
            "evaluated_versions": 1 + len(candidates),
            "accepted_states": len(history),
            "accepted_revisions": max(len(history) - 1, 0),
            "rejected_candidates": sum(not item["accepted"] for item in candidates),
            "best_iteration": int(best["iteration"]),
            "total_iterations": len(candidates),
            "call_journal_end": int(checkpoint["call_journal_end"]),
            "derived_from_shared_master": True,
        }
    )
    master.update(
        {
            "config": dynamic_config_name,
            "final_answer": clean_final_answer(best["answer"]),
            "history": history,
            "candidate_log": candidates,
            "cost_log": dynamic_cost,
            "internal_initial_score": float(history[0]["overall_score"]),
            "internal_final_score": float(best["overall_score"]),
            "internal_score_gain": float(best["overall_score"])
            - float(history[0]["overall_score"]),
            "best_iteration": int(best["iteration"]),
            "stopping_policy": "dynamic",
            "derived_from_shared_master": True,
        }
    )
    return master


def _blind_fields(measurement: Mapping[str, Any]) -> Dict[str, Any]:
    data = measurement["eval_data"]
    return {
        "scores": dict(data.get("scores", {})),
        "raw_scores": dict(data.get("raw_scores", {})),
        "penalty_vector": dict(data.get("penalty_vector", {})),
        "remarks": dict(data.get("remarks", {})),
        "diagnostics": dict(data.get("diagnostics", {})),
        "recommendation": dict(data.get("recommendation", {})),
        "overall_score": float(measurement["score"]),
        "comparison_seed_requested": int(measurement["comparison_seed_requested"]),
        "comparison_seed_effective": int(measurement["comparison_seed_effective"]),
        "measurement_round": int(measurement["measurement_round"]),
        "measurement_calls": int(measurement["call_count"]),
    }


def _criterion_column(criterion: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", criterion.lower()).strip("_")


def _add_blind_score_columns(row: Dict[str, Any], blind: Mapping[str, Any]) -> None:
    for criterion in EVALUATION_CRITERIA:
        slug = _criterion_column(criterion)
        row[f"blind_adjusted_{slug}"] = blind["scores"].get(criterion)
        row[f"blind_raw_{slug}"] = blind["raw_scores"].get(criterion)
        row[f"blind_penalty_{slug}"] = blind["penalty_vector"].get(criterion)


def run_direct_baseline(
    question: str,
    answer: Optional[str] = None,
    blind_eval: Optional[Tuple[Dict[str, Any], float, int]] = None,
    token_usage: Optional[Mapping[str, int]] = None,
    generator_calls: int = 1,
    operational_wall_time_override: Optional[float] = None,
    measurement_wall_time_override: Optional[float] = None,
) -> Dict[str, Any]:
    """Standalone direct answer helper retained for notebook compatibility."""
    started = time.time()
    if answer is None:
        answer = clean_final_answer(generate_initial_answer(question))
    if blind_eval is None:
        eval_data, score, calls = blind_measurement_evaluation(question, answer)
    else:
        eval_data, score, calls = blind_eval
    elapsed = time.time() - started
    return {
        "answer": answer,
        "scores": dict(eval_data.get("scores", {})),
        "raw_scores": dict(eval_data.get("raw_scores", {})),
        "penalty_vector": dict(eval_data.get("penalty_vector", {})),
        "remarks": dict(eval_data.get("remarks", {})),
        "diagnostics": dict(eval_data.get("diagnostics", {})),
        "overall_score": float(score),
        "generator_calls": int(generator_calls),
        "evaluator_calls": int(calls),
        "total_tokens": int((token_usage or {}).get("total", 0)),
        "wall_time_s": elapsed,
        "operational_wall_time": operational_wall_time_override,
        "measurement_wall_time": measurement_wall_time_override,
    }


def run_ablation_suite(
    question: str,
    output_folder: str | Path = "Ablation_Results",
    question_index: Optional[int] = None,
    run_id: int = 1,
    *,
    domain: Optional[str] = None,
    split: str = "confirmatory",
    max_iterations: int = MAX_ITERATIONS,
    configurations: Optional[Sequence[Mapping[str, Any]]] = None,
    suite_label: str = "ablation",
    benchmark_metadata: Optional[Mapping[str, Any]] = None,
    require_prefix_match: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], pd.DataFrame]:
    """Run one complete paired block and persist it only after all conditions succeed."""
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    configuration_dicts = [
        dict(item) for item in (configurations or _legacy_config_dicts())
    ]
    loop_models = {
        str(item.get("evaluator_model") or EVALUATOR_MODEL)
        for item in configuration_dicts
    }
    if BLIND_EVAL_MODEL in {RESPONDER_MODEL, *loop_models}:
        raise RuntimeError(
            "BLIND_EVAL_MODEL must differ from the responder and every loop evaluator "
            "for an independent confirmatory measurement"
        )
    reset_accounting()
    q_index = int(question_index or 0)
    block_seed = OLLAMA_SEED + 1000 * q_index + int(run_id)
    comparison_seed = block_seed + 10_301
    config_seed_base = block_seed + 10_000
    common_meta = {
        "question_index": question_index,
        "run_id": int(run_id),
        "domain": domain,
        "split": split,
        "question": question,
        "block_seed": block_seed,
        "comparison_seed_requested": comparison_seed,
        "suite_label": suite_label,
    }
    if benchmark_metadata:
        common_meta.update(dict(benchmark_metadata))

    # One genuinely direct A0, with bounded retry. It is attributed to every
    # condition but physically generated only once.
    start_seed_block(block_seed)
    generation_before = _usage_snapshot(_role_usage["generator"])
    generation_started = time.time()
    shared_initial_answer: Optional[str] = None
    generation_errors: List[str] = []
    for attempt in range(1, 3):
        try:
            shared_initial_answer = generate_initial_answer(question)
            if shared_initial_answer and shared_initial_answer.strip():
                break
            generation_errors.append(f"attempt {attempt}: empty response")
        except Exception as exc:
            generation_errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
            shared_initial_answer = None
    if not shared_initial_answer:
        raise RuntimeError("shared A0 generation failed: " + "; ".join(generation_errors))
    shared_initial_answer = clean_final_answer(shared_initial_answer)
    generation_wall_time = time.time() - generation_started
    initial_generation_usage = _usage_delta(
        _usage_snapshot(_role_usage["generator"]), generation_before
    )
    initial_journal_end = len(_llm_call_journal)
    for entry in _llm_call_journal[:initial_journal_end]:
        entry["phase"] = "shared_initial_generation"

    results: List[Dict[str, Any]] = []
    if suite_label == "factorial":
        # V5 executes exactly one physical Hard-Cap master trajectory for each
        # evaluator mode. Dynamic is a counterfactual prefix of that same
        # trajectory, so backend nondeterminism cannot contaminate the stopping
        # contrast.
        for position, evaluator_mode in enumerate(
            ("cross_model", "same_model"), start=1
        ):
            hard_config = next(
                item
                for item in configuration_dicts
                if item.get("evaluator_mode") == evaluator_mode
                and item.get("stopping_policy") == "hard_cap_only"
            )
            dynamic_config = next(
                item
                for item in configuration_dicts
                if item.get("evaluator_mode") == evaluator_mode
                and item.get("stopping_policy") == "dynamic"
            )
            # Distinct evaluator modes receive distinct seed blocks, while the
            # Dynamic/Hard-Cap pair shares all physical calls.
            mode_seed = config_seed_base + 1000 * (position - 1)
            start_seed_block(mode_seed)
            master = run_experiment_config(
                question,
                str(hard_config["name"]),
                shared_initial_answer,
                use_regression_guard=bool(
                    hard_config.get("use_regression_guard", True)
                ),
                use_ensemble=bool(hard_config.get("use_ensemble", False)),
                strict_mode=bool(hard_config.get("strict_mode", True)),
                max_iterations=max_iterations,
                evaluator_model=str(
                    hard_config.get("evaluator_model") or EVALUATOR_MODEL
                ),
                stopping_policy="hard_cap_only",
            )
            master["evaluator_mode"] = evaluator_mode
            master["execution_position"] = position
            master["shared_master_id"] = f"{evaluator_mode}:{mode_seed}"
            master["derived_from_shared_master"] = False
            dynamic = derive_dynamic_result_from_master(
                master, str(dynamic_config["name"])
            )
            dynamic["evaluator_mode"] = evaluator_mode
            dynamic["execution_position"] = position
            dynamic["shared_master_id"] = master["shared_master_id"]
            for entry in _llm_call_journal[
                master["cost_log"]["call_journal_start"] : master["cost_log"][
                    "call_journal_end"
                ]
            ]:
                entry["phase"] = "shared_factorial_master_trajectory"
                entry["config"] = (
                    f"{dynamic['config']}|{master['config']}"
                )
                entry["shared_master_id"] = master["shared_master_id"]
            results.extend((dynamic, master))
    else:
        configs = list(configuration_dicts)
        random.Random(block_seed + 400).shuffle(configs)
        for position, config in enumerate(configs, start=1):
            name = str(config["name"])
            start_seed_block(config_seed_base)
            result = run_experiment_config(
                question,
                name,
                shared_initial_answer,
                use_regression_guard=bool(config.get("use_regression_guard", True)),
                use_ensemble=bool(config.get("use_ensemble", False)),
                strict_mode=bool(config.get("strict_mode", True)),
                max_iterations=max_iterations,
                evaluator_model=str(
                    config.get("evaluator_model") or EVALUATOR_MODEL
                ),
                stopping_policy=str(config.get("stopping_policy", "dynamic")),
            )
            result["evaluator_mode"] = str(
                config.get("evaluator_mode") or result["evaluator_mode"]
            )
            result["execution_position"] = position
            for entry in _llm_call_journal[
                result["cost_log"]["call_journal_start"] : result["cost_log"][
                    "call_journal_end"
                ]
            ]:
                entry["phase"] = "refinement_pipeline"
                entry["config"] = name
            results.append(result)

    prefix_audits = _audit_factorial_prefixes(
        results, require_match=require_prefix_match
    )

    # A0 and every final are judged as one synchronized batch. A failed item
    # forces a complete-block retry under the next common seed.
    answers_to_measure = {"Direct LLM": shared_initial_answer}
    answers_to_measure.update({result["config"]: result["final_answer"] for result in results})
    measurement_results = blind_measurement_batch(
        question,
        answers_to_measure,
        comparison_seed=comparison_seed,
        max_rounds=3,
    )
    initial_measurement = measurement_results["Direct LLM"]
    initial_blind = _blind_fields(initial_measurement)

    baseline_measurement_usage = initial_measurement["usage"]
    baseline_total_usage = _sum_usage(initial_generation_usage, baseline_measurement_usage)
    baseline: Dict[str, Any] = {
        "answer": shared_initial_answer,
        **initial_blind,
        "generator_calls": initial_generation_usage["calls"],
        "evaluator_calls": baseline_measurement_usage["calls"],
        "total_tokens": baseline_total_usage["total"],
        "operational_tokens": initial_generation_usage["total"],
        "initial_generation_tokens": initial_generation_usage,
        "refinement_generator_tokens": _empty_usage(),
        "loop_evaluator_tokens": _empty_usage(),
        "measurement_evaluator_tokens": baseline_measurement_usage,
        "wall_time_s": generation_wall_time + float(initial_measurement["wall_time"]),
        "operational_wall_time": generation_wall_time,
        "measurement_wall_time": float(initial_measurement["wall_time"]),
    }

    rows: List[Dict[str, Any]] = []
    baseline_row: Dict[str, Any] = {
        **common_meta,
        "config": "Direct LLM",
        "initial_score": initial_blind["overall_score"],
        "final_score": initial_blind["overall_score"],
        "best_score": initial_blind["overall_score"],
        "score_gain": 0.0,
        "internal_initial_score": None,
        "internal_final_score": None,
        "internal_score_gain": None,
        "best_iteration": 0,
        "refinement_attempts": 0,
        "evaluated_versions": 1,
        "accepted_states": 1,
        "accepted_revisions": 0,
        "accepted_candidates": 0,
        "rejected_candidates": 0,
        "total_candidates": 0,
        "total_iterations": 0,
        "initial_generator_calls": initial_generation_usage["calls"],
        "refinement_generator_calls": 0,
        "loop_evaluator_calls": 0,
        "measurement_evaluator_calls": baseline_measurement_usage["calls"],
        "generator_calls": initial_generation_usage["calls"],
        "evaluator_calls": baseline_measurement_usage["calls"],
        "initial_generation_tokens": initial_generation_usage["total"],
        "refinement_generator_tokens": 0,
        "loop_evaluator_tokens": 0,
        "measurement_evaluator_tokens": baseline_measurement_usage["total"],
        "operational_tokens": initial_generation_usage["total"],
        "total_tokens": baseline_total_usage["total"],
        "wall_time_s": baseline["wall_time_s"],
        "operational_wall_time": generation_wall_time,
        "measurement_wall_time": baseline["measurement_wall_time"],
        "stopping_reason": "direct_generation",
        "use_regression_guard": None,
        "use_ensemble": None,
        "strict_mode": None,
        "evaluator_model": None,
        "evaluator_mode": "direct",
        "stopping_policy": "direct",
        "prefix_match": None,
        "prefix_compared_attempts": None,
        "prefix_first_mismatch_iteration": None,
        "execution_position": 0,
        "comparison_seed_effective": initial_blind["comparison_seed_effective"],
        "measurement_round": initial_blind["measurement_round"],
        "ensemble_degraded_evaluations": 0,
        "minimum_ensemble_success_count": None,
    }
    _add_blind_score_columns(baseline_row, initial_blind)
    rows.append(baseline_row)

    for result in results:
        final_measurement = measurement_results[result["config"]]
        final_blind = _blind_fields(final_measurement)
        result.update(
            {
                "initial_score": initial_blind["overall_score"],
                "final_score": final_blind["overall_score"],
                "score_gain": final_blind["overall_score"] - initial_blind["overall_score"],
                "blind_initial_scores": initial_blind["scores"],
                "blind_initial_raw_scores": initial_blind["raw_scores"],
                "blind_initial_penalty_vector": initial_blind["penalty_vector"],
                "blind_final_scores": final_blind["scores"],
                "blind_final_raw_scores": final_blind["raw_scores"],
                "blind_final_penalty_vector": final_blind["penalty_vector"],
                "blind_final_remarks": final_blind["remarks"],
                "blind_final_diagnostics": final_blind["diagnostics"],
                "comparison_seed_effective": final_blind["comparison_seed_effective"],
                "measurement_round": final_blind["measurement_round"],
            }
        )
        pipeline_role = result["cost_log"]["role_usage"]
        refinement_generation = pipeline_role["generator"]
        loop_evaluation = pipeline_role["loop_evaluator"]
        combined_measurement = _sum_usage(
            baseline_measurement_usage, final_measurement["usage"]
        )
        operational_usage = _sum_usage(
            initial_generation_usage, refinement_generation, loop_evaluation
        )
        total_usage = _sum_usage(operational_usage, combined_measurement)
        degraded_count = sum(
            bool(entry.get("ensemble_degraded", False))
            for entry in result["history"] + result["candidate_log"]
        )
        ensemble_counts = [
            int(entry.get("ensemble_success_count", 1))
            for entry in result["history"] + result["candidate_log"]
        ]
        result.update(
            {
                "initial_generation_tokens": initial_generation_usage,
                "refinement_generator_tokens": refinement_generation,
                "loop_evaluator_tokens": loop_evaluation,
                "measurement_evaluator_tokens": combined_measurement,
                "operational_tokens": operational_usage["total"],
            }
        )
        row: Dict[str, Any] = {
            **common_meta,
            "config": result["config"],
            "initial_score": result["initial_score"],
            "final_score": result["final_score"],
            "best_score": result["final_score"],
            "score_gain": result["score_gain"],
            "internal_initial_score": result["internal_initial_score"],
            "internal_final_score": result["internal_final_score"],
            "internal_score_gain": result["internal_score_gain"],
            "best_iteration": result["best_iteration"],
            "refinement_attempts": result["cost_log"]["refinement_attempts"],
            "evaluated_versions": result["cost_log"]["evaluated_versions"],
            "accepted_states": result["cost_log"]["accepted_states"],
            "accepted_revisions": result["cost_log"]["accepted_revisions"],
            "accepted_candidates": result["cost_log"]["accepted_revisions"],
            "rejected_candidates": result["cost_log"]["rejected_candidates"],
            "total_candidates": len(result["candidate_log"]),
            "total_iterations": result["cost_log"]["refinement_attempts"],
            "initial_generator_calls": initial_generation_usage["calls"],
            "refinement_generator_calls": refinement_generation["calls"],
            "loop_evaluator_calls": loop_evaluation["calls"],
            "measurement_evaluator_calls": combined_measurement["calls"],
            "generator_calls": initial_generation_usage["calls"] + refinement_generation["calls"],
            "evaluator_calls": loop_evaluation["calls"] + combined_measurement["calls"],
            "initial_generation_tokens": initial_generation_usage["total"],
            "refinement_generator_tokens": refinement_generation["total"],
            "loop_evaluator_tokens": loop_evaluation["total"],
            "measurement_evaluator_tokens": combined_measurement["total"],
            "operational_tokens": operational_usage["total"],
            "total_tokens": total_usage["total"],
            "wall_time_s": generation_wall_time
            + float(result["cost_log"]["wall_time"])
            + float(initial_measurement["wall_time"])
            + float(final_measurement["wall_time"]),
            "operational_wall_time": generation_wall_time
            + float(result["cost_log"]["operational_wall_time"]),
            "measurement_wall_time": float(initial_measurement["wall_time"])
            + float(final_measurement["wall_time"]),
            "stopping_reason": result["cost_log"]["stopping_reason"],
            "use_regression_guard": result["use_regression_guard"],
            "use_ensemble": result["use_ensemble"],
            "strict_mode": result["strict_mode"],
            "evaluator_model": result["evaluator_model"],
            "evaluator_mode": result["evaluator_mode"],
            "stopping_policy": result["stopping_policy"],
            "shared_master_id": result.get("shared_master_id"),
            "derived_from_shared_master": result.get(
                "derived_from_shared_master", False
            ),
            "prefix_match": result.get("prefix_match"),
            "prefix_compared_attempts": result.get("prefix_compared_attempts"),
            "prefix_first_mismatch_iteration": result.get(
                "prefix_first_mismatch_iteration"
            ),
            "execution_position": result["execution_position"],
            "comparison_seed_effective": final_blind["comparison_seed_effective"],
            "measurement_round": final_blind["measurement_round"],
            "ensemble_degraded_evaluations": degraded_count,
            "minimum_ensemble_success_count": min(ensemble_counts) if ensemble_counts else None,
        }
        _add_blind_score_columns(row, final_blind)
        rows.append(row)

    frame = pd.DataFrame(rows)
    output_records: List[Dict[str, Any]] = [
        {
            **common_meta,
            "config": "Direct LLM",
            "final_answer": shared_initial_answer,
            "blind_measurement": initial_blind,
            "cost_breakdown": {
                "initial_generation": initial_generation_usage,
                "measurement": baseline_measurement_usage,
                "operational_tokens": baseline["operational_tokens"],
                "total_tokens": baseline["total_tokens"],
            },
        }
    ]
    iteration_records: List[Dict[str, Any]] = []
    candidate_records: List[Dict[str, Any]] = []
    for result in results:
        output_records.append(
            {
                **common_meta,
                "config": result["config"],
                "execution_position": result["execution_position"],
                "final_answer": result["final_answer"],
                "initial_score": result["initial_score"],
                "final_score": result["final_score"],
                "score_gain": result["score_gain"],
                "blind_final_scores": result["blind_final_scores"],
                "blind_final_raw_scores": result["blind_final_raw_scores"],
                "blind_final_penalty_vector": result["blind_final_penalty_vector"],
                "blind_final_remarks": result["blind_final_remarks"],
                "blind_final_diagnostics": result["blind_final_diagnostics"],
                "internal_initial_score": result["internal_initial_score"],
                "internal_final_score": result["internal_final_score"],
                "use_regression_guard": result["use_regression_guard"],
                "use_ensemble": result["use_ensemble"],
                "strict_mode": result["strict_mode"],
                "evaluator_model": result["evaluator_model"],
                "evaluator_mode": result["evaluator_mode"],
                "stopping_policy": result["stopping_policy"],
                "shared_master_id": result.get("shared_master_id"),
                "derived_from_shared_master": result.get(
                    "derived_from_shared_master", False
                ),
                "prefix_match": result.get("prefix_match"),
                "comparison_seed_effective": result["comparison_seed_effective"],
                "measurement_round": result["measurement_round"],
                "cost_breakdown": {
                    "initial_generation": result["initial_generation_tokens"],
                    "refinement_generator": result["refinement_generator_tokens"],
                    "loop_evaluator": result["loop_evaluator_tokens"],
                    "measurement": result["measurement_evaluator_tokens"],
                    "operational_tokens": result["operational_tokens"],
                },
            }
        )
        iteration_records.append(
            {**common_meta, "config": result["config"], "history": result["history"]}
        )
        candidate_records.append(
            {
                **common_meta,
                "config": result["config"],
                "candidate_log": result["candidate_log"],
            }
        )

    # All writes occur after the complete five-condition block succeeds. Each
    # replacement is atomic and no old file is deleted beforehand.
    summary_name = (
        "factorial_summary.csv" if suite_label == "factorial" else "ablation_summary.csv"
    )
    atomic_write_dataframe(output / summary_name, frame)
    atomic_write_dataframe(output / "experiment_summary.csv", frame)
    atomic_write_text(output / "baseline_answer.txt", shared_initial_answer)
    write_jsonl_atomic(output / "final_outputs.jsonl", output_records)
    write_jsonl_atomic(output / "iteration_logs.jsonl", iteration_records)
    write_jsonl_atomic(output / "candidate_logs.jsonl", candidate_records)
    write_jsonl_atomic(
        output / "call_journal.jsonl",
        ({**common_meta, **entry} for entry in _llm_call_journal),
    )
    atomic_write_json(
        output / "block_metadata.json",
        {
            **common_meta,
            "config_execution_order": [result["config"] for result in results],
            "comparison_seed_effective": initial_blind["comparison_seed_effective"],
            "measurement_round": initial_blind["measurement_round"],
            "measurement_round_audit": initial_measurement["round_audit"],
            "prefix_audits": prefix_audits,
            "require_prefix_match": bool(require_prefix_match),
            "factorial_pairing_strategy": (
                "single_physical_master_trajectory_per_evaluator_mode"
                if suite_label == "factorial"
                else None
            ),
            "physical_suite_usage": _usage_snapshot(),
        },
    )
    return baseline, results, frame


def build_summary_table(
    results: Sequence[Mapping[str, Any]],
    output_folder: Optional[str | Path] = None,
) -> pd.DataFrame:
    """Compatibility helper for already-measured configuration result dictionaries."""
    rows = []
    for result in results:
        cost = result.get("cost_log", {})
        rows.append(
            {
                "config": result.get("config"),
                "initial_score": result.get("initial_score"),
                "final_score": result.get("final_score"),
                "score_gain": result.get("score_gain"),
                "internal_initial_score": result.get("internal_initial_score"),
                "internal_final_score": result.get("internal_final_score"),
                "internal_score_gain": result.get("internal_score_gain"),
                "best_iteration": result.get("best_iteration"),
                "refinement_attempts": cost.get("refinement_attempts"),
                "evaluated_versions": cost.get("evaluated_versions"),
                "accepted_states": cost.get("accepted_states"),
                "accepted_revisions": cost.get("accepted_revisions"),
                "total_tokens": cost.get("total_tokens"),
                "operational_tokens": result.get("operational_tokens"),
                "stopping_reason": cost.get("stopping_reason"),
            }
        )
    frame = pd.DataFrame(rows)
    if output_folder is not None:
        atomic_write_dataframe(Path(output_folder) / "ablation_configs_summary.csv", frame)
    return frame


# ---------------------------------------------------------------------------
# Question-level summaries, inference and sensitivity analysis
# ---------------------------------------------------------------------------


def _require_columns(frame: pd.DataFrame, columns: Sequence[str], caller: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{caller}: missing required columns: {missing}")


def _question_level_frame(global_df: pd.DataFrame) -> pd.DataFrame:
    _require_columns(global_df, ["question_index", "config", "final_score"], "analysis")
    numeric_columns = [
        column
        for column in [
            "initial_score",
            "final_score",
            "score_gain",
            "internal_initial_score",
            "internal_final_score",
            "internal_score_gain",
            "best_score",
            "best_iteration",
            "refinement_attempts",
            "evaluated_versions",
            "accepted_states",
            "accepted_revisions",
            "accepted_candidates",
            "rejected_candidates",
            "total_candidates",
            "generator_calls",
            "evaluator_calls",
            "operational_tokens",
            "total_tokens",
            "wall_time_s",
        ]
        if column in global_df.columns
    ]
    aggregations = {column: "mean" for column in numeric_columns}
    per_question = (
        global_df.groupby(["question_index", "config"], as_index=False, dropna=False)
        .agg(aggregations)
    )
    return per_question


def build_mean_std_summary(
    global_df: pd.DataFrame, output_folder: str | Path = "Ablation_Results"
) -> pd.DataFrame:
    """Descriptives across independent question-level means, not question×run rows."""
    per_question = _question_level_frame(global_df)
    metric_columns = [
        column
        for column in per_question.columns
        if column not in {"question_index", "config"}
    ]
    rows: List[Dict[str, Any]] = []
    for config, group in per_question.groupby("config", dropna=False):
        row: Dict[str, Any] = {
            "config": config,
            "n_questions": int(group["question_index"].nunique()),
            "n_question_run_rows": int((global_df["config"] == config).sum()),
            "statistical_unit": "question_mean_across_runs",
        }
        for metric in metric_columns:
            values = pd.to_numeric(group[metric], errors="coerce").dropna()
            row[f"{metric}_mean"] = float(values.mean()) if len(values) else None
            row[f"{metric}_std"] = float(values.std(ddof=1)) if len(values) > 1 else None
            row[f"{metric}_median"] = float(values.median()) if len(values) else None
        rows.append(row)
    summary = pd.DataFrame(rows).sort_values("config").reset_index(drop=True)
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_dataframe(output / "mean_std_summary.csv", summary)
    atomic_write_dataframe(output / "question_level_means.csv", per_question)
    return summary


def build_best_count_table(global_df: pd.DataFrame) -> pd.DataFrame:
    per_question = _question_level_frame(global_df)[
        ["question_index", "config", "final_score"]
    ].copy()
    per_question["question_max"] = per_question.groupby("question_index")[
        "final_score"
    ].transform("max")
    per_question["is_best_or_tied"] = np.isclose(
        per_question["final_score"], per_question["question_max"], atol=1e-9, rtol=0
    )
    result = (
        per_question.groupby("config", as_index=False)["is_best_or_tied"]
        .sum()
        .rename(columns={"is_best_or_tied": "best_or_tied_count"})
    )
    n_questions = int(per_question["question_index"].nunique())
    result["n_questions"] = n_questions
    result["fraction"] = result["best_or_tied_count"] / max(n_questions, 1)
    return result.sort_values(
        ["best_or_tied_count", "config"], ascending=[False, True]
    ).reset_index(drop=True)


def build_efficiency_table(global_df: pd.DataFrame) -> pd.DataFrame:
    _require_columns(
        global_df,
        ["question_index", "config", "final_score", "operational_tokens"],
        "build_efficiency_table",
    )
    per_question = _question_level_frame(global_df)
    aggregate = (
        per_question.groupby("config", as_index=False)
        .agg(
            final_score=("final_score", "mean"),
            operational_tokens=("operational_tokens", "mean"),
        )
    )
    direct = aggregate[aggregate["config"] == "Direct LLM"]
    if direct.empty:
        raise ValueError("build_efficiency_table requires a Direct LLM row")
    direct_score = float(direct.iloc[0]["final_score"])
    direct_tokens = float(direct.iloc[0]["operational_tokens"])
    aggregate["gain_vs_direct"] = aggregate["final_score"] - direct_score
    aggregate["extra_operational_tokens"] = (
        aggregate["operational_tokens"] - direct_tokens
    )
    aggregate["gain_per_10k_operational_tokens"] = aggregate.apply(
        lambda row: (
            float(row["gain_vs_direct"])
            / float(row["extra_operational_tokens"])
            * 10_000.0
            if float(row["extra_operational_tokens"]) > 0
            else np.nan
        ),
        axis=1,
    )
    return aggregate.sort_values("gain_vs_direct", ascending=False).reset_index(drop=True)


def build_domain_summary(
    global_df: pd.DataFrame, output_folder: str | Path = "Ablation_Results"
) -> pd.DataFrame:
    """Descriptive domain breakdown after averaging repetitions within question."""
    _require_columns(
        global_df,
        ["question_index", "domain", "config", "final_score"],
        "build_domain_summary",
    )
    per_question = (
        global_df.groupby(["question_index", "domain", "config"], as_index=False, dropna=False)[
            "final_score"
        ]
        .mean()
    )
    summary = (
        per_question.groupby(["domain", "config"], as_index=False, dropna=False)
        .agg(
            final_score_mean=("final_score", "mean"),
            final_score_std=("final_score", "std"),
            n_questions=("question_index", "nunique"),
        )
    )
    atomic_write_dataframe(Path(output_folder) / "domain_summary.csv", summary)
    return summary


def _holm_bonferroni(pvalues: Sequence[Optional[float]]) -> List[Optional[float]]:
    """Full-precision Holm step-down adjustment, returned in input order."""
    indexed = [(index, float(value)) for index, value in enumerate(pvalues) if value is not None]
    adjusted: List[Optional[float]] = [None] * len(pvalues)
    indexed.sort(key=lambda pair: pair[1])
    running_max = 0.0
    total = len(indexed)
    for rank, (original_index, value) in enumerate(indexed):
        candidate = min(1.0, (total - rank) * value)
        candidate = max(running_max, candidate)
        adjusted[original_index] = candidate
        running_max = candidate
    return adjusted


def _paired_effect_sizes(
    score_a: pd.Series,
    score_b: pd.Series,
    *,
    bootstrap_resamples: int = 10_000,
    seed: int = OLLAMA_SEED,
) -> Dict[str, Optional[float]]:
    difference = score_a.to_numpy(dtype=float) - score_b.to_numpy(dtype=float)
    output: Dict[str, Optional[float]] = {
        "cohens_dz": None,
        "rank_biserial_r": None,
        "ci95_low": None,
        "ci95_high": None,
    }
    if len(difference) < 2:
        return output
    standard_deviation = float(difference.std(ddof=1))
    if standard_deviation > 0:
        output["cohens_dz"] = float(difference.mean() / standard_deviation)
    nonzero = difference[~np.isclose(difference, 0.0, atol=1e-15)]
    if len(nonzero):
        ranks = stats.rankdata(np.abs(nonzero))
        positive = float(ranks[nonzero > 0].sum())
        negative = float(ranks[nonzero < 0].sum())
        if positive + negative > 0:
            output["rank_biserial_r"] = (positive - negative) / (positive + negative)
    rng = np.random.default_rng(seed)
    indices = rng.integers(0, len(difference), size=(int(bootstrap_resamples), len(difference)))
    bootstrap_means = difference[indices].mean(axis=1)
    output["ci95_low"] = float(np.percentile(bootstrap_means, 2.5))
    output["ci95_high"] = float(np.percentile(bootstrap_means, 97.5))
    return output


def run_wilcoxon_tests(
    global_df: pd.DataFrame,
    output_folder: str | Path = "Ablation_Results",
    *,
    bootstrap_resamples: int = 10_000,
    confirmatory_split: Optional[str] = "confirmatory",
) -> pd.DataFrame:
    """Paired tests on question-level means; only three pre-specified tests are corrected."""
    analysis_df = global_df
    if (
        confirmatory_split is not None
        and "split" in global_df.columns
        and confirmatory_split in set(global_df["split"].dropna().astype(str))
    ):
        analysis_df = global_df[global_df["split"].astype(str) == confirmatory_split].copy()
    per_question = _question_level_frame(analysis_df)
    primary = [
        ("No Ensemble", "Full", "greater"),
        ("No Ensemble", "No Regression Guard", "greater"),
        ("No Ensemble", "No Strict Eval", "greater"),
    ]
    secondary = [
        ("Full", "Direct LLM", "greater"),
        ("No Ensemble", "Direct LLM", "greater"),
        ("Full", "No Strict Eval", "greater"),
        ("Full", "No Regression Guard", "two-sided"),
    ]

    def compare(config_a: str, config_b: str, alternative: str) -> Tuple[Dict[str, Any], Optional[float]]:
        left = per_question[per_question["config"] == config_a][
            ["question_index", "final_score"]
        ].rename(columns={"final_score": "score_a"})
        right = per_question[per_question["config"] == config_b][
            ["question_index", "final_score"]
        ].rename(columns={"final_score": "score_b"})
        pairs = left.merge(right, on="question_index", how="inner").dropna()
        row: Dict[str, Any] = {
            "comparison": (
                f"{config_a} > {config_b}"
                if alternative == "greater"
                else f"{config_a} vs {config_b}"
            ),
            "config_a": config_a,
            "config_b": config_b,
            "alternative": alternative,
            "statistical_unit": "question_mean_across_runs",
            "n_pairs": len(pairs),
            "mean_a": float(pairs["score_a"].mean()) if len(pairs) else None,
            "mean_b": float(pairs["score_b"].mean()) if len(pairs) else None,
            "mean_difference": float((pairs["score_a"] - pairs["score_b"]).mean())
            if len(pairs)
            else None,
            "wilcoxon_stat": None,
            "p_value": None,
            "significant_p05": None,
        }
        raw_p: Optional[float] = None
        if len(pairs) >= 3:
            differences = pairs["score_a"].to_numpy() - pairs["score_b"].to_numpy()
            if np.allclose(differences, 0.0):
                statistic, raw_p = 0.0, 1.0
            else:
                statistic, raw_p = stats.wilcoxon(
                    pairs["score_a"],
                    pairs["score_b"],
                    zero_method="wilcox",
                    alternative=alternative,
                )
                statistic, raw_p = float(statistic), float(raw_p)
            row.update(
                {
                    "wilcoxon_stat": statistic,
                    "p_value": raw_p,
                    "significant_p05": raw_p < 0.05,
                    **_paired_effect_sizes(
                        pairs["score_a"],
                        pairs["score_b"],
                        bootstrap_resamples=bootstrap_resamples,
                        seed=OLLAMA_SEED + len(config_a) + len(config_b),
                    ),
                }
            )
        else:
            row["note"] = "n < 3; inferential test not run"
        return row, raw_p

    rows: List[Dict[str, Any]] = []
    primary_p: List[Optional[float]] = []
    for config_a, config_b, alternative in primary:
        row, p_value = compare(config_a, config_b, alternative)
        row["role"] = "primary_pre_specified"
        rows.append(row)
        primary_p.append(p_value)
    adjusted = _holm_bonferroni(primary_p)
    for row, holm_value in zip(rows, adjusted):
        row["holm_p_value"] = holm_value
        row["significant_holm_p05"] = (
            holm_value < 0.05 if holm_value is not None else None
        )
    for config_a, config_b, alternative in secondary:
        row, _ = compare(config_a, config_b, alternative)
        row["role"] = "secondary_exploratory"
        row["holm_p_value"] = None
        row["significant_holm_p05"] = None
        rows.append(row)

    tests = pd.DataFrame(rows)
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_dataframe(output / "statistical_tests.csv", tests)

    # A clearly labelled pseudo-replicated diagnostic is optional context only.
    if "run_id" in analysis_df.columns:
        diagnostic_rows: List[Dict[str, Any]] = []
        for config_a, config_b, alternative in primary + secondary:
            left = analysis_df[analysis_df["config"] == config_a][
                ["question_index", "run_id", "final_score"]
            ].rename(columns={"final_score": "score_a"})
            right = analysis_df[analysis_df["config"] == config_b][
                ["question_index", "run_id", "final_score"]
            ].rename(columns={"final_score": "score_b"})
            pairs = left.merge(right, on=["question_index", "run_id"], how="inner")
            diagnostic_rows.append(
                {
                    "comparison": f"{config_a} vs {config_b}",
                    "alternative": alternative,
                    "role": "diagnostic_only_question_run_pseudoreplicated",
                    "n_pairs": len(pairs),
                    "mean_difference": float((pairs["score_a"] - pairs["score_b"]).mean())
                    if len(pairs)
                    else None,
                }
            )
        atomic_write_dataframe(
            output / "statistical_tests_run_level_diagnostic.csv",
            pd.DataFrame(diagnostic_rows),
        )
    return tests


def run_measurement_penalty_sensitivity(
    global_df: pd.DataFrame,
    output_folder: str | Path = "Ablation_Results",
    multipliers: Sequence[float] = (0.5, 1.0, 1.5),
) -> pd.DataFrame:
    """
    Re-score the fixed blind-measurement outputs under alternative penalties.

    This is a measurement-only sensitivity analysis. It does not reconstruct
    counterfactual refinement paths; a full-loop sensitivity requires reruns.
    """
    raw_columns = [f"blind_raw_{_criterion_column(c)}" for c in EVALUATION_CRITERIA]
    penalty_columns = [
        f"blind_penalty_{_criterion_column(c)}" for c in EVALUATION_CRITERIA
    ]
    _require_columns(
        global_df,
        ["question_index", "config", *raw_columns, *penalty_columns],
        "run_measurement_penalty_sensitivity",
    )
    records: List[Dict[str, Any]] = []
    for multiplier in multipliers:
        for _, row in global_df.iterrows():
            adjusted = {
                criterion: max(
                    1.0,
                    float(row[raw_col]) - float(row[penalty_col]) * float(multiplier),
                )
                for criterion, raw_col, penalty_col in zip(
                    EVALUATION_CRITERIA, raw_columns, penalty_columns
                )
            }
            records.append(
                {
                    "question_index": row["question_index"],
                    "run_id": row.get("run_id"),
                    "config": row["config"],
                    "penalty_multiplier": float(multiplier),
                    "measurement_only_score": calculate_overall_score(adjusted),
                    "scope": "measurement_only_fixed_outputs_not_full_loop",
                }
            )
    long_frame = pd.DataFrame(records)
    per_question = (
        long_frame.groupby(
            ["question_index", "config", "penalty_multiplier", "scope"], as_index=False
        )["measurement_only_score"]
        .mean()
    )
    summary = (
        per_question.groupby(["config", "penalty_multiplier", "scope"], as_index=False)
        .agg(
            score_mean=("measurement_only_score", "mean"),
            score_std=("measurement_only_score", "std"),
            n_questions=("question_index", "nunique"),
        )
    )
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_dataframe(output / "penalty_sensitivity_measurement_only_long.csv", long_frame)
    atomic_write_dataframe(output / "penalty_sensitivity_measurement_only_summary.csv", summary)
    return summary


def create_human_validation_template(
    global_df: pd.DataFrame,
    output_folder: str | Path = "Ablation_Results",
    *,
    raters_per_answer: int = 2,
) -> pd.DataFrame:
    """Create a blinded human-rating sheet; no LLM score is exposed to raters."""
    _require_columns(global_df, ["question_index", "run_id", "config", "question"], "human template")
    rows: List[Dict[str, Any]] = []
    for _, record in global_df.iterrows():
        answer_id = hashlib.sha256(
            f"{record['question_index']}|{record['run_id']}|{record['config']}".encode("utf-8")
        ).hexdigest()[:16]
        for rater_slot in range(1, int(raters_per_answer) + 1):
            row: Dict[str, Any] = {
                "answer_id": answer_id,
                "rater_slot": rater_slot,
                "question": record["question"],
                "answer_text": "FILL_FROM_final_outputs.jsonl_BY_answer_id_mapping",
            }
            for criterion in EVALUATION_CRITERIA:
                slug = _criterion_column(criterion)
                row[f"human_{slug}_1_to_5"] = ""
            row["human_overall_comment"] = ""
            rows.append(row)
    template = pd.DataFrame(rows)
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_dataframe(output / "human_validation_blinded_template.csv", template)
    key = global_df[["question_index", "run_id", "config"]].copy()
    key["answer_id"] = key.apply(
        lambda record: hashlib.sha256(
            f"{record['question_index']}|{record['run_id']}|{record['config']}".encode("utf-8")
        ).hexdigest()[:16],
        axis=1,
    )
    atomic_write_dataframe(output / "human_validation_answer_key_KEEP_BLINDED.csv", key)
    return template


def plot_global_ablation_results(
    global_df: pd.DataFrame, output_folder: str | Path = "Ablation_Results"
) -> None:
    """Generate compact question-level quality, cost and convergence figures."""
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    per_question = _question_level_frame(global_df)
    order = [
        name
        for name in ["Direct LLM", "Full", "No Regression Guard", "No Ensemble", "No Strict Eval"]
        if name in set(per_question["config"])
    ]
    palette = dict(zip(order, sns.color_palette("colorblind", n_colors=len(order))))

    figure, axis = plt.subplots(figsize=(11, 6))
    sns.barplot(
        data=per_question,
        x="config",
        y="final_score",
        hue="config",
        order=order,
        hue_order=order,
        palette=palette,
        errorbar="sd",
        legend=False,
        ax=axis,
    )
    axis.set(title="Blind final quality by configuration (question-level mean ± SD)", xlabel="", ylabel="Score [0,1]")
    axis.tick_params(axis="x", rotation=20)
    axis.set_ylim(0, 1)
    figure.tight_layout()
    figure.savefig(output / "global_final_quality.png", dpi=200, bbox_inches="tight")
    plt.close(figure)

    if "operational_tokens" in per_question.columns:
        aggregate = per_question.groupby("config", as_index=False).agg(
            final_score=("final_score", "mean"),
            operational_tokens=("operational_tokens", "mean"),
        )
        figure, axis = plt.subplots(figsize=(9, 6))
        for _, record in aggregate.iterrows():
            axis.scatter(
                record["operational_tokens"],
                record["final_score"],
                s=100,
                color=palette.get(record["config"]),
            )
            axis.annotate(
                record["config"],
                (record["operational_tokens"], record["final_score"]),
                xytext=(6, 5),
                textcoords="offset points",
            )
        axis.set(
            title="Quality–cost trade-off",
            xlabel="Mean operational tokens (blind measurement excluded)",
            ylabel="Mean blind final score",
        )
        figure.tight_layout()
        figure.savefig(output / "global_quality_cost_tradeoff.png", dpi=200, bbox_inches="tight")
        plt.close(figure)

    if "best_iteration" in per_question.columns:
        figure, axis = plt.subplots(figsize=(11, 6))
        sns.barplot(
            data=per_question,
            x="config",
            y="best_iteration",
            hue="config",
            order=order,
            hue_order=order,
            palette=palette,
            errorbar="sd",
            legend=False,
            ax=axis,
        )
        axis.set(title="Iteration of internally best retained state", xlabel="", ylabel="Iteration")
        axis.tick_params(axis="x", rotation=20)
        figure.tight_layout()
        figure.savefig(output / "global_best_iteration.png", dpi=200, bbox_inches="tight")
        plt.close(figure)


# ---------------------------------------------------------------------------
# Model-pair robustness check
# ---------------------------------------------------------------------------


ROBUSTNESS_CONFIGS: List[Tuple[str, str, str]] = [
    ("Main Cross Model", "qwen2.5:7b", "mistral-nemo:12b"),
    ("Same Model", "qwen2.5:7b", "qwen2.5:7b"),
    ("Lightweight", "llama3.2:3b", "qwen2.5:7b"),
]


def run_robustness_check(
    question: str,
    output_folder: str | Path = "Robustness_Results",
    n_runs: int = 1,
    *,
    question_index: int = 1,
    domain: Optional[str] = None,
    max_iterations: int = MAX_ITERATIONS,
) -> pd.DataFrame:
    """Compare model pairs and judge every answer with the same independent model."""
    global RESPONDER_MODEL, EVALUATOR_MODEL
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    original_responder, original_evaluator = RESPONDER_MODEL, EVALUATOR_MODEL
    rows: List[Dict[str, Any]] = []
    output_records: List[Dict[str, Any]] = []

    if any(
        BLIND_EVAL_MODEL in {responder, evaluator}
        for _, responder, evaluator in ROBUSTNESS_CONFIGS
    ):
        raise RuntimeError(
            "BLIND_EVAL_MODEL collides with a robustness responder/evaluator; "
            "choose an independent judge before comparing model pairs"
        )

    try:
        for run_id in range(1, int(n_runs) + 1):
            pair_results: List[Dict[str, Any]] = []
            for pair_index, (name, responder, evaluator) in enumerate(
                ROBUSTNESS_CONFIGS, start=1
            ):
                RESPONDER_MODEL, EVALUATOR_MODEL = responder, evaluator
                check_ollama_model_available(responder)
                check_ollama_model_available(evaluator)
                start_seed_block(
                    OLLAMA_SEED
                    + 500_000
                    + 10_000 * int(question_index)
                    + 100 * pair_index
                    + run_id
                )
                final_answer, history, candidate_log, cost_log = run_adaptive_pipeline(
                    question, max_iterations=max_iterations
                )
                pair_results.append(
                    {
                        "config": name,
                        "responder": responder,
                        "evaluator": evaluator,
                        "final_answer": final_answer,
                        "history": history,
                        "candidate_log": candidate_log,
                        "cost_log": cost_log,
                    }
                )

            comparison_seed = (
                OLLAMA_SEED + 700_000 + 1000 * int(question_index) + int(run_id)
            )
            measurement_answers: Dict[str, str] = {}
            for result in pair_results:
                measurement_answers[f"{result['config']}::initial"] = result["history"][0][
                    "answer"
                ]
                measurement_answers[f"{result['config']}::final"] = result["final_answer"]
            measured = blind_measurement_batch(
                question,
                measurement_answers,
                comparison_seed=comparison_seed,
                max_rounds=3,
            )
            for result in pair_results:
                initial = measured[f"{result['config']}::initial"]
                final = measured[f"{result['config']}::final"]
                best_internal = max(
                    result["history"], key=lambda entry: float(entry["overall_score"])
                )
                row = {
                    "question_index": question_index,
                    "run_id": run_id,
                    "domain": domain,
                    "question": question,
                    "config": result["config"],
                    "model_pair": f"{result['responder']} -> {result['evaluator']}",
                    "responder": result["responder"],
                    "evaluator": result["evaluator"],
                    "blind_judge": BLIND_EVAL_MODEL,
                    "blind_initial_score": float(initial["score"]),
                    "blind_final_score": float(final["score"]),
                    "blind_score_gain": float(final["score"] - initial["score"]),
                    "comparison_seed_requested": comparison_seed,
                    "comparison_seed_effective": final["comparison_seed_effective"],
                    "measurement_round": final["measurement_round"],
                    "internal_initial_score": float(result["history"][0]["overall_score"]),
                    "internal_final_score": float(best_internal["overall_score"]),
                    "best_iteration": int(best_internal["iteration"]),
                    "refinement_attempts": result["cost_log"]["refinement_attempts"],
                    "evaluated_versions": result["cost_log"]["evaluated_versions"],
                    "accepted_revisions": result["cost_log"]["accepted_revisions"],
                    "operational_tokens": result["cost_log"]["total_tokens"],
                    "stopping_reason": result["cost_log"]["stopping_reason"],
                }
                rows.append(row)
                output_records.append(
                    {
                        **row,
                        "initial_answer": result["history"][0]["answer"],
                        "final_answer": result["final_answer"],
                        "blind_initial": _blind_fields(initial),
                        "blind_final": _blind_fields(final),
                        "history": result["history"],
                        "candidate_log": result["candidate_log"],
                    }
                )
    finally:
        RESPONDER_MODEL, EVALUATOR_MODEL = original_responder, original_evaluator

    frame = pd.DataFrame(rows)
    atomic_write_dataframe(output / "robustness_results.csv", frame)
    write_jsonl_atomic(output / "robustness_outputs.jsonl", output_records)
    return frame


# ---------------------------------------------------------------------------
# Built-in question sets and campaign runner
# ---------------------------------------------------------------------------


DEFAULT_QUESTION_SPECS: List[Dict[str, str]] = [
    {
        "domain": "AI / Machine Learning",
        "question": "Explain how generative adversarial networks work and describe the main strategies used to mitigate mode collapse during training.",
    },
    {
        "domain": "AI / Machine Learning",
        "question": "Explain the transformer architecture and self-attention. Analyze why transformers largely replaced recurrent neural networks for sequence modelling, including the specific RNN limitations that attention addresses.",
    },
    {
        "domain": "AI / Machine Learning",
        "question": "Describe reinforcement learning from human feedback and its role in aligning large language models. Evaluate reward hacking, sycophancy and the limitations of current alignment approaches.",
    },
    {
        "domain": "Cybersecurity / Cryptography",
        "question": "Explain Shor's quantum factoring algorithm and analyze its implications for RSA encryption and post-quantum cryptography.",
    },
    {
        "domain": "Cybersecurity / Cryptography",
        "question": "Analyze modern software supply-chain attack vectors using SolarWinds and Log4Shell as case studies, and evaluate technical and organisational mitigations.",
    },
    {
        "domain": "Bioethics / Medicine",
        "question": "Explain CRISPR-Cas9, including guide RNA and Cas9 nuclease, and evaluate the strongest ethical arguments supporting and opposing human germline editing.",
    },
    {
        "domain": "Bioethics / Medicine",
        "question": "Describe how mRNA vaccines trigger immunity and evaluate scientific evidence about long-term safety and efficacy in immunocompromised populations.",
    },
    {
        "domain": "Bioethics / Medicine",
        "question": "Discuss ethical and regulatory challenges of randomized clinical trials in low-income countries, including consent, standard of care and post-trial access under Helsinki and CIOMS frameworks.",
    },
    {
        "domain": "Law / Governance",
        "question": "Analyze ethical and legal risks posed by lethal autonomous weapon systems under international humanitarian law, including distinction, proportionality and accountability gaps.",
    },
    {
        "domain": "Law / Governance",
        "question": "Analyze privity of contract and third-party rights in common law, how the UK Contracts (Rights of Third Parties) Act 1999 changed the framework, and its remaining limits.",
    },
    {
        "domain": "Law / Governance",
        "question": "Analyze the GDPR right to be forgotten and its tension with expression and public-interest information, including how European courts balance the rights.",
    },
    {
        "domain": "Climate / Environment",
        "question": "Discuss governance challenges of solar radiation management, including unilateral deployment, termination shock and international coordination failures.",
    },
    {
        "domain": "Climate / Environment",
        "question": "Compare carbon taxes and cap-and-trade, evaluating empirical emissions effects, distributional consequences and political-economy obstacles.",
    },
    {
        "domain": "Economics / Geopolitics",
        "question": "Explain how central-bank rates affect inflation, unemployment and exchange rates, and evaluate quantitative easing after 2008 and COVID-19.",
    },
    {
        "domain": "Economics / Geopolitics",
        "question": "Analyze strategic and economic implications of semiconductor supply-chain concentration in Taiwan and South Korea and evaluate US and EU reshoring policies.",
    },
    {
        "domain": "Philosophy / Ethics",
        "question": "Examine arguments for and against moral realism and how the debate affects moral reasoning in applied contexts such as AI alignment.",
    },
    {
        "domain": "Philosophy / Ethics",
        "question": "Analyze the ethics of pharmacological cognitive enhancement in academic and professional contexts, focusing on fairness, autonomy and treatment versus enhancement.",
    },
    {
        "domain": "Theoretical CS / Software Engineering",
        "question": "Explain P versus NP, implications for cryptography and algorithm design, evidence for P not equal to NP, and the relativization, natural-proofs and algebrization barriers.",
    },
    {
        "domain": "Theoretical CS / Software Engineering",
        "question": "Explain the CAP theorem and how Amazon DynamoDB and Google Spanner navigate consistency, availability and partition tolerance in practice.",
    },
    {
        "domain": "Theoretical CS / Software Engineering",
        "question": "Compare model checking and theorem proving, discuss scalability constraints, and evaluate where formal verification provides the strongest safety guarantees.",
    },
]


BENCHMARK_QUESTION_SPECS: List[Dict[str, str]] = [
    {
        "domain": "Stopping benchmark / SC1",
        "question": "State the central limit theorem with its conditions, the Berry-Esseen bound, a numerical Uniform(0,1) example for n=30, and one inferential application.",
    },
    {
        "domain": "Stopping benchmark / SC2",
        "question": "Rewrite in no more than 20 words, with no explanation: The manager told the employees that the project meeting was cancelled because of scheduling conflicts. Make the canceller and reason unambiguous.",
    },
    {
        "domain": "Stopping benchmark / SC3",
        "question": "Explain each SOLID principle with a definition, a short violating Python example and a corrected example, using consistent sections.",
    },
    {
        "domain": "Stopping benchmark / SC4",
        "question": "Write a 200-250 word editorial for tuition-free public universities with exactly three evidence-backed arguments, one rebuttal and a call to action.",
    },
    {
        "domain": "Stopping benchmark / SC5",
        "question": "Critically assess the claim that large language models will reduce skilled employment by 40% within a decade across economics, cognitive science, organizational behavior and political philosophy, with empirical evidence and explicit uncertainty.",
    },
]


def _normalize_question_specs(values: Sequence[Any]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for index, value in enumerate(values, start=1):
        if isinstance(value, str):
            specs.append({"domain": "Unspecified", "question": value})
        elif isinstance(value, Mapping) and value.get("question"):
            record = dict(value)
            record["domain"] = str(value.get("domain", "Unspecified"))
            record["question"] = str(value["question"])
            record["split"] = str(value.get("split", "confirmatory"))
            specs.append(record)
        else:
            raise ValueError(f"invalid question specification at position {index}")
    return specs


def load_question_specs(path: str | Path) -> List[Dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, list):
        raise ValueError("questions JSON must be a list of strings or objects")
    return _normalize_question_specs(payload)


def _read_json_records(path: str | Path) -> List[Mapping[str, Any]]:
    """Read either a JSON list or a JSONL file without guessing from its suffix."""
    source = Path(path)
    text = source.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"benchmark file is empty: {source}")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        records: List[Mapping[str, Any]] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"invalid JSONL at {source}:{line_number}: {exc}"
                ) from exc
            if not isinstance(item, Mapping):
                raise ValueError(
                    f"benchmark item at {source}:{line_number} is not an object"
                )
            records.append(item)
        return records
    if isinstance(payload, Mapping):
        return [payload]
    if not isinstance(payload, list) or not all(
        isinstance(item, Mapping) for item in payload
    ):
        raise ValueError("benchmark JSON must be a list of objects")
    return list(payload)


def download_public_benchmark(
    benchmark_name: str,
    cache_dir: str | Path = "benchmark_cache",
    *,
    source_url: Optional[str] = None,
    force: bool = False,
) -> Path:
    """Download one official benchmark file and write a SHA-256 provenance record."""
    if benchmark_name not in PUBLIC_BENCHMARK_URLS:
        raise ValueError(
            f"unknown public benchmark {benchmark_name!r}; "
            f"choose from {sorted(PUBLIC_BENCHMARK_URLS)}"
        )
    folder = Path(cache_dir)
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / f"{benchmark_name}.jsonl"
    metadata_path = folder / f"{benchmark_name}.source.json"
    url = source_url or PUBLIC_BENCHMARK_URLS[benchmark_name]
    if destination.exists() and not force:
        return destination
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "cross-model-factorial-benchmark/5.0"},
    )
    last_error: Optional[Exception] = None
    payload: Optional[bytes] = None
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=45) as response:
                payload = response.read()
            if payload:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(float(attempt))
    if not payload:
        raise RuntimeError(
            f"failed to download {benchmark_name} from {url}: {last_error}"
        )
    try:
        decoded = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"benchmark download is not UTF-8: {url}") from exc
    atomic_write_text(destination, decoded)
    atomic_write_json(
        metadata_path,
        {
            "benchmark": benchmark_name,
            "source_url": url,
            "downloaded_at_utc": datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "bytes": len(payload),
        },
    )
    return destination


def _first_nonempty(record: Mapping[str, Any], names: Sequence[str]) -> Any:
    for name in names:
        value = record.get(name)
        if value not in (None, "", [], {}):
            return value
    return None


def load_public_benchmark(
    benchmark_name: str,
    *,
    benchmark_file: Optional[str | Path] = None,
    cache_dir: str | Path = "benchmark_cache",
    max_questions: Optional[int] = None,
    download_if_missing: bool = True,
) -> List[Dict[str, Any]]:
    """Load FLASK-Hard or the first turn of MT-Bench into the local protocol."""
    if benchmark_name not in PUBLIC_BENCHMARK_URLS:
        raise ValueError(
            f"unknown public benchmark {benchmark_name!r}; "
            f"choose from {sorted(PUBLIC_BENCHMARK_URLS)}"
        )
    source = Path(benchmark_file) if benchmark_file else Path(cache_dir) / (
        f"{benchmark_name}.jsonl"
    )
    if not source.exists():
        if benchmark_file or not download_if_missing:
            raise FileNotFoundError(source)
        source = download_public_benchmark(benchmark_name, cache_dir)
    source_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    records = _read_json_records(source)
    specs: List[Dict[str, Any]] = []
    for position, raw in enumerate(records, start=1):
        if benchmark_name == "mt_bench_first_turn":
            turns = raw.get("turns")
            if not isinstance(turns, list) or not turns or not str(turns[0]).strip():
                raise ValueError(f"MT-Bench item {position} has no first turn")
            question = str(turns[0]).strip()
            benchmark_id = raw.get("question_id", position)
            domain = str(raw.get("category", "Unspecified"))
            extra = {
                "source_turn": 1,
                "source_turn_count": len(turns),
                "reference": raw.get("reference", [None])[0]
                if isinstance(raw.get("reference"), list) and raw.get("reference")
                else raw.get("reference"),
            }
        else:
            question_value = _first_nonempty(
                raw,
                (
                    "question",
                    "instruction",
                    "prompt",
                    "query",
                    "input",
                    "text",
                    "turns",
                    "contents",
                ),
            )
            if isinstance(question_value, Mapping):
                question_value = _first_nonempty(
                    question_value, ("question", "instruction", "prompt", "text")
                )
            if isinstance(question_value, list) and question_value:
                question_value = question_value[0]
            if not isinstance(question_value, str) or not question_value.strip():
                raise ValueError(
                    f"FLASK-Hard item {position} has no supported question field"
                )
            question = question_value.strip()
            benchmark_id = _first_nonempty(
                raw, ("question_id", "id", "idx", "instance_id")
            ) or position
            domain = str(
                _first_nonempty(raw, ("domain", "category", "task"))
                or "Unspecified"
            )
            extra = {
                "difficulty": _first_nonempty(
                    raw, ("difficulty", "difficulty_level", "level")
                ),
                "skills": _first_nonempty(
                    raw,
                    ("skills", "skill_set", "skillset", "skill", "skillsets"),
                ),
            }
        specs.append(
            {
                "benchmark": benchmark_name,
                "benchmark_id": str(benchmark_id),
                "benchmark_source_file": str(source.resolve()),
                "benchmark_source_sha256": source_sha256,
                "benchmark_source_url": PUBLIC_BENCHMARK_URLS[benchmark_name],
                "benchmark_protocol": (
                    "prompt_set_transfer_with_fixed_blind_rubric;"
                    "not_the_official_benchmark_judge"
                ),
                "domain": domain,
                "question": question,
                "split": "public_benchmark",
                **extra,
            }
        )
    if max_questions is not None:
        if int(max_questions) < 1:
            raise ValueError("max_questions must be positive")
        specs = specs[: int(max_questions)]
    return specs


def run_campaign(
    question_specs: Sequence[Mapping[str, str] | str],
    output_root: str | Path = "Ablation_Results",
    *,
    n_runs: int = N_RUNS,
    max_iterations: int = MAX_ITERATIONS,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Run complete paired blocks, continue after failures, then analyze successful blocks."""
    specs = _normalize_question_specs(question_specs)
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    write_configuration_manifest(root, questions=specs)
    completed: List[pd.DataFrame] = []
    failures: List[Dict[str, Any]] = []
    for question_index, spec in enumerate(specs, start=1):
        for run_id in range(1, int(n_runs) + 1):
            folder = root / f"Q{question_index}" / f"run_{run_id}"
            try:
                _, _, frame = run_ablation_suite(
                    spec["question"],
                    folder,
                    question_index,
                    run_id,
                    domain=spec.get("domain"),
                    split=spec.get("split", "confirmatory"),
                    max_iterations=max_iterations,
                )
                completed.append(frame)
            except Exception as exc:
                failures.append(
                    {
                        "question_index": question_index,
                        "run_id": run_id,
                        "domain": spec.get("domain"),
                        "question": spec["question"],
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
                print(
                    f"[SKIPPED] Q{question_index} run {run_id}: "
                    f"{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
    failures_frame = pd.DataFrame(failures)
    atomic_write_dataframe(root / "failed_runs.csv", failures_frame)
    if not completed:
        return pd.DataFrame(), failures_frame
    global_frame = pd.concat(completed, ignore_index=True)
    atomic_write_dataframe(root / "global_ablation_results.csv", global_frame)
    mean_std = build_mean_std_summary(global_frame, root)
    atomic_write_dataframe(root / "best_count_table.csv", build_best_count_table(global_frame))
    atomic_write_dataframe(root / "efficiency_table.csv", build_efficiency_table(global_frame))
    build_domain_summary(global_frame, root)
    run_wilcoxon_tests(global_frame, root)
    run_measurement_penalty_sensitivity(global_frame, root)
    create_human_validation_template(global_frame, root)
    plot_global_ablation_results(global_frame, root)
    return mean_std, failures_frame


def _benchmark_metadata_from_spec(spec: Mapping[str, Any]) -> Dict[str, Any]:
    keys = (
        "benchmark",
        "benchmark_id",
        "benchmark_source_file",
        "benchmark_source_sha256",
        "benchmark_source_url",
        "benchmark_protocol",
        "source_turn",
        "source_turn_count",
        "difficulty",
        "skills",
        "reference",
    )
    metadata: Dict[str, Any] = {}
    for key in keys:
        if key not in spec:
            continue
        value = spec.get(key)
        metadata[key] = (
            json.dumps(value, ensure_ascii=False, sort_keys=True)
            if isinstance(value, (list, dict))
            else value
        )
    return metadata


def run_factorial_suite(
    question: str,
    output_folder: str | Path = "Factorial_Results",
    question_index: Optional[int] = None,
    run_id: int = 1,
    *,
    domain: Optional[str] = None,
    split: str = "confirmatory",
    max_iterations: int = MAX_ITERATIONS,
    cross_evaluator_model: Optional[str] = None,
    same_evaluator_model: Optional[str] = None,
    use_ensemble: bool = False,
    benchmark_metadata: Optional[Mapping[str, Any]] = None,
    require_prefix_match: bool = True,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], pd.DataFrame]:
    """Run the paired Cross/Same x Dynamic/Hard-Cap block plus Direct LLM."""
    configurations = build_factorial_configs(
        cross_evaluator_model=cross_evaluator_model,
        same_evaluator_model=same_evaluator_model,
        use_ensemble=use_ensemble,
    )
    return run_ablation_suite(
        question,
        output_folder,
        question_index,
        run_id,
        domain=domain,
        split=split,
        max_iterations=max_iterations,
        configurations=configurations,
        suite_label="factorial",
        benchmark_metadata=benchmark_metadata,
        require_prefix_match=require_prefix_match,
    )


def _factorial_pairs(per_question: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    wide = per_question.pivot(
        index="question_index", columns="config", values="final_score"
    )
    required = {
        "Cross Dynamic",
        "Same Dynamic",
        "Cross Hard-Cap",
        "Same Hard-Cap",
    }
    missing = sorted(required.difference(wide.columns))
    if missing:
        raise ValueError(f"factorial analysis is missing configurations: {missing}")
    return {
        "wide": wide,
        "complete": wide.dropna(subset=sorted(required)),
    }


def run_factorial_tests(
    global_df: pd.DataFrame,
    output_folder: str | Path = "Factorial_Results",
    *,
    bootstrap_resamples: int = 10_000,
    confirmatory_split: Optional[str] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Run four paired component contrasts and a difference-in-differences test."""
    analysis_df = global_df
    if (
        confirmatory_split is not None
        and "split" in global_df.columns
        and confirmatory_split in set(global_df["split"].dropna().astype(str))
    ):
        analysis_df = global_df[
            global_df["split"].astype(str) == confirmatory_split
        ].copy()
    per_question = _question_level_frame(analysis_df)
    wide = _factorial_pairs(per_question)["complete"]
    contrasts = [
        ("Cross Dynamic", "Same Dynamic", "cross_vs_same_under_dynamic"),
        ("Cross Hard-Cap", "Same Hard-Cap", "cross_vs_same_under_hard_cap"),
        ("Cross Dynamic", "Cross Hard-Cap", "dynamic_vs_hard_cap_under_cross"),
        ("Same Dynamic", "Same Hard-Cap", "dynamic_vs_hard_cap_under_same"),
    ]
    rows: List[Dict[str, Any]] = []
    pvalues: List[Optional[float]] = []
    for index, (config_a, config_b, label) in enumerate(contrasts, start=1):
        pairs = wide[[config_a, config_b]].dropna()
        score_a = pairs[config_a]
        score_b = pairs[config_b]
        differences = score_a.to_numpy(dtype=float) - score_b.to_numpy(dtype=float)
        statistic: Optional[float] = None
        p_value: Optional[float] = None
        if len(pairs) >= 3:
            if np.allclose(differences, 0.0):
                statistic, p_value = 0.0, 1.0
            else:
                statistic_raw, p_raw = stats.wilcoxon(
                    score_a, score_b, zero_method="wilcox", alternative="two-sided"
                )
                statistic, p_value = float(statistic_raw), float(p_raw)
        row: Dict[str, Any] = {
            "comparison": label,
            "config_a": config_a,
            "config_b": config_b,
            "alternative": "two-sided",
            "role": "primary_pre_specified",
            "statistical_unit": "question_mean_across_runs",
            "n_pairs": len(pairs),
            "mean_a": float(score_a.mean()) if len(pairs) else None,
            "mean_b": float(score_b.mean()) if len(pairs) else None,
            "mean_difference_a_minus_b": float(differences.mean())
            if len(pairs)
            else None,
            "wilcoxon_stat": statistic,
            "p_value": p_value,
            "note": None if len(pairs) >= 3 else "n < 3; inferential test not run",
        }
        if len(pairs) >= 2:
            row.update(
                _paired_effect_sizes(
                    score_a,
                    score_b,
                    bootstrap_resamples=bootstrap_resamples,
                    seed=OLLAMA_SEED + 101 * index,
                )
            )
        rows.append(row)
        pvalues.append(p_value)
    adjusted = _holm_bonferroni(pvalues)
    for row, holm_value in zip(rows, adjusted):
        row["holm_p_value"] = holm_value
        row["significant_holm_p05"] = (
            holm_value < 0.05 if holm_value is not None else None
        )
    tests = pd.DataFrame(rows)

    interaction = (
        (wide["Cross Dynamic"] - wide["Same Dynamic"])
        - (wide["Cross Hard-Cap"] - wide["Same Hard-Cap"])
    ).dropna()
    interaction_stat: Optional[float] = None
    interaction_p: Optional[float] = None
    if len(interaction) >= 3:
        if np.allclose(interaction.to_numpy(dtype=float), 0.0):
            interaction_stat, interaction_p = 0.0, 1.0
        else:
            statistic_raw, p_raw = stats.wilcoxon(
                interaction.to_numpy(dtype=float),
                zero_method="wilcox",
                alternative="two-sided",
            )
            interaction_stat, interaction_p = float(statistic_raw), float(p_raw)
    interaction_effect = _paired_effect_sizes(
        pd.Series(interaction.to_numpy(dtype=float)),
        pd.Series(np.zeros(len(interaction))),
        bootstrap_resamples=bootstrap_resamples,
        seed=OLLAMA_SEED + 909,
    ) if len(interaction) >= 2 else {}
    interaction_table = pd.DataFrame(
        [
            {
                "estimand": (
                    "(Cross Dynamic - Same Dynamic) - "
                    "(Cross Hard-Cap - Same Hard-Cap)"
                ),
                "statistical_unit": "question_mean_across_runs",
                "n_questions": len(interaction),
                "mean_interaction": float(interaction.mean())
                if len(interaction)
                else None,
                "wilcoxon_stat": interaction_stat,
                "p_value_two_sided": interaction_p,
                "note": (
                    None
                    if len(interaction) >= 3
                    else "n < 3; inferential test not run"
                ),
                **interaction_effect,
            }
        ]
    )

    cost_rows: List[Dict[str, Any]] = []
    cost_question = _question_level_frame(analysis_df)
    for evaluator_mode, dynamic_name, hard_name in (
        ("cross_model", "Cross Dynamic", "Cross Hard-Cap"),
        ("same_model", "Same Dynamic", "Same Hard-Cap"),
    ):
        left = cost_question[cost_question["config"] == dynamic_name][
            ["question_index", "operational_tokens", "refinement_attempts"]
        ].rename(
            columns={
                "operational_tokens": "dynamic_tokens",
                "refinement_attempts": "dynamic_attempts",
            }
        )
        right = cost_question[cost_question["config"] == hard_name][
            ["question_index", "operational_tokens", "refinement_attempts"]
        ].rename(
            columns={
                "operational_tokens": "hard_cap_tokens",
                "refinement_attempts": "hard_cap_attempts",
            }
        )
        paired = left.merge(right, on="question_index", how="inner").dropna()
        token_saving = paired["hard_cap_tokens"] - paired["dynamic_tokens"]
        relative = token_saving / paired["hard_cap_tokens"].replace(0, np.nan)
        cost_rows.append(
            {
                "evaluator_mode": evaluator_mode,
                "n_pairs": len(paired),
                "mean_dynamic_tokens": float(paired["dynamic_tokens"].mean())
                if len(paired)
                else None,
                "mean_hard_cap_tokens": float(paired["hard_cap_tokens"].mean())
                if len(paired)
                else None,
                "mean_tokens_saved_by_dynamic": float(token_saving.mean())
                if len(paired)
                else None,
                "mean_relative_token_saving": float(relative.mean())
                if len(relative.dropna())
                else None,
                "mean_attempts_saved_by_dynamic": float(
                    (paired["hard_cap_attempts"] - paired["dynamic_attempts"]).mean()
                )
                if len(paired)
                else None,
            }
        )
    cost_table = pd.DataFrame(cost_rows)
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_dataframe(output / "factorial_statistical_tests.csv", tests)
    atomic_write_dataframe(output / "factorial_interaction.csv", interaction_table)
    atomic_write_dataframe(output / "factorial_cost_contrasts.csv", cost_table)
    return tests, interaction_table, cost_table


def plot_factorial_results(
    global_df: pd.DataFrame, output_folder: str | Path = "Factorial_Results"
) -> None:
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    per_question = _question_level_frame(global_df)
    order = [
        name
        for name in (
            "Direct LLM",
            "Cross Dynamic",
            "Same Dynamic",
            "Cross Hard-Cap",
            "Same Hard-Cap",
        )
        if name in set(per_question["config"])
    ]
    palette = dict(zip(order, sns.color_palette("colorblind", n_colors=len(order))))
    figure, axis = plt.subplots(figsize=(11, 6))
    sns.barplot(
        data=per_question,
        x="config",
        y="final_score",
        hue="config",
        order=order,
        hue_order=order,
        palette=palette,
        errorbar="sd",
        legend=False,
        ax=axis,
    )
    axis.set(
        title="Blind final quality in the evaluator-by-stopping factorial design",
        xlabel="",
        ylabel="Score [0,1]",
    )
    axis.tick_params(axis="x", rotation=18)
    axis.set_ylim(0, 1)
    figure.tight_layout()
    figure.savefig(output / "factorial_final_quality.png", dpi=200, bbox_inches="tight")
    plt.close(figure)

    aggregate = per_question.groupby("config", as_index=False).agg(
        final_score=("final_score", "mean"),
        operational_tokens=("operational_tokens", "mean"),
    )
    figure, axis = plt.subplots(figsize=(9, 6))
    for _, record in aggregate.iterrows():
        axis.scatter(
            record["operational_tokens"],
            record["final_score"],
            s=100,
            color=palette.get(record["config"]),
        )
        axis.annotate(
            record["config"],
            (record["operational_tokens"], record["final_score"]),
            xytext=(6, 5),
            textcoords="offset points",
        )
    axis.set(
        title="Factorial quality-cost trade-off",
        xlabel="Mean operational tokens",
        ylabel="Mean blind final score",
    )
    figure.tight_layout()
    figure.savefig(output / "factorial_quality_cost.png", dpi=200, bbox_inches="tight")
    plt.close(figure)


def build_public_benchmark_summaries(
    global_df: pd.DataFrame, output_folder: str | Path = "Factorial_Results"
) -> Dict[str, pd.DataFrame]:
    """Summarize fixed-rubric outcomes by public benchmark metadata."""
    if "benchmark" not in global_df.columns:
        return {}
    output = Path(output_folder)
    output.mkdir(parents=True, exist_ok=True)
    metadata_columns = [
        column
        for column in ("benchmark", "domain", "difficulty", "skills")
        if column in global_df.columns
    ]
    question_frame = (
        global_df.groupby(["question_index", "config"], as_index=False, dropna=False)
        .agg(
            final_score=("final_score", "mean"),
            **{
                column: (column, "first")
                for column in metadata_columns
            },
        )
    )
    outputs: Dict[str, pd.DataFrame] = {}
    benchmark_summary = (
        question_frame.groupby(["benchmark", "config"], as_index=False, dropna=False)
        .agg(
            final_score_mean=("final_score", "mean"),
            final_score_std=("final_score", "std"),
            n_questions=("question_index", "nunique"),
        )
    )
    benchmark_summary["measurement_protocol"] = (
        "fixed_blind_rubric_not_official_benchmark_judge"
    )
    atomic_write_dataframe(output / "public_benchmark_summary.csv", benchmark_summary)
    outputs["benchmark"] = benchmark_summary
    if "difficulty" in question_frame.columns and question_frame["difficulty"].notna().any():
        difficulty_summary = (
            question_frame.dropna(subset=["difficulty"])
            .groupby(["benchmark", "difficulty", "config"], as_index=False, dropna=False)
            .agg(
                final_score_mean=("final_score", "mean"),
                final_score_std=("final_score", "std"),
                n_questions=("question_index", "nunique"),
            )
        )
        atomic_write_dataframe(
            output / "public_benchmark_difficulty_summary.csv", difficulty_summary
        )
        outputs["difficulty"] = difficulty_summary
    if "skills" in question_frame.columns and question_frame["skills"].notna().any():
        skill_rows: List[Dict[str, Any]] = []
        for _, record in question_frame.dropna(subset=["skills"]).iterrows():
            raw_skills = record["skills"]
            if isinstance(raw_skills, str):
                try:
                    parsed_skills = json.loads(raw_skills)
                except json.JSONDecodeError:
                    parsed_skills = [raw_skills]
            elif isinstance(raw_skills, list):
                parsed_skills = raw_skills
            else:
                parsed_skills = [raw_skills]
            if not isinstance(parsed_skills, list):
                parsed_skills = [parsed_skills]
            for skill in parsed_skills:
                skill_rows.append(
                    {
                        "question_index": record["question_index"],
                        "benchmark": record["benchmark"],
                        "skill": str(skill),
                        "config": record["config"],
                        "final_score": record["final_score"],
                    }
                )
        if skill_rows:
            skill_frame = pd.DataFrame(skill_rows)
            skill_summary = (
                skill_frame.groupby(
                    ["benchmark", "skill", "config"], as_index=False, dropna=False
                )
                .agg(
                    final_score_mean=("final_score", "mean"),
                    final_score_std=("final_score", "std"),
                    n_questions=("question_index", "nunique"),
                )
            )
            atomic_write_dataframe(
                output / "public_benchmark_skill_summary.csv", skill_summary
            )
            outputs["skill"] = skill_summary
    return outputs


def run_factorial_campaign(
    question_specs: Sequence[Mapping[str, Any] | str],
    output_root: str | Path = "Factorial_Results",
    *,
    n_runs: int = N_RUNS,
    max_iterations: int = MAX_ITERATIONS,
    cross_evaluator_model: Optional[str] = None,
    same_evaluator_model: Optional[str] = None,
    use_ensemble: bool = False,
    require_prefix_match: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Run all complete factorial blocks and analyze only successful blocks."""
    specs = _normalize_question_specs(question_specs)
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    cross_model = cross_evaluator_model or CROSS_EVALUATOR_MODEL
    same_model = same_evaluator_model or SAME_EVALUATOR_MODEL
    write_configuration_manifest(
        root,
        questions=specs,
        extra={
            "suite": "factorial_cross_same_by_dynamic_hard_cap",
            "cross_evaluator_model": cross_model,
            "same_evaluator_model": same_model,
            "factorial_use_ensemble": bool(use_ensemble),
            "require_prefix_match": bool(require_prefix_match),
            "factorial_configurations": build_factorial_configs(
                cross_evaluator_model=cross_model,
                same_evaluator_model=same_model,
                use_ensemble=use_ensemble,
            ),
        },
    )
    completed: List[pd.DataFrame] = []
    failures: List[Dict[str, Any]] = []
    for question_index, spec in enumerate(specs, start=1):
        for run_id in range(1, int(n_runs) + 1):
            folder = root / f"Q{question_index}" / f"run_{run_id}"
            try:
                _, _, frame = run_factorial_suite(
                    spec["question"],
                    folder,
                    question_index,
                    run_id,
                    domain=spec.get("domain"),
                    split=str(spec.get("split", "confirmatory")),
                    max_iterations=max_iterations,
                    cross_evaluator_model=cross_model,
                    same_evaluator_model=same_model,
                    use_ensemble=use_ensemble,
                    benchmark_metadata=_benchmark_metadata_from_spec(spec),
                    require_prefix_match=require_prefix_match,
                )
                completed.append(frame)
            except Exception as exc:
                failures.append(
                    {
                        "question_index": question_index,
                        "run_id": run_id,
                        "domain": spec.get("domain"),
                        "benchmark": spec.get("benchmark"),
                        "benchmark_id": spec.get("benchmark_id"),
                        "question": spec["question"],
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )
                print(
                    f"[SKIPPED] factorial Q{question_index} run {run_id}: "
                    f"{type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
    failures_frame = pd.DataFrame(failures)
    atomic_write_dataframe(root / "failed_runs.csv", failures_frame)
    if not completed:
        return pd.DataFrame(), failures_frame
    global_frame = pd.concat(completed, ignore_index=True)
    atomic_write_dataframe(root / "global_factorial_results.csv", global_frame)
    mean_std = build_mean_std_summary(global_frame, root)
    atomic_write_dataframe(
        root / "factorial_best_count_table.csv", build_best_count_table(global_frame)
    )
    atomic_write_dataframe(
        root / "factorial_efficiency_table.csv", build_efficiency_table(global_frame)
    )
    build_domain_summary(global_frame, root)
    run_factorial_tests(global_frame, root)
    run_measurement_penalty_sensitivity(global_frame, root)
    build_public_benchmark_summaries(global_frame, root)
    create_human_validation_template(global_frame, root)
    plot_factorial_results(global_frame, root)
    iterative = global_frame[global_frame["config"] != "Direct LLM"].copy()
    prefix_summary = (
        iterative.groupby("evaluator_mode", as_index=False)
        .agg(
            n_rows=("prefix_match", "size"),
            matched_prefix_rows=("prefix_match", "sum"),
            all_prefixes_match=("prefix_match", "all"),
        )
    )
    atomic_write_dataframe(root / "factorial_prefix_audit.csv", prefix_summary)
    return mean_std, failures_frame


def run_stopping_condition_benchmark(
    target_sc: Optional[str] = None,
    output_root: str | Path = "Stopping_Benchmark_Results",
) -> Dict[str, Dict[str, Any]]:
    specs = BENCHMARK_QUESTION_SPECS
    if target_sc:
        match = re.search(r"SC([1-5])", target_sc.upper())
        if not match:
            raise ValueError("target_sc must contain SC1, SC2, SC3, SC4 or SC5")
        specs = [BENCHMARK_QUESTION_SPECS[int(match.group(1)) - 1]]
    results: Dict[str, Dict[str, Any]] = {}
    for index, spec in enumerate(specs, start=1):
        start_seed_block(OLLAMA_SEED + 900_000 + index)
        answer, history, candidates, cost = run_adaptive_pipeline(spec["question"])
        label = spec["domain"].split("/")[-1].strip()
        results[label] = {
            "question": spec["question"],
            "final_answer": answer,
            "history": history,
            "candidate_log": candidates,
            "cost_log": cost,
        }
    output = Path(output_root)
    output.mkdir(parents=True, exist_ok=True)
    write_jsonl_atomic(
        output / "stopping_benchmark.jsonl",
        ({"label": label, **record} for label, record in results.items()),
    )
    return results


def run_advanced_examples() -> Tuple[Dict[str, Any], str]:
    """Compatibility wrapper: standalone trajectories on the first ten built-ins."""
    folder = "Advanced_Pipeline_Results"
    results: Dict[str, Any] = {}
    for index, spec in enumerate(DEFAULT_QUESTION_SPECS[:10], start=1):
        start_seed_block(OLLAMA_SEED + 800_000 + index)
        answer, history, candidates, cost = run_adaptive_pipeline(spec["question"])
        results[spec["question"]] = {
            "final_answer": answer,
            "history": history,
            "candidate_log": candidates,
            "cost": cost,
            "index": index,
        }
    output = Path(folder)
    output.mkdir(parents=True, exist_ok=True)
    write_jsonl_atomic(
        output / "advanced_results.jsonl",
        ({"question": question, **record} for question, record in results.items()),
    )
    return results, folder


# ---------------------------------------------------------------------------
# Command line interface
# ---------------------------------------------------------------------------


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=[
            "pilot",
            "full",
            "factorial-pilot",
            "factorial",
            "robustness",
            "benchmark",
        ],
        default="pilot",
        help=(
            "pilot is the safe legacy default; factorial-pilot validates the new "
            "2 x 2 design before a full factorial campaign"
        ),
    )
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--questions-json", default=None)
    parser.add_argument("--max-questions", type=int, default=None)
    parser.add_argument("--n-runs", type=int, default=None)
    parser.add_argument("--max-iterations", type=int, default=None)
    parser.add_argument("--responder-model", default=None)
    parser.add_argument("--evaluator-model", default=None)
    parser.add_argument("--blind-eval-model", default=None)
    parser.add_argument("--cross-evaluator-model", default=None)
    parser.add_argument("--same-evaluator-model", default=None)
    parser.add_argument(
        "--public-benchmark",
        choices=sorted(PUBLIC_BENCHMARK_URLS),
        default=None,
        help="load FLASK-Hard or MT-Bench first-turn questions",
    )
    parser.add_argument(
        "--benchmark-file",
        default=None,
        help="optional local JSON/JSONL file; otherwise the official file is cached",
    )
    parser.add_argument("--benchmark-cache-dir", default="benchmark_cache")
    parser.add_argument(
        "--factorial-use-ensemble",
        action="store_true",
        help="use the 3-call loop evaluator ensemble in all four factorial cells",
    )
    parser.add_argument(
        "--allow-prefix-divergence",
        action="store_true",
        help="log rather than fail when matched dynamic/hard-cap prefixes diverge",
    )
    parser.add_argument("--skip-model-check", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    global RESPONDER_MODEL, EVALUATOR_MODEL, BLIND_EVAL_MODEL
    global CROSS_EVALUATOR_MODEL, SAME_EVALUATOR_MODEL
    arguments = build_argument_parser().parse_args(argv)
    if arguments.questions_json and arguments.public_benchmark:
        raise ValueError("use either --questions-json or --public-benchmark, not both")
    if arguments.benchmark_file and not arguments.public_benchmark:
        raise ValueError("--benchmark-file requires --public-benchmark")
    if arguments.responder_model:
        RESPONDER_MODEL = arguments.responder_model
    if arguments.evaluator_model:
        EVALUATOR_MODEL = arguments.evaluator_model
    if arguments.blind_eval_model:
        BLIND_EVAL_MODEL = arguments.blind_eval_model
    CROSS_EVALUATOR_MODEL = (
        arguments.cross_evaluator_model
        or arguments.evaluator_model
        or EVALUATOR_MODEL
    )
    SAME_EVALUATOR_MODEL = arguments.same_evaluator_model or RESPONDER_MODEL

    if not arguments.skip_model_check:
        models = {RESPONDER_MODEL, EVALUATOR_MODEL, BLIND_EVAL_MODEL}
        if arguments.mode in {"factorial", "factorial-pilot"}:
            models.update({CROSS_EVALUATOR_MODEL, SAME_EVALUATOR_MODEL})
        if arguments.mode == "robustness":
            models.update(model for _, responder, evaluator in ROBUSTNESS_CONFIGS for model in (responder, evaluator))
        for model_name in sorted(models):
            check_ollama_model_available(model_name)

    if arguments.mode == "benchmark":
        run_stopping_condition_benchmark(
            output_root=arguments.output_dir or "Stopping_Benchmark_Results"
        )
        return 0

    if arguments.public_benchmark:
        specs = load_public_benchmark(
            arguments.public_benchmark,
            benchmark_file=arguments.benchmark_file,
            cache_dir=arguments.benchmark_cache_dir,
            max_questions=arguments.max_questions,
        )
    elif arguments.questions_json:
        specs = load_question_specs(arguments.questions_json)
    else:
        specs = list(DEFAULT_QUESTION_SPECS)
    if arguments.mode == "robustness":
        maximum = arguments.max_questions or 3
        selected_indices = [0, 5, 13][:maximum]
        frames = []
        root = Path(arguments.output_dir or "Robustness_Results")
        for position, source_index in enumerate(selected_indices, start=1):
            spec = specs[source_index]
            frame = run_robustness_check(
                spec["question"],
                root / f"Q{position}",
                n_runs=arguments.n_runs or 3,
                question_index=position,
                domain=spec.get("domain"),
                max_iterations=arguments.max_iterations or MAX_ITERATIONS,
            )
            frames.append(frame)
        if frames:
            atomic_write_dataframe(root / "global_robustness_results.csv", pd.concat(frames, ignore_index=True))
        return 0

    if arguments.mode in {"factorial", "factorial-pilot"}:
        if arguments.mode == "factorial-pilot":
            maximum = arguments.max_questions or min(2, len(specs))
            n_runs = arguments.n_runs or 1
            max_iterations = arguments.max_iterations or min(3, MAX_ITERATIONS)
            output = arguments.output_dir or "Factorial_Pilot_Results"
        else:
            maximum = arguments.max_questions or len(specs)
            n_runs = arguments.n_runs or N_RUNS
            max_iterations = arguments.max_iterations or MAX_ITERATIONS
            output = arguments.output_dir or "Factorial_Results"
        run_factorial_campaign(
            specs[:maximum],
            output,
            n_runs=n_runs,
            max_iterations=max_iterations,
            cross_evaluator_model=CROSS_EVALUATOR_MODEL,
            same_evaluator_model=SAME_EVALUATOR_MODEL,
            use_ensemble=arguments.factorial_use_ensemble,
            require_prefix_match=not arguments.allow_prefix_divergence,
        )
        return 0

    if arguments.mode == "pilot":
        max_questions = arguments.max_questions or 2
        n_runs = arguments.n_runs or 1
        max_iterations = arguments.max_iterations or min(3, MAX_ITERATIONS)
        output = arguments.output_dir or "Pilot_Results"
    else:
        max_questions = arguments.max_questions or len(specs)
        n_runs = arguments.n_runs or N_RUNS
        max_iterations = arguments.max_iterations or MAX_ITERATIONS
        output = arguments.output_dir or "Ablation_Results"
    run_campaign(
        specs[:max_questions],
        output,
        n_runs=n_runs,
        max_iterations=max_iterations,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
