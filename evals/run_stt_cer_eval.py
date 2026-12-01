#!/usr/bin/env python3
"""Before/after Korean STT CER, WER, CRR, and keyword evaluator using nlptutti."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import importlib.metadata
import inspect
import json
import os
import platform
import re
import statistics
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pronunciation_mapper import PronunciationMapper, __version__  # noqa: E402
from pronunciation_mapper.v2 import (  # noqa: E402
    AgenticPronunciationMapper,
    ProviderConfigurationError,
    ProviderUnavailableError,
    UnsupportedProviderError,
)


DEFAULT_DATASETS: dict[str, tuple[Path, Path]] = {
    "golden": (ROOT / "evals" / "cases.jsonl", ROOT / "evals" / "vocabulary.json"),
    "benchmark": (
        ROOT / "evals" / "stt_benchmark_cases.jsonl",
        ROOT / "evals" / "stt_benchmark_vocab.json",
    ),
}
VALID_DATASETS = ("golden", "benchmark", "all")
VALID_PROVIDERS = ("offline", "v1", "ollama", "mlx", "azure")
MAX_BATCH_SIZE = 256


class OfflineProvider:
    """Offline sentinel provider that forces V2 deterministic fallback."""

    name = "offline"
    model = "deterministic-fallback"

    async def decide(self, request: Any) -> Any:
        raise ProviderUnavailableError(
            "offline eval intentionally uses deterministic fallback"
        )


LIVE_PROVIDERS = frozenset({"ollama", "mlx", "azure"})
EXPECTED_PROVIDER_NAMES = {
    "azure": "azure-foundry",
    "ollama": "ollama",
    "mlx": "mlx",
}


def resolve_execution_mode(
    provider: str, *, provider_result_count: int | None = None
) -> str:
    """Map a CLI provider choice to its reproducible execution mode label.

    For live providers, if ``provider_result_count == 0`` (all unresolved spans
    fell back to local deterministic heuristics), report
    ``live-provider-fallback-only`` so unreachable endpoints are never presented
    as live model measurements.
    """
    if provider == "offline":
        return "offline-deterministic"
    if provider == "v1":
        return "v1-deterministic"
    if provider in LIVE_PROVIDERS:
        if provider_result_count is not None and provider_result_count == 0:
            return "live-provider-fallback-only"
        return "live-provider"
    raise ValueError(f"unsupported provider: {provider}")


def load_nlptutti(nlptutti_path: Path | str | None = None) -> Any:
    """Lazily import nlptutti, optionally prepending a local checkout path."""
    if nlptutti_path is not None:
        resolved = Path(nlptutti_path).expanduser().resolve()
        if not resolved.exists() or not resolved.is_dir():
            raise SystemExit(
                f"nlptutti checkout path does not exist or is not a directory: {resolved}"
            )
        path_str = str(resolved)
        if not sys.path or sys.path[0] != path_str:
            sys.path.insert(0, path_str)

    try:
        module = importlib.import_module("nlptutti")
    except ImportError as error:
        missing_name = getattr(error, "name", None)
        if missing_name and missing_name != "nlptutti":
            detail = (
                f"nlptutti could not be imported because its dependency "
                f"'{missing_name}' is not installed."
            )
        else:
            detail = "nlptutti (computing-Korean-STT-error-rates) is not installed."
        raise SystemExit(
            f"{detail}\n"
            "nlptutti is an optional evaluation dependency and is not required "
            "at runtime by pronunciation-mapper.\n"
            "Install it with:\n"
            "  python -m pip install nlptutti\n"
            "Or pass a local checkout (with its dependencies such as jiwer installed):\n"
            "  python evals/run_stt_cer_eval.py "
            "--nlptutti-path /path/to/computing-Korean-STT-error-rates"
        ) from error

    missing_attrs = [
        attr
        for attr in ("evaluate_corpus", "evaluate_keywords")
        if not callable(getattr(module, attr, None))
    ]
    if missing_attrs:
        raise SystemExit(
            "Loaded nlptutti module is missing required callables: "
            f"{', '.join(missing_attrs)}. "
            "Please upgrade nlptutti or point --nlptutti-path at a current "
            "computing-Korean-STT-error-rates checkout."
        )
    return module


def resolve_nlptutti_version(nlptutti_module: Any) -> str:
    """Best-effort version detection for installed, local-checkout, or fake nlptutti."""
    direct = getattr(nlptutti_module, "__version__", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    try:
        return importlib.metadata.version("nlptutti")
    except importlib.metadata.PackageNotFoundError:
        pass

    module_file = getattr(nlptutti_module, "__file__", None)
    if isinstance(module_file, str) and module_file:
        pyproject = Path(module_file).resolve().parents[1] / "pyproject.toml"
        if pyproject.is_file():
            text = pyproject.read_text(encoding="utf-8")
            try:
                import tomllib

                data = tomllib.loads(text)
                version = data.get("project", {}).get("version")
                if isinstance(version, str) and version.strip():
                    return version.strip()
            except Exception:
                match = re.search(
                    r'(?m)^version\s*=\s*["\']([^"\']+)["\']', text
                )
                if match:
                    return match.group(1).strip()

    return "unknown"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    """Load non-empty JSON lines from a dataset file."""
    cases: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"invalid JSONL at {path}:{line_number}") from error
            if not isinstance(item, dict):
                raise ValueError(
                    f"expected JSON object at {path}:{line_number}"
                )
            cases.append(item)
    return cases


def load_vocabulary(path: Path) -> dict[str, Any]:
    """Load a vocabulary JSON file containing terms and optional mappings."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("terms"), list):
        raise ValueError(f"vocabulary file must be a JSON object with 'terms': {path}")
    return data


