"""Tests for Track C Korean STT CER/WER/CRR/keyword evaluation (no nlptutti required)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
import types
from pathlib import Path

import pytest

from evals import run_stt_cer_eval as eval_mod


ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_CASES_PATH = ROOT / "evals" / "stt_benchmark_cases.jsonl"
BENCHMARK_VOCAB_PATH = ROOT / "evals" / "stt_benchmark_vocab.json"
GOLDEN_CASES_PATH = ROOT / "evals" / "cases.jsonl"
GOLDEN_VOCAB_PATH = ROOT / "evals" / "vocabulary.json"


def _levenshtein_ops(hypothesis, reference):
    """Return (substitutions, insertions, deletions) aligned with nlptutti."""
    curr = list(range(len(reference) + 1))
    curr_ops = [(0, 0, i) for i in range(len(reference) + 1)]
    for x in range(1, len(hypothesis) + 1):
        prev, curr = curr, [x] + [0] * len(reference)
        prev_ops, curr_ops = curr_ops, [(0, x, 0)] + [(0, 0, 0)] * len(reference)
        for y in range(1, len(reference) + 1):
            del_cost = prev[y] + 1
            ins_cost = curr[y - 1] + 1
            sub_flag = int(hypothesis[x - 1] != reference[y - 1])
            sub_cost = prev[y - 1] + sub_flag
            best = min(sub_cost, del_cost, ins_cost)
            curr[y] = best
            if best == sub_cost:
                s, ins, d = prev_ops[y - 1]
                curr_ops[y] = (s + sub_flag, ins, d)
            elif best == del_cost:
                s, ins, d = prev_ops[y]
                curr_ops[y] = (s, ins + 1, d)
            else:
                s, ins, d = curr_ops[y - 1]
                curr_ops[y] = (s, ins, d + 1)
    return curr_ops[len(reference)]


def _error_rate(s: int, d: int, ins: int, h: int, rate_mode: str) -> float:
    incorrect = s + d + ins
    denom = s + d + ins + h if rate_mode == "normalized" else s + d + h
    if denom == 0:
        return float(ins) if rate_mode == "standard" and ins else 0.0
    return incorrect / denom


def _make_fake_nlptutti(version: str = "0.0.0.fake"):
    """Create a lightweight pure-Python stand-in matching nlptutti's public contract."""
    module = types.ModuleType("nlptutti")
    module.__version__ = version
    punct_re = re.compile(r"[^\w\s]", re.UNICODE)

    def _strip_punct(text: str, rm_punctuation: bool) -> str:
        return punct_re.sub("", text) if rm_punctuation else text

    def evaluate_corpus(
        reference_sentences,
        hypothesis_sentences,
        rm_punctuation=True,
        *,
        rate_mode="normalized",
        unicode_normalization=None,
    ):
        refs = list(reference_sentences)
        hyps = list(hypothesis_sentences)
        cer_rows = []
        wer_rows = []
        char_errors = 0
        word_errors = 0

        for ref, hyp in zip(refs, hyps, strict=True):
            c_ref = re.sub(r"\s+", "", _strip_punct(ref, rm_punctuation))
            c_hyp = re.sub(r"\s+", "", _strip_punct(hyp, rm_punctuation))
            cs, ci, cd = _levenshtein_ops(c_hyp, c_ref)
            ch = len(c_ref) - (cs + cd)
            cer_rows.append((ch, cs, cd, ci))
            if cs + cd + ci > 0:
                char_errors += 1

            w_ref = _strip_punct(ref, rm_punctuation).split()
            w_hyp = _strip_punct(hyp, rm_punctuation).split()
            ws, wi, wd = _levenshtein_ops(w_hyp, w_ref)
            wh = len(w_ref) - (ws + wd)
            wer_rows.append((wh, ws, wd, wi))
            if ws + wd + wi > 0:
                word_errors += 1

        def summarize(rows):
            h = sum(r[0] for r in rows)
            s = sum(r[1] for r in rows)
            d = sum(r[2] for r in rows)
            ins = sum(r[3] for r in rows)
            rates = [_error_rate(rs, rd, ri, rh, rate_mode) for rh, rs, rd, ri in rows]
            return {
                "micro": _error_rate(s, d, ins, h, rate_mode),
                "macro": sum(rates) / len(rates),
                "hits": h,
                "substitutions": s,
                "deletions": d,
                "insertions": ins,
            }

        utterances = len(refs)
        return {
            "utterances": utterances,
            "rate_mode": rate_mode,
            "cer": summarize(cer_rows),
            "wer": summarize(wer_rows),
            "perfect_sentences": utterances - char_errors,
            "sentence_error_rate": char_errors / utterances,
            "word_perfect_sentences": utterances - word_errors,
            "word_sentence_error_rate": word_errors / utterances,
        }

    token_char = "0-9A-Za-z가-힣"
    josa = "에서|으로|에게|한테|까지|부터|은|는|이|가|을|를|의|에|로|과|와|도|만"

    def evaluate_keywords(
        reference_sentences,
        hypothesis_sentences,
        keywords,
        *,
        unicode_normalization=None,
    ):
        refs = list(reference_sentences)
        hyps = list(hypothesis_sentences)
        per_kw = {}
        totals = [0, 0, 0, 0, 0]  # ref, hyp, tp, fp, fn

        for kw in keywords:
            pattern = re.compile(
                rf"(?<![{token_char}]){re.escape(kw)}(?:{josa})?(?![{token_char}])"
            )
            rc = hc = tp = fp = fn = 0
            for ref, hyp in zip(refs, hyps, strict=True):
                r_cnt = len(pattern.findall(ref))
                h_cnt = len(pattern.findall(hyp))
                matched = min(r_cnt, h_cnt)
                rc += r_cnt
                hc += h_cnt
                tp += matched
                fp += max(h_cnt - r_cnt, 0)
                fn += max(r_cnt - h_cnt, 0)
            prec = tp / (tp + fp) if (tp + fp) else 0.0
            rec = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
            per_kw[kw] = {
                "reference_count": rc,
                "hypothesis_count": hc,
                "true_positives": tp,
                "false_positives": fp,
                "false_negatives": fn,
                "precision": prec,
                "recall": rec,
                "f1": f1,
                "preservation_rate": rec,
            }
            for i, val in enumerate((rc, hc, tp, fp, fn)):
                totals[i] += val

        rc, hc, tp, fp, fn = totals
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        return {
            "keywords": per_kw,
            "summary": {
                "reference_count": rc,
                "hypothesis_count": hc,
                "true_positives": tp,
                "false_positives": fp,
                "false_negatives": fn,
                "precision": prec,
                "recall": rec,
                "f1": f1,
                "preservation_rate": rec,
            },
        }

    module.evaluate_corpus = evaluate_corpus
    module.evaluate_keywords = evaluate_keywords
    return module


