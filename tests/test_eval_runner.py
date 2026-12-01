from argparse import Namespace
import hashlib
import json

import pytest

from evals.run_v2 import (
    build_report_metadata,
    parse_args,
    release_gate_failures,
    validate_gate_args,
)


def _metrics(*, accuracy=1.0, fallback_rate=0.0, provider_results=1):
    return {
        "exact_accuracy": accuracy,
        "fallback_rate": fallback_rate,
        "provider_result_count": provider_results,
    }


def test_release_gate_rejects_hidden_provider_fallback():
    failures = release_gate_failures(
        _metrics(fallback_rate=0.2),
        fail_under=1.0,
        max_fallback_rate=0.0,
        min_provider_results=1,
    )

    assert any("fallback_rate" in failure for failure in failures)


def test_release_gate_requires_a_real_provider_result():
    failures = release_gate_failures(
        _metrics(provider_results=0),
        fail_under=1.0,
        max_fallback_rate=0.0,
        min_provider_results=1,
    )

    assert any("provider_result_count" in failure for failure in failures)


def test_release_gate_accepts_a_clean_provider_run():
    assert release_gate_failures(
        _metrics(),
        fail_under=1.0,
        max_fallback_rate=0.0,
        min_provider_results=1,
    ) == []


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("fail_under", -0.01, "--fail-under"),
        ("fail_under", float("nan"), "--fail-under"),
        ("max_fallback_rate", 1.01, "--max-fallback-rate"),
        ("min_provider_results", -1, "--min-provider-results"),
        ("concurrency", 0, "--concurrency"),
    ],
)
def test_release_gate_rejects_invalid_limits(field, value, message):
    args = Namespace(
        fail_under=1.0,
        max_fallback_rate=1.0,
        min_provider_results=0,
        concurrency=4,
    )
    setattr(args, field, value)

    with pytest.raises(SystemExit, match=message):
        validate_gate_args(args)


def test_report_metadata_records_reproducible_inputs_without_endpoint(tmp_path, monkeypatch):
    cases = tmp_path / "cases.jsonl"
    vocabulary = tmp_path / "vocabulary.json"
    cases.write_text('{"id":"one"}\n', encoding="utf-8")
    vocabulary.write_text('{"terms":[]}', encoding="utf-8")
    revision = "a" * 40
    monkeypatch.setenv("EVAL_GIT_SHA", revision)
    monkeypatch.setenv("AZURE_TOKEN_CREDENTIALS", "AzureCliCredential")
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://do-not-record.example")
    args = Namespace(
        provider="azure",
        cases=cases,
        vocabulary=vocabulary,
        fail_under=1.0,
        max_fallback_rate=0.0,
        min_provider_results=1,
        concurrency=4,
    )

    metadata = build_report_metadata(args, [{"model": "gpt-4o"}])

    assert metadata["revision"] == revision
    assert metadata["execution"] == {
        "provider": "azure",
        "models": ["gpt-4o"],
        "credential_mode": "AzureCliCredential",
        "concurrency": 4,
    }
    assert metadata["inputs"]["cases"]["sha256"] == hashlib.sha256(
        cases.read_bytes()
    ).hexdigest()
    assert metadata["release_gate"]["max_fallback_rate"] == 0.0
    assert "do-not-record" not in json.dumps(metadata)


def test_parse_args_resolves_local_preset_and_rejects_conflicts():
    mlx_args = parse_args(["--preset", "mlx-gemma4"])
    assert mlx_args.provider == "mlx"
    assert mlx_args.preset == "mlx-gemma4"

    ollama_args = parse_args(["--preset", "ollama-qwen3.5"])
    assert ollama_args.provider == "ollama"
    assert ollama_args.preset == "ollama-qwen3.5"

    with pytest.raises(SystemExit, match="conflicts with --preset"):
        parse_args(["--provider", "ollama", "--preset", "mlx-qwen3.5"])


def test_report_metadata_records_mlx_preset(tmp_path, monkeypatch):
    cases = tmp_path / "cases.jsonl"
    vocabulary = tmp_path / "vocabulary.json"
    cases.write_text('{"id":"one"}\n', encoding="utf-8")
    vocabulary.write_text('{"terms":[]}', encoding="utf-8")
    monkeypatch.setenv("EVAL_GIT_SHA", "b" * 40)
    args = Namespace(
        provider="mlx",
        preset="mlx-qwen3.5",
        cases=cases,
        vocabulary=vocabulary,
        fail_under=1.0,
        max_fallback_rate=0.0,
        min_provider_results=1,
        concurrency=2,
    )

    metadata = build_report_metadata(args, [{"model": "mlx-community/Qwen3.5-4B-4bit"}])

    assert metadata["execution"] == {
        "provider": "mlx",
        "preset": "mlx-qwen3.5",
        "models": ["mlx-community/Qwen3.5-4B-4bit"],
        "credential_mode": "local-mlx",
        "concurrency": 2,
    }