def _dedupe_keywords(keywords: Sequence[str]) -> list[str]:
    """Deduplicate keywords using nlptutti's whitespace-insensitive identity."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in keywords:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        normalized = re.sub(r"\s+", "", cleaned)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(cleaned)
    return result


def derive_canonical_keywords(
    cases: Sequence[Mapping[str, Any]],
    vocabulary: Mapping[str, Any],
) -> list[str]:
    """Collect explicit case keywords, or derive canonical vocab terms in expected text."""
    explicit: list[str] = []
    has_explicit_field = False
    for case in cases:
        if "keywords" in case:
            has_explicit_field = True
            case_keywords = case.get("keywords") or []
            if isinstance(case_keywords, list):
                explicit.extend(case_keywords)

    deduped_explicit = _dedupe_keywords(explicit)
    if has_explicit_field and deduped_explicit:
        return deduped_explicit

    expected_sentences = [str(case["expected"]) for case in cases]
    terms = vocabulary.get("terms", [])
    derived = [
        term
        for term in terms
        if isinstance(term, str)
        and term.strip()
        and any(term in sentence for sentence in expected_sentences)
    ]
    return _dedupe_keywords(derived)


def percentile(values: Sequence[float], fraction: float) -> float:
    """Nearest-rank percentile matching evals/run_v2.py."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * fraction))
    return float(ordered[index])


def _empty_keyword_metrics() -> dict[str, Any]:
    return {
        "precision": 0.0,
        "recall": 0.0,
        "f1": 0.0,
        "preservation_rate": 0.0,
        "true_positives": 0,
        "false_positives": 0,
        "false_negatives": 0,
        "reference_count": 0,
        "hypothesis_count": 0,
        "per_keyword": {},
    }