def test_benchmark_vocabulary_integrity():
    vocab = eval_mod.load_vocabulary(BENCHMARK_VOCAB_PATH)
    terms = vocab["terms"]
    mappings = vocab["mappings"]

    assert 25 <= len(terms) <= 35
    assert len(terms) == len(set(terms))
    assert all(isinstance(term, str) and term.strip() for term in terms)

    assert isinstance(mappings, dict) and len(mappings) >= 20
    term_set = set(terms)
    for alias, target in mappings.items():
        assert isinstance(alias, str) and alias.strip()
        assert isinstance(target, str) and target in term_set


def test_benchmark_cases_integrity():
    cases = eval_mod.load_jsonl(BENCHMARK_CASES_PATH)
    assert len(cases) == 36

    ids = set()
    rewrite_cases = []
    preserve_cases = []
    categories = set()

    for case in cases:
        for field in ("id", "category", "input", "expected", "should_change", "keywords"):
            assert field in case, f"missing field {field!r} in case {case}"

        assert isinstance(case["id"], str) and case["id"].strip()
        assert case["id"] not in ids, f"duplicate id: {case['id']}"
        ids.add(case["id"])

        assert isinstance(case["category"], str) and case["category"].strip()
        categories.add(case["category"])
        assert isinstance(case["input"], str) and case["input"].strip()
        assert isinstance(case["expected"], str) and case["expected"].strip()
        assert isinstance(case["should_change"], bool)
        assert isinstance(case["keywords"], list)

        for keyword in case["keywords"]:
            assert isinstance(keyword, str) and keyword.strip()
            assert keyword in case["expected"], (
                f"keyword {keyword!r} missing from expected in {case['id']}"
            )

        if case["should_change"]:
            assert case["input"] != case["expected"], (
                f"rewrite case {case['id']} must differ from expected"
            )
            assert case["keywords"], f"rewrite case {case['id']} should declare keywords"
            rewrite_cases.append(case)
        else:
            assert case["input"] == case["expected"], (
                f"preserve case {case['id']} must satisfy input == expected"
            )
            preserve_cases.append(case)

    assert len(rewrite_cases) == 26
    assert len(preserve_cases) == 10
    assert {
        "exact_alias",
        "phonetic_fuzzy",
        "particle_attachment",
        "compound_alias",
        "spoken_number",
    }.issubset(categories)


def test_missing_nlptutti_raises_clean_system_exit(monkeypatch):
    monkeypatch.delitem(sys.modules, "nlptutti", raising=False)

    def _raise_missing(name):
        raise ModuleNotFoundError("No module named 'nlptutti'", name="nlptutti")

    monkeypatch.setattr(eval_mod.importlib, "import_module", _raise_missing)

    with pytest.raises(SystemExit) as exc_info:
        eval_mod.load_nlptutti()

    message = str(exc_info.value)
    assert "nlptutti" in message
    assert "pip install nlptutti" in message
    assert "--nlptutti-path" in message


def test_nonexistent_nlptutti_path_raises_clean_system_exit(tmp_path):
    missing_dir = tmp_path / "does-not-exist"
    with pytest.raises(SystemExit, match="does not exist"):
        eval_mod.load_nlptutti(missing_dir)


def test_compute_stt_comparison_delta_math_and_keyword_metrics():
    class DeterministicStubNlptutti:
        __version__ = "9.9.9-stub"

        def __init__(self):
            self.corpus_calls = []
            self.keyword_calls = []

        def evaluate_corpus(
            self,
            reference_sentences,
            hypothesis_sentences,
            rm_punctuation=True,
            *,
            rate_mode="normalized",
            unicode_normalization=None,
        ):
            self.corpus_calls.append((list(hypothesis_sentences), rate_mode))
            is_before = hypothesis_sentences[0].startswith("raw")
            if is_before:
                cer_micro = 0.25 if rate_mode == "standard" else 0.20
                cer_macro = 0.30 if rate_mode == "standard" else 0.22
                wer_micro = 0.50 if rate_mode == "standard" else 0.40
                wer_macro = 0.50 if rate_mode == "standard" else 0.40
                return {
                    "utterances": 2,
                    "rate_mode": rate_mode,
                    "cer": {
                        "micro": cer_micro,
                        "macro": cer_macro,
                        "hits": 15,
                        "substitutions": 4,
                        "deletions": 1,
                        "insertions": 0,
                    },
                    "wer": {
                        "micro": wer_micro,
                        "macro": wer_macro,
                        "hits": 2,
                        "substitutions": 2,
                        "deletions": 0,
                        "insertions": 0,
                    },
                    "perfect_sentences": 0,
                    "sentence_error_rate": 1.0,
                    "word_perfect_sentences": 0,
                    "word_sentence_error_rate": 1.0,
                }
            cer_micro = 0.05 if rate_mode == "standard" else 0.04
            cer_macro = 0.05 if rate_mode == "standard" else 0.04
            wer_micro = 0.10 if rate_mode == "standard" else 0.08
            wer_macro = 0.10 if rate_mode == "standard" else 0.08
            return {
                "utterances": 2,
                "rate_mode": rate_mode,
                "cer": {
                    "micro": cer_micro,
                    "macro": cer_macro,
                    "hits": 19,
                    "substitutions": 1,
                    "deletions": 0,
                    "insertions": 0,
                },
                "wer": {
                    "micro": wer_micro,
                    "macro": wer_macro,
                    "hits": 4,
                    "substitutions": 0,
                    "deletions": 0,
                    "insertions": 0,
                },
                "perfect_sentences": 1,
                "sentence_error_rate": 0.5,
                "word_perfect_sentences": 1,
                "word_sentence_error_rate": 0.5,
            }

        def evaluate_keywords(
            self,
            reference_sentences,
            hypothesis_sentences,
            keywords,
            *,
            unicode_normalization=None,
        ):
            self.keyword_calls.append((list(hypothesis_sentences), list(keywords)))
            is_before = hypothesis_sentences[0].startswith("raw")
            if is_before:
                summary = {
                    "reference_count": 4,
                    "hypothesis_count": 1,
                    "true_positives": 1,
                    "false_positives": 0,
                    "false_negatives": 3,
                    "precision": 1.0,
                    "recall": 0.25,
                    "f1": 0.4,
                    "preservation_rate": 0.25,
                }
            else:
                summary = {
                    "reference_count": 4,
                    "hypothesis_count": 4,
                    "true_positives": 4,
                    "false_positives": 0,
                    "false_negatives": 0,
                    "precision": 1.0,
                    "recall": 1.0,
                    "f1": 1.0,
                    "preservation_rate": 1.0,
                }
            return {"keywords": {"Kubernetes": summary}, "summary": summary}

    stub = DeterministicStubNlptutti()
    comparison = eval_mod.compute_stt_comparison(
        references=["Kubernetes 조회", "PostgreSQL 확인"],
        raw_inputs=["raw 쿠버네티스 조회", "raw 포스트그레 확인"],
        rewritten_outputs=["Kubernetes 조회", "PostgreSQL 확인"],
        canonical_keywords=["Kubernetes", "PostgreSQL", "Kubernetes"],
        nlptutti_module=stub,
    )

    assert comparison["canonical_keywords"] == ["Kubernetes", "PostgreSQL"]
    assert comparison["before"]["crr"] == pytest.approx(0.75)
    assert comparison["after"]["crr"] == pytest.approx(0.95)
    assert comparison["before"]["sentence_error_rate"] == pytest.approx(1.0)
    assert comparison["after"]["perfect_sentences"] == 1

    deltas = comparison["deltas"]
    assert deltas["cer_standard_reduction_abs"] == pytest.approx(0.20)
    assert deltas["cer_standard_reduction_rel_pct"] == pytest.approx(80.0)
    assert deltas["cer_normalized_reduction_abs"] == pytest.approx(0.16)
    assert deltas["wer_standard_reduction_abs"] == pytest.approx(0.40)
    assert deltas["wer_standard_reduction_rel_pct"] == pytest.approx(80.0)
    assert deltas["keyword_recall_gain_abs"] == pytest.approx(0.75)
    assert deltas["keyword_f1_gain_abs"] == pytest.approx(0.60)
    assert deltas["crr_gain_abs"] == pytest.approx(0.20)

    assert comparison["after"]["keywords"]["true_positives"] == 4
    assert comparison["after"]["keywords"]["false_positives"] == 0
    assert comparison["after"]["keywords"]["false_negatives"] == 0
    assert comparison["after"]["keywords"]["preservation_rate"] == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("provider", "row_provider", "expected_mode"),
    [
        ("offline", "offline", "offline-deterministic"),
        ("v1", "v1-heuristic", "v1-deterministic"),
        ("ollama", "ollama", "live-provider"),
        ("mlx", "mlx", "live-provider"),
        ("azure", "azure-foundry", "live-provider"),
    ],
)
def test_metadata_execution_mode_separation(
    provider, row_provider, expected_mode, tmp_path, monkeypatch
):
    cases_path = tmp_path / "cases.jsonl"
    vocab_path = tmp_path / "vocab.json"
    cases_path.write_text('{"id":"c1","input":"a","expected":"a","should_change":false}\n', encoding="utf-8")
    vocab_path.write_text('{"terms":["a"]}', encoding="utf-8")
    revision = "b" * 40
    monkeypatch.setenv("EVAL_GIT_SHA", revision)

    metadata = eval_mod.build_dataset_metadata(
        dataset_name="custom",
        cases_path=cases_path,
        vocab_path=vocab_path,
        provider=provider,
        preset="qwen-fast" if provider in {"ollama", "mlx"} else None,
        rows=[
            {
                "provider": row_provider,
                "model": "test-model",
                "fallback_used": provider == "offline",
            }
        ],
        nlptutti_version="0.0.0.24",
        concurrency=4,
    )

    assert metadata["execution_mode"] == expected_mode
    assert metadata["provider"] == provider
    assert metadata["models"] == ["test-model"]
    assert metadata["nlptutti_version"] == "0.0.0.24"
    assert metadata["git_sha"] == revision
    assert metadata["cases_sha256"] == hashlib.sha256(cases_path.read_bytes()).hexdigest()
    assert metadata["vocab_sha256"] == hashlib.sha256(vocab_path.read_bytes()).hexdigest()
    assert metadata["python_version"]