def _evaluate_side(
    references: Sequence[str],
    hypotheses: Sequence[str],
    canonical_keywords: Sequence[str],
    *,
    nlptutti_module: Any,
    rm_punctuation: bool,
    unicode_normalization: str | None,
) -> dict[str, Any]:
    standard = nlptutti_module.evaluate_corpus(
        references,
        hypotheses,
        rm_punctuation=rm_punctuation,
        rate_mode="standard",
        unicode_normalization=unicode_normalization,
    )
    normalized = nlptutti_module.evaluate_corpus(
        references,
        hypotheses,
        rm_punctuation=rm_punctuation,
        rate_mode="normalized",
        unicode_normalization=unicode_normalization,
    )

    cer_std = standard["cer"]
    cer_norm = normalized["cer"]
    wer_std = standard["wer"]
    wer_norm = normalized["wer"]

    cer_std_micro = float(cer_std["micro"])
    crr = 1.0 - cer_std_micro

    if canonical_keywords:
        keyword_raw = nlptutti_module.evaluate_keywords(
            references,
            hypotheses,
            list(canonical_keywords),
            unicode_normalization=unicode_normalization,
        )
        summary = keyword_raw["summary"]
        keyword_metrics = {
            "precision": round(float(summary["precision"]), 6),
            "recall": round(float(summary["recall"]), 6),
            "f1": round(float(summary["f1"]), 6),
            "preservation_rate": round(float(summary["preservation_rate"]), 6),
            "true_positives": int(summary["true_positives"]),
            "false_positives": int(summary["false_positives"]),
            "false_negatives": int(summary["false_negatives"]),
            "reference_count": int(summary["reference_count"]),
            "hypothesis_count": int(summary["hypothesis_count"]),
            "per_keyword": keyword_raw.get("keywords", {}),
        }
    else:
        keyword_metrics = _empty_keyword_metrics()

    return {
        "utterances": int(standard["utterances"]),
        "cer": {
            "standard": {
                "micro": round(cer_std_micro, 6),
                "macro": round(float(cer_std["macro"]), 6),
                "hits": int(cer_std["hits"]),
                "substitutions": int(cer_std["substitutions"]),
                "deletions": int(cer_std["deletions"]),
                "insertions": int(cer_std["insertions"]),
            },
            "normalized": {
                "micro": round(float(cer_norm["micro"]), 6),
                "macro": round(float(cer_norm["macro"]), 6),
            },
        },
        "crr": round(crr, 6),
        "wer": {
            "standard": {
                "micro": round(float(wer_std["micro"]), 6),
                "macro": round(float(wer_std["macro"]), 6),
                "hits": int(wer_std["hits"]),
                "substitutions": int(wer_std["substitutions"]),
                "deletions": int(wer_std["deletions"]),
                "insertions": int(wer_std["insertions"]),
            },
            "normalized": {
                "micro": round(float(wer_norm["micro"]), 6),
                "macro": round(float(wer_norm["macro"]), 6),
            },
        },
        "perfect_sentences": int(standard["perfect_sentences"]),
        "sentence_error_rate": round(float(standard["sentence_error_rate"]), 6),
        "word_perfect_sentences": int(standard.get("word_perfect_sentences", 0)),
        "word_sentence_error_rate": round(
            float(standard.get("word_sentence_error_rate", 0.0)), 6
        ),
        "keywords": keyword_metrics,
    }


def _relative_reduction_pct(before: float, after: float) -> float:
    if before <= 0.0:
        return 0.0
    return round(((before - after) / before) * 100.0, 4)


def compute_stt_comparison(
    references: Sequence[str],
    raw_inputs: Sequence[str],
    rewritten_outputs: Sequence[str],
    canonical_keywords: Sequence[str],
    *,
    nlptutti_module: Any,
    rm_punctuation: bool = True,
    unicode_normalization: str | None = None,
) -> dict[str, Any]:
    """Compute before/after STT CER, WER, CRR, SER, keyword metrics, and deltas."""
    refs = list(references)
    raws = list(raw_inputs)
    outs = list(rewritten_outputs)
    if not refs:
        raise ValueError("references must not be empty")
    if not (len(refs) == len(raws) == len(outs)):
        raise ValueError(
            "references, raw_inputs, and rewritten_outputs must have equal length"
        )

    keywords = _dedupe_keywords(canonical_keywords)

    before = _evaluate_side(
        refs,
        raws,
        keywords,
        nlptutti_module=nlptutti_module,
        rm_punctuation=rm_punctuation,
        unicode_normalization=unicode_normalization,
    )
    after = _evaluate_side(
        refs,
        outs,
        keywords,
        nlptutti_module=nlptutti_module,
        rm_punctuation=rm_punctuation,
        unicode_normalization=unicode_normalization,
    )

    before_cer_std = before["cer"]["standard"]["micro"]
    after_cer_std = after["cer"]["standard"]["micro"]
    before_cer_norm = before["cer"]["normalized"]["micro"]
    after_cer_norm = after["cer"]["normalized"]["micro"]
    before_wer_std = before["wer"]["standard"]["micro"]
    after_wer_std = after["wer"]["standard"]["micro"]

    deltas = {
        "cer_standard_reduction_abs": round(before_cer_std - after_cer_std, 6),
        "cer_standard_reduction_rel_pct": _relative_reduction_pct(
            before_cer_std, after_cer_std
        ),
        "cer_normalized_reduction_abs": round(before_cer_norm - after_cer_norm, 6),
        "crr_gain_abs": round(after["crr"] - before["crr"], 6),
        "wer_standard_reduction_abs": round(before_wer_std - after_wer_std, 6),
        "wer_standard_reduction_rel_pct": _relative_reduction_pct(
            before_wer_std, after_wer_std
        ),
        "sentence_error_rate_reduction_abs": round(
            before["sentence_error_rate"] - after["sentence_error_rate"], 6
        ),
        "keyword_recall_gain_abs": round(
            after["keywords"]["recall"] - before["keywords"]["recall"], 6
        ),
        "keyword_f1_gain_abs": round(
            after["keywords"]["f1"] - before["keywords"]["f1"], 6
        ),
    }

    return {
        "before": before,
        "after": after,
        "deltas": deltas,
        "canonical_keywords": keywords,
    }