def test_unreachable_live_provider_reports_fallback_only_and_fails_by_default(
    tmp_path, monkeypatch, capsys
):
    fake_nlptutti = _make_fake_nlptutti(version="0.0.0.test")
    monkeypatch.setattr(eval_mod, "load_nlptutti", lambda path=None: fake_nlptutti)

    output_path = tmp_path / "fallback_only.json"
    args = eval_mod.parse_args(
        [
            "--dataset",
            "golden",
            "--preset",
            "mlx-qwen3.5",
            "--host",
            "http://127.0.0.1:1",
            "--output",
            str(output_path),
        ]
    )
    exit_code = asyncio.run(eval_mod.run(args))
    assert exit_code == 1
    assert "0 live responses" in capsys.readouterr().err

    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["metadata"]["execution_mode"] == "live-provider-fallback-only"
    assert report["metadata"]["provider_result_count"] == 0
    assert report["metadata"]["models"] == []
    assert report["datasets"]["golden"]["metadata"]["execution_mode"] == "live-provider-fallback-only"
    assert report["datasets"]["golden"]["mapper_stats"]["provider_result_count"] == 0

    allow_args = eval_mod.parse_args(
        [
            "--dataset",
            "golden",
            "--preset",
            "mlx-qwen3.5",
            "--host",
            "http://127.0.0.1:1",
            "--allow-fallback-only",
        ]
    )
    assert asyncio.run(eval_mod.run(allow_args)) == 0