def _build_mapper(
    vocabulary: Mapping[str, Any],
    *,
    provider: str,
    preset: str | None = None,
    model: str | None = None,
    host: str | None = None,
) -> AgenticPronunciationMapper:
    terms = vocabulary["terms"]
    mappings = vocabulary.get("mappings", {})

    if provider == "offline":
        return AgenticPronunciationMapper(
            terms,
            custom_mappings=mappings,
            provider=OfflineProvider(),
            fallback_strategy="heuristic",
        )

    provider_options: dict[str, Any] = {}
    mapper_kwargs: dict[str, Any] = {}
    if model:
        provider_options["model"] = model
    if host:
        provider_options["endpoint" if provider == "azure" else "host"] = host
    if preset:
        init_params = inspect.signature(AgenticPronunciationMapper.__init__).parameters
        if "preset" in init_params:
            mapper_kwargs["preset"] = preset
        else:
            provider_options["preset"] = preset

    try:
        return AgenticPronunciationMapper(
            terms,
            custom_mappings=mappings,
            provider=provider,
            provider_options=provider_options or None,
            fallback_strategy="heuristic",
            **mapper_kwargs,
        )
    except (
        ProviderConfigurationError,
        UnsupportedProviderError,
        TypeError,
    ) as error:
        raise SystemExit(
            f"Provider configuration failed for provider={provider!r}"
            f"{f', preset={preset!r}' if preset else ''}: {error}"
        ) from error


async def execute_cases(
    cases: Sequence[Mapping[str, Any]],
    vocabulary: Mapping[str, Any],
    *,
    provider: str = "offline",
    preset: str | None = None,
    model: str | None = None,
    host: str | None = None,
    concurrency: int = 4,
) -> list[dict[str, Any]]:
    """Run all evaluation cases through V1 or V2 pronunciation-mapper."""
    rows: list[dict[str, Any]] = []

    if provider == "v1":
        v1_mapper = PronunciationMapper(
            vocabulary["terms"],
            custom_mappings=vocabulary.get("mappings", {}),
        )
        for case in cases:
            started = time.perf_counter()
            actual = v1_mapper.map_sentence(case["input"])
            latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
            rows.append(
                {
                    "id": case["id"],
                    "category": case.get("category", "default"),
                    "input": case["input"],
                    "expected": case["expected"],
                    "actual": actual,
                    "passed": actual == case["expected"],
                    "should_change": bool(case["should_change"]),
                    "keywords": list(case.get("keywords", [])),
                    "provider": "v1-deterministic",
                    "model": "heuristic-v1",
                    "fallback_used": False,
                    "latency_ms": latency_ms,
                    "diagnostics": [],
                    "reason_codes": [],
                }
            )
        return rows

    mapper = _build_mapper(
        vocabulary,
        provider=provider,
        preset=preset,
        model=model,
        host=host,
    )
    try:
        case_list = list(cases)
        results = []
        for offset in range(0, len(case_list), MAX_BATCH_SIZE):
            chunk = case_list[offset : offset + MAX_BATCH_SIZE]
            chunk_results = await mapper.rewrite_many(
                (case["input"] for case in chunk),
                max_concurrency=concurrency,
                max_batch_size=MAX_BATCH_SIZE,
            )
            results.extend(chunk_results)

        for case, result in zip(case_list, results, strict=True):
            rows.append(
                {
                    "id": case["id"],
                    "category": case.get("category", "default"),
                    "input": case["input"],
                    "expected": case["expected"],
                    "actual": result.rewritten_text,
                    "passed": result.rewritten_text == case["expected"],
                    "should_change": bool(case["should_change"]),
                    "keywords": list(case.get("keywords", [])),
                    "provider": result.provider,
                    "model": result.model,
                    "fallback_used": bool(result.fallback_used),
                    "latency_ms": float(result.latency_ms),
                    "diagnostics": list(result.diagnostics),
                    "reason_codes": [
                        f"{decision.action}:{decision.reason_code}"
                        for decision in result.decisions
                    ],
                }
            )
    finally:
        await mapper.aclose()

    return rows