def test_offline_deterministic_eval_on_benchmark_zero_false_rewrites_and_real_gains():
    fake_nlptutti = _make_fake_nlptutti()
    section = asyncio.run(
        eval_mod.evaluate_dataset(
            dataset_name="benchmark",
            cases_path=BENCHMARK_CASES_PATH,
            vocab_path=BENCHMARK_VOCAB_PATH,
            nlptutti_module=fake_nlptutti,
            provider="offline",
            concurrency=4,
        )
    )

    stats = section["mapper_stats"]
    stt = section["stt"]
    deltas = stt["deltas"]
    rows = section["cases"]

    assert section["metadata"]["execution_mode"] == "offline-deterministic"
    assert stats["case_count"] == 36
    assert stats["rewrite_cases"] == 26
    assert stats["preserve_cases"] == 10
    assert stats["false_rewrite_rate"] == 0.0
    assert stats["exact_accuracy"] >= 0.90

    # Verify rewrite cases genuinely exercise phonetic fuzzy matching, alias,
    # compound, particle, and spoken-number normalization.
    phonetic_replaces = [
        row for row in rows if "replace:phonetic" in row["reason_codes"]
    ]
    assert len(phonetic_replaces) >= 7
    assert any("number-normalization-applied" in row["diagnostics"] for row in rows)
    for required_id in (
        "bench-alias-01",
        "bench-fuzzy-01",
        "bench-particle-04",
        "bench-compound-02",
        "bench-number-01",
    ):
        row = next(item for item in rows if item["id"] == required_id)
        assert row["passed"], f"expected {required_id} to pass offline, got {row['actual']!r}"

    # Real measurable STT error reduction and keyword accuracy gain.
    assert deltas["cer_standard_reduction_abs"] > 0.20
    assert deltas["cer_standard_reduction_rel_pct"] > 75.0
    assert deltas["cer_normalized_reduction_abs"] > 0.15
    assert deltas["wer_standard_reduction_abs"] > 0.25
    assert deltas["wer_standard_reduction_rel_pct"] > 75.0
    assert deltas["keyword_recall_gain_abs"] > 0.70
    assert deltas["keyword_f1_gain_abs"] > 0.60
    assert stt["after"]["crr"] > stt["before"]["crr"]