def compute_mapper_stats(
    rows: Sequence[Mapping[str, Any]],
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Compute mapper-level exact accuracy, false-rewrite, fallback, and latency stats."""
    total = len(rows)
    passed_count = sum(1 for row in rows if row["passed"])
    rewrite_rows = [row for row in rows if row["should_change"]]
    preserve_rows = [row for row in rows if not row["should_change"]]
    false_rewrites = sum(
        1 for row in preserve_rows if row["actual"] != row["expected"]
    )
    fallback_count = sum(1 for row in rows if row["fallback_used"])
    expected_provider = EXPECTED_PROVIDER_NAMES.get(provider or "")
    provider_result_count = (
        sum(
            1
            for row in rows
            if not row["fallback_used"] and row.get("provider") == expected_provider
        )
        if expected_provider is not None
        else 0
    )
    latencies = [float(row["latency_ms"]) for row in rows]

    return {
        "case_count": total,
        "exact_accuracy": round(passed_count / total, 6) if total else 0.0,
        "rewrite_cases": len(rewrite_rows),
        "preserve_cases": len(preserve_rows),
        "false_rewrite_rate": (
            round(false_rewrites / len(preserve_rows), 6) if preserve_rows else 0.0
        ),
        "fallback_rate": round(fallback_count / total, 6) if total else 0.0,
        "provider_result_count": provider_result_count,
        "p50_latency_ms": round(statistics.median(latencies), 3) if latencies else 0.0,
        "p95_latency_ms": round(percentile(latencies, 0.95), 3),
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _portable_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return path.name


def _git_state() -> tuple[str | None, bool | None]:
    revision = os.getenv("EVAL_GIT_SHA") or os.getenv("GITHUB_SHA")
    try:
        if not revision:
            revision = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return revision or None, None
    return revision or None, dirty


def build_dataset_metadata(
    *,
    dataset_name: str,
    cases_path: Path,
    vocab_path: Path,
    provider: str,
    preset: str | None,
    rows: Sequence[Mapping[str, Any]],
    nlptutti_version: str,
    concurrency: int,
    provider_result_count: int | None = None,
) -> dict[str, Any]:
    """Build reproducible, credential-free metadata for a dataset evaluation."""
    git_sha, git_dirty = _git_state()
    expected_provider = EXPECTED_PROVIDER_NAMES.get(provider)
    if provider_result_count is None:
        provider_result_count = (
            sum(
                1
                for row in rows
                if not row.get("fallback_used")
                and row.get("provider") == expected_provider
            )
            if expected_provider is not None
            else 0
        )
    if provider in LIVE_PROVIDERS:
        models = sorted(
            {
                str(row["model"])
                for row in rows
                if row.get("model")
                and not row.get("fallback_used")
                and row.get("provider") == expected_provider
            }
        )
        attempted_models = sorted(
            {str(row["model"]) for row in rows if row.get("model")}
        )
    else:
        models = sorted({str(row["model"]) for row in rows if row.get("model")})
        attempted_models = models
    metadata: dict[str, Any] = {
        "dataset": dataset_name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "execution_mode": resolve_execution_mode(
            provider, provider_result_count=provider_result_count
        ),
        "provider": provider,
        "preset": preset,
        "models": models,
        "provider_result_count": provider_result_count,
        "nlptutti_version": nlptutti_version,
        "python_version": platform.python_version(),
        "package_version": __version__,
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "cases_path": _portable_path(cases_path),
        "vocab_path": _portable_path(vocab_path),
        "cases_sha256": _sha256(cases_path),
        "vocab_sha256": _sha256(vocab_path),
        "concurrency": concurrency,
    }
    if attempted_models != models:
        metadata["attempted_models"] = attempted_models
    return metadata


async def evaluate_dataset(
    *,
    dataset_name: str,
    cases_path: Path,
    vocab_path: Path,
    nlptutti_module: Any,
    provider: str = "offline",
    preset: str | None = None,
    model: str | None = None,
    host: str | None = None,
    concurrency: int = 4,
) -> dict[str, Any]:
    """Run end-to-end STT CER/WER/CRR/keyword evaluation on one dataset."""
    cases = load_jsonl(cases_path)
    vocabulary = load_vocabulary(vocab_path)
    rows = await execute_cases(
        cases,
        vocabulary,
        provider=provider,
        preset=preset,
        model=model,
        host=host,
        concurrency=concurrency,
    )
    canonical_keywords = derive_canonical_keywords(cases, vocabulary)
    comparison = compute_stt_comparison(
        [row["expected"] for row in rows],
        [row["input"] for row in rows],
        [row["actual"] for row in rows],
        canonical_keywords,
        nlptutti_module=nlptutti_module,
    )
    mapper_stats = compute_mapper_stats(rows, provider=provider)
    nlptutti_version = resolve_nlptutti_version(nlptutti_module)
    metadata = build_dataset_metadata(
        dataset_name=dataset_name,
        cases_path=cases_path,
        vocab_path=vocab_path,
        provider=provider,
        preset=preset,
        rows=rows,
        nlptutti_version=nlptutti_version,
        concurrency=concurrency,
        provider_result_count=mapper_stats["provider_result_count"],
    )
    return {
        "dataset": dataset_name,
        "metadata": metadata,
        "stt": comparison,
        "mapper_stats": mapper_stats,
        "cases": rows,
    }


def format_console_summary(report: Mapping[str, Any]) -> str:
    """Format a concise human-readable before/after comparison table."""
    lines: list[str] = []
    top_meta = report["metadata"]
    lines.append("=== Korean STT CER / WER / CRR / Keyword Evaluation ===")
    header_parts = [
        f"execution_mode={top_meta['execution_mode']}",
        f"provider={top_meta['provider']}",
        f"nlptutti={top_meta['nlptutti_version']}",
    ]
    if top_meta.get("preset"):
        header_parts.append(f"preset={top_meta['preset']}")
    if top_meta.get("models"):
        header_parts.append(f"models={','.join(top_meta['models'])}")
    lines.append(" | ".join(header_parts))

    for dataset_name, section in report["datasets"].items():
        stt = section["stt"]
        before = stt["before"]
        after = stt["after"]
        deltas = stt["deltas"]
        stats = section["mapper_stats"]

        lines.append("")
        lines.append(
            f"[Dataset: {dataset_name}] cases={stats['case_count']} "
            f"(rewrite={stats['rewrite_cases']}, preserve={stats['preserve_cases']}) | "
            f"keywords={len(stt['canonical_keywords'])}"
        )
        lines.append(
            f"{'Metric':<28} {'Before (ASR)':>14} {'After (Map)':>14} {'Delta':>18}"
        )
        lines.append("-" * 78)
        lines.append(
            f"{'CER (standard micro)':<28} "
            f"{before['cer']['standard']['micro']:>14.4f} "
            f"{after['cer']['standard']['micro']:>14.4f} "
            f"{-deltas['cer_standard_reduction_abs']:>+9.4f} "
            f"({-deltas['cer_standard_reduction_rel_pct']:+.1f}%)"
        )
        lines.append(
            f"{'CER (standard macro)':<28} "
            f"{before['cer']['standard']['macro']:>14.4f} "
            f"{after['cer']['standard']['macro']:>14.4f} "
            f"{after['cer']['standard']['macro'] - before['cer']['standard']['macro']:>+18.4f}"
        )
        lines.append(
            f"{'CER (normalized micro)':<28} "
            f"{before['cer']['normalized']['micro']:>14.4f} "
            f"{after['cer']['normalized']['micro']:>14.4f} "
            f"{-deltas['cer_normalized_reduction_abs']:>+18.4f}"
        )
        lines.append(
            f"{'CRR (1 - std micro CER)':<28} "
            f"{before['crr']:>14.4f} "
            f"{after['crr']:>14.4f} "
            f"{deltas['crr_gain_abs']:>+18.4f}"
        )
        lines.append(
            f"{'WER (standard micro)':<28} "
            f"{before['wer']['standard']['micro']:>14.4f} "
            f"{after['wer']['standard']['micro']:>14.4f} "
            f"{-deltas['wer_standard_reduction_abs']:>+9.4f} "
            f"({-deltas['wer_standard_reduction_rel_pct']:+.1f}%)"
        )
        lines.append(
            f"{'WER (standard macro)':<28} "
            f"{before['wer']['standard']['macro']:>14.4f} "
            f"{after['wer']['standard']['macro']:>14.4f} "
            f"{after['wer']['standard']['macro'] - before['wer']['standard']['macro']:>+18.4f}"
        )
        lines.append(
            f"{'WER (normalized micro)':<28} "
            f"{before['wer']['normalized']['micro']:>14.4f} "
            f"{after['wer']['normalized']['micro']:>14.4f} "
            f"{after['wer']['normalized']['micro'] - before['wer']['normalized']['micro']:>+18.4f}"
        )
        lines.append(
            f"{'Sentence Error Rate':<28} "
            f"{before['sentence_error_rate']:>14.4f} "
            f"{after['sentence_error_rate']:>14.4f} "
            f"{-deltas['sentence_error_rate_reduction_abs']:>+18.4f}"
        )
        lines.append(
            f"{'Perfect Sentences':<28} "
            f"{before['perfect_sentences']:>14d} "
            f"{after['perfect_sentences']:>14d} "
            f"{after['perfect_sentences'] - before['perfect_sentences']:>+18d}"
        )
        lines.append(
            f"{'Keyword Precision':<28} "
            f"{before['keywords']['precision']:>14.4f} "
            f"{after['keywords']['precision']:>14.4f} "
            f"{after['keywords']['precision'] - before['keywords']['precision']:>+18.4f}"
        )
        lines.append(
            f"{'Keyword Recall / Preserv.':<28} "
            f"{before['keywords']['recall']:>14.4f} "
            f"{after['keywords']['recall']:>14.4f} "
            f"{deltas['keyword_recall_gain_abs']:>+18.4f}"
        )
        lines.append(
            f"{'Keyword F1':<28} "
            f"{before['keywords']['f1']:>14.4f} "
            f"{after['keywords']['f1']:>14.4f} "
            f"{deltas['keyword_f1_gain_abs']:>+18.4f}"
        )
        lines.append(
            f"Mapper stats: exact_accuracy={stats['exact_accuracy']:.4f} | "
            f"false_rewrite_rate={stats['false_rewrite_rate']:.4f} | "
            f"fallback_rate={stats['fallback_rate']:.4f} | "
            f"latency p50={stats['p50_latency_ms']:.2f}ms p95={stats['p95_latency_ms']:.2f}ms"
        )

    return "\n".join(lines)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Evaluate before/after Korean STT CER, WER, CRR, and keyword accuracy "
            "using computing-Korean-STT-error-rates (nlptutti)."
        )
    )
    parser.add_argument(
        "--dataset",
        choices=list(VALID_DATASETS),
        default="all",
        help="Built-in dataset preset to evaluate (default: all)",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=None,
        help="Custom JSONL cases path for a single-dataset run",
    )
    parser.add_argument(
        "--vocabulary",
        type=Path,
        default=None,
        help="Custom vocabulary JSON path for a single-dataset run",
    )
    parser.add_argument(
        "--provider",
        choices=list(VALID_PROVIDERS),
        default=None,
        help="Mapper execution provider (default: offline, or inferred from --preset)",
    )
    parser.add_argument(
        "--preset",
        type=str,
        default=None,
        help="Optional local model/provider preset name",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Optional model or deployment override",
    )
    parser.add_argument(
        "--host",
        type=str,
        default=None,
        help="Optional Ollama/MLX host or Azure Foundry endpoint override",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Maximum concurrent rewrite requests (default: 4)",
    )
    parser.add_argument(
        "--nlptutti-path",
        type=Path,
        default=None,
        help="Optional path to a local computing-Korean-STT-error-rates checkout",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write the full JSON evaluation report",
    )
    parser.add_argument(
        "--allow-fallback-only",
        action="store_true",
        help=(
            "Exit 0 even when a live provider (ollama/mlx/azure) yields zero "
            "live responses (still tagged execution_mode=live-provider-fallback-only)"
        ),
    )
    args = parser.parse_args(argv)
    if args.provider is None:
        if args.preset is not None:
            args.provider = _resolve_provider_for_preset(args.preset)
        else:
            args.provider = "offline"
    return args


def _resolve_provider_for_preset(preset: str) -> str:
    """Resolve provider name from a local preset if presets registry is available."""
    try:
        from pronunciation_mapper.v2.providers.presets import get_local_preset
    except ImportError:
        normalized = preset.strip().lower()
        if normalized.startswith("mlx"):
            return "mlx"
        return "ollama"
    try:
        return get_local_preset(preset).provider
    except ProviderConfigurationError as error:
        raise SystemExit(str(error)) from error


def resolve_dataset_specs(args: argparse.Namespace) -> list[tuple[str, Path, Path]]:
    """Resolve CLI dataset flags into (name, cases_path, vocab_path) triples."""
    if args.cases is not None and args.vocabulary is not None:
        return [("custom", args.cases, args.vocabulary)]
    if args.cases is not None or args.vocabulary is not None:
        if args.dataset == "all":
            raise SystemExit(
                "Provide both --cases and --vocabulary for a custom run, "
                "or select --dataset golden|benchmark to override one file."
            )
        default_cases, default_vocab = DEFAULT_DATASETS[args.dataset]
        return [
            (
                args.dataset,
                args.cases if args.cases is not None else default_cases,
                args.vocabulary if args.vocabulary is not None else default_vocab,
            )
        ]

    if args.dataset == "all":
        return [
            (name, paths[0], paths[1]) for name, paths in DEFAULT_DATASETS.items()
        ]
    cases_path, vocab_path = DEFAULT_DATASETS[args.dataset]
    return [(args.dataset, cases_path, vocab_path)]


def validate_args(args: argparse.Namespace) -> list[tuple[str, Path, Path]]:
    if args.concurrency < 1:
        raise SystemExit("--concurrency must be at least 1")
    if args.preset is not None and args.provider in {"offline", "v1", "azure"}:
        raise SystemExit(
            f"--preset {args.preset!r} cannot be combined with --provider {args.provider!r}"
        )
    specs = resolve_dataset_specs(args)
    for name, cases_path, vocab_path in specs:
        if not cases_path.is_file():
            raise SystemExit(f"Cases file not found for dataset '{name}': {cases_path}")
        if not vocab_path.is_file():
            raise SystemExit(
                f"Vocabulary file not found for dataset '{name}': {vocab_path}"
            )
    return specs


async def run(args: argparse.Namespace) -> int:
    specs = validate_args(args)
    nlptutti_module = load_nlptutti(args.nlptutti_path)
    nlptutti_version = resolve_nlptutti_version(nlptutti_module)

    datasets: dict[str, dict[str, Any]] = {}
    all_models: set[str] = set()
    dataset_hashes: dict[str, dict[str, str]] = {}
    total_provider_results = 0

    for dataset_name, cases_path, vocab_path in specs:
        section = await evaluate_dataset(
            dataset_name=dataset_name,
            cases_path=cases_path,
            vocab_path=vocab_path,
            nlptutti_module=nlptutti_module,
            provider=args.provider,
            preset=args.preset,
            model=args.model,
            host=args.host,
            concurrency=args.concurrency,
        )
        datasets[dataset_name] = section
        all_models.update(section["metadata"]["models"])
        total_provider_results += int(section["mapper_stats"]["provider_result_count"])
        dataset_hashes[dataset_name] = {
            "cases_path": section["metadata"]["cases_path"],
            "vocab_path": section["metadata"]["vocab_path"],
            "cases_sha256": section["metadata"]["cases_sha256"],
            "vocab_sha256": section["metadata"]["vocab_sha256"],
        }

    git_sha, git_dirty = _git_state()
    top_execution_mode = resolve_execution_mode(
        args.provider, provider_result_count=total_provider_results
    )
    top_metadata: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "execution_mode": top_execution_mode,
        "provider": args.provider,
        "preset": args.preset,
        "models": sorted(all_models),
        "provider_result_count": total_provider_results,
        "nlptutti_version": nlptutti_version,
        "python_version": platform.python_version(),
        "package_version": __version__,
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "concurrency": args.concurrency,
        "datasets": dataset_hashes,
    }
    if len(specs) == 1:
        sole_section = next(iter(datasets.values()))
        top_metadata["cases_sha256"] = sole_section["metadata"]["cases_sha256"]
        top_metadata["vocab_sha256"] = sole_section["metadata"]["vocab_sha256"]

    report = {
        "schema_version": 1,
        "metadata": top_metadata,
        "datasets": datasets,
    }

    print(format_console_summary(report))

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"\nreport: {args.output}")

    if args.provider in LIVE_PROVIDERS and total_provider_results == 0:
        print(
            f"[ERROR] Live provider '{args.provider}' produced 0 live responses "
            "(all unresolved spans fell back to deterministic heuristics; "
            f"execution_mode={top_execution_mode}).",
            file=sys.stderr,
        )
        if not getattr(args, "allow_fallback_only", False):
            return 1

    return 0


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