def test_golden_keyword_auto_derivation_and_cli_all_datasets_report(
    tmp_path, monkeypatch, capsys
):
    golden_cases = eval_mod.load_jsonl(GOLDEN_CASES_PATH)
    golden_vocab = eval_mod.load_vocabulary(GOLDEN_VOCAB_PATH)
    derived = eval_mod.derive_canonical_keywords(golden_cases, golden_vocab)
    assert "customer" in derived
    assert "XPN36" in derived
    assert "schema.table" in derived
    assert "ground" not in derived
    assert "데이터베이스" not in derived

    fake_nlptutti = _make_fake_nlptutti(version="0.0.0.test")
    monkeypatch.setattr(eval_mod, "load_nlptutti", lambda path=None: fake_nlptutti)

    output_path = tmp_path / "stt_cer_report.json"
    args = eval_mod.parse_args(
        [
            "--dataset",
            "all",
            "--provider",
            "offline",
            "--output",
            str(output_path),
        ]
    )
    exit_code = asyncio.run(eval_mod.run(args))
    assert exit_code == 0

    captured = capsys.readouterr().out
    assert "[Dataset: golden]" in captured
    assert "[Dataset: benchmark]" in captured
    assert "CER (standard micro)" in captured

    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert set(report["datasets"].keys()) == {"golden", "benchmark"}
    assert report["metadata"]["execution_mode"] == "offline-deterministic"
    assert report["metadata"]["nlptutti_version"] == "0.0.0.test"
    assert report["datasets"]["golden"]["mapper_stats"]["false_rewrite_rate"] == 0.0
    assert report["datasets"]["benchmark"]["mapper_stats"]["false_rewrite_rate"] == 0.0


def test_v1_provider_execution_mode_and_nlptutti_path_loading(tmp_path, monkeypatch):
    # Verify --nlptutti-path prepends a local checkout directory to sys.path.
    checkout_dir = tmp_path / "local_nlptutti"
    checkout_dir.mkdir()
    (checkout_dir / "nlptutti.py").write_text(
        '__version__ = "0.0.0.local"\n'
        "def evaluate_corpus(*args, **kwargs): return {}\n"
        "def evaluate_keywords(*args, **kwargs): return {}\n",
        encoding="utf-8",
    )
    monkeypatch.delitem(sys.modules, "nlptutti", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))

    loaded = eval_mod.load_nlptutti(checkout_dir)
    assert eval_mod.resolve_nlptutti_version(loaded) == "0.0.0.local"
    assert sys.path[0] == str(checkout_dir.resolve())

    # Verify v1 deterministic provider runs end-to-end with fake nlptutti.
    fake_nlptutti = _make_fake_nlptutti()
    section = asyncio.run(
        eval_mod.evaluate_dataset(
            dataset_name="benchmark",
            cases_path=BENCHMARK_CASES_PATH,
            vocab_path=BENCHMARK_VOCAB_PATH,
            nlptutti_module=fake_nlptutti,
            provider="v1",
        )
    )
    assert section["metadata"]["execution_mode"] == "v1-deterministic"
    assert section["metadata"]["models"] == ["heuristic-v1"]
    assert section["mapper_stats"]["case_count"] == 36
    assert section["stt"]["deltas"]["cer_standard_reduction_abs"] > 0.0


def test_preset_cli_inference_and_custom_dataset_resolution(tmp_path):
    default_args = eval_mod.parse_args([])
    assert default_args.provider == "offline"
    assert default_args.dataset == "all"

    preset_args = eval_mod.parse_args(["--preset", "mlx-qwen3.5"])
    assert preset_args.provider == "mlx"
    assert preset_args.preset == "mlx-qwen3.5"

    conflict_args = eval_mod.parse_args(
        ["--provider", "offline", "--preset", "mlx-qwen3.5"]
    )
    with pytest.raises(SystemExit, match="cannot be combined"):
        eval_mod.validate_args(conflict_args)

    custom_cases = tmp_path / "custom_cases.jsonl"
    custom_vocab = tmp_path / "custom_vocab.json"
    custom_cases.write_text(
        '{"id":"c1","input":"커스터머 조회","expected":"customer 조회","should_change":true}\n',
        encoding="utf-8",
    )
    custom_vocab.write_text(
        '{"terms":["customer"],"mappings":{"커스터머":"customer"}}',
        encoding="utf-8",
    )
    custom_args = eval_mod.parse_args(
        ["--cases", str(custom_cases), "--vocabulary", str(custom_vocab)]
    )
    specs = eval_mod.validate_args(custom_args)
    assert specs == [("custom", custom_cases, custom_vocab)]

