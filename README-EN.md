# Pronunciation Mapper V2

[![PyPI](https://img.shields.io/pypi/v/pronunciation-mapper)](https://pypi.org/project/pronunciation-mapper/)
[![Python](https://img.shields.io/pypi/pyversions/pronunciation-mapper)](https://pypi.org/project/pronunciation-mapper/)
[![CI](https://github.com/hyeonsangjeon/pronunciation-mapper/actions/workflows/ci.yml/badge.svg)](https://github.com/hyeonsangjeon/pronunciation-mapper/actions/workflows/ci.yml)
[![Downloads](https://img.shields.io/pypi/dm/pronunciation-mapper?label=downloads%2Fmonth)](https://pypistats.org/packages/pronunciation-mapper)
[![License](https://img.shields.io/pypi/l/pronunciation-mapper)](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/LICENSE)

[한국어](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/README.md) · [Usage guide](https://hyeonsangjeon.github.io/pronunciation-mapper/) · [PyPI](https://pypi.org/project/pronunciation-mapper/)

Pronunciation Mapper V2 rewrites Korean ASR output into canonical database terms for lexical and hybrid search.

It uses a bounded hybrid pipeline:

1. deterministic number, alias, Jamo, and edit-distance retrieval;
2. a Microsoft Foundry decision agent by default, or local Ollama / Apple Silicon MLX (`mlx_lm.server`, zero extra dependencies);
3. strict validation that only locally retrieved candidate IDs and `db_terms` can be applied;
4. deterministic fallback on provider failure.

v2.1.0 also bundles a pure-stdlib stdio MCP server (`normalize_asr_query`) and a portable agent skill ([`skills/pronunciation-mapper/SKILL.md`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md)) for Claude Code, Codex CLI, and GitHub Copilot CLI.

OpenAI and Claude are reference-only providers in V2. The `openai` Python package included by the Foundry extra is only the Azure-compatible Responses transport returned by `AIProjectClient`; it does not require an OpenAI token.

The downloads badge uses the PSF-hosted [pypistats](https://pypistats.org/) monthly aggregate. It excludes known mirrors and refreshes daily; a new package may show an indexing state before its first daily aggregate.

## Install

For the deterministic mapper, CLI, stdlib MCP server, and Apple Silicon MLX (`mlx_lm.server`) provider (no extra runtime dependencies):

```bash
python -m pip install pronunciation-mapper
```

Microsoft Foundry (default V2 provider):

```bash
python -m pip install 'pronunciation-mapper[foundry]'
az login
export FOUNDRY_PROJECT_ENDPOINT='https://<account>.services.ai.azure.com/api/projects/<project>'
export FOUNDRY_MODEL='<deployment-name>'
```

Optional Ollama:

```bash
python -m pip install 'pronunciation-mapper[ollama]'
ollama pull qwen3.5:4b
export OLLAMA_MODEL='qwen3.5:4b'
```

Optional STT CER/WER evaluation ([`computing-Korean-STT-error-rates`](https://github.com/hyeonsangjeon/computing-Korean-STT-error-rates), `nlptutti`):

```bash
python -m pip install 'pronunciation-mapper[eval]'
```

For repository development and the full test suite, install from a source checkout:

```bash
python -m pip install -e '.[dev,foundry,ollama,eval]'
```

## Use

Deterministic local rewriting requires no network credentials:

```python
from pronunciation_mapper import PronunciationMapper

mapper = PronunciationMapper(["customer", "server"])
query = "커스터머 서버에서 조회"
result = mapper.map_sentence(query)

print(f"Input: {query}")
print(f"Output: {result}")
```

```text
Input: 커스터머 서버에서 조회
Output: customer server에서 조회
```

Microsoft Foundry is the default V2 decision provider:

```python
from pronunciation_mapper import AgenticPronunciationMapper

with AgenticPronunciationMapper(
    ["XPN36", "account_no", "transaction", "server", "log"],
    custom_mappings={
        "엑스피엔36": "XPN36",
        "서버": "server",
        "로그": "log",
    },
) as mapper:
    query = "엑스피엔36 서버에서 트랜잭숑 로그"
    result = mapper.rewrite_sync(query)

    print(f"Input: {query}")
    print(f"Output: {result.rewritten_text}")
    print(f"Provider: {result.provider}")
```

Example output:

```text
Input: 엑스피엔36 서버에서 트랜잭숑 로그
Output: XPN36 server에서 transaction log
Provider: azure-foundry
```

Exact aliases are applied locally. Ambiguous phonetic candidates are selected by the configured provider, so confidence, latency, usage, and `keep`/`abstain` decisions may vary. Use `result.to_dict()` when you need the full decision trace.

For multiple independent sentences, use bounded concurrency without combining their text into one prompt. The default batch limit is 256 sentences and can be changed with `max_batch_size`:

```python
import asyncio

from pronunciation_mapper import AgenticPronunciationMapper


async def main():
    queries = ["트랜잭숑 로그", "커스터머 조회", "서버 상태"]
    async with AgenticPronunciationMapper(
        ["transaction", "customer", "server", "log"],
        custom_mappings={"커스터머": "customer", "서버": "server", "로그": "log"},
    ) as mapper:
        results = await mapper.rewrite_many(queries, max_concurrency=4)
        for query, result in zip(queries, results, strict=True):
            print(f"{query} -> {result.rewritten_text}")


asyncio.run(main())
```

Example output after successful decisions:

```text
트랜잭숑 로그 -> transaction log
커스터머 조회 -> customer 조회
서버 상태 -> server 상태
```

The deterministic mapper offers `map_sentences()` for local batches. Candidate ranking uses RapidFuzz while preserving the normalized Levenshtein metric, and keeps up to 1,024 deterministic rankings in an in-memory LRU by default. Mapping updates invalidate this cache. Provider outputs and full sentences are not cached, but normalized lexical tokens and their deterministic rankings remain in process memory as LRU keys and values. Set `candidate_cache_size=0` when sensitive tokens must not be retained, inspect `candidate_cache_info()`, or call `clear_candidate_cache()`.

Unicode NFC normalization is enabled by default for composed/decomposed Hangul parity. Use `unicode_normalization="NFKC"` to opt into compatibility normalization such as fullwidth ASCII, or `None` to preserve code points. Punctuation and emoji are not removed. Both options are available on V1 and V2 constructors.

Factory-created providers are closed by the mapper context manager. Injected custom providers and clients remain caller-owned. Defaults bound untrusted work to 4,096 input characters, 64 lexical spans, and 256 characters per token. Foundry requests use a 30-second timeout, one retry, and a 2,048-token output cap. Ollama requests use a 30-second timeout, disable thinking mode, and cap output at 2,048 tokens. MLX requests use a 30-second timeout, a 2,048-token output cap, and loopback-only SSRF protection by default. Each limit is configurable.

Korean number normalization is intentionally conservative. Explicit units/counters and long spoken identifiers are normalized, while ambiguous ordinary expressions such as `일일이` and `천만 다행` are preserved.

The original `PronunciationMapper` class and CLI commands remain available and never require network credentials.

## MCP Server (`normalize_asr_query`) & Portable `SKILL.md`

Pronunciation Mapper ships a pure Python stdlib JSON-RPC 2.0 stdio MCP server exposing `normalize_asr_query`. It requires no extra runtime dependencies and auto-detects both NDJSON and `Content-Length` framing over stdio.

Install once and register `pronunciation-mapper-mcp --vocab evals/vocabulary.json` (also accessible via `pronunciation-mapper mcp` or `python -m pronunciation_mapper.mcp_server`):

**Claude Code**

```bash
python -m pip install pronunciation-mapper
claude mcp add pronunciation-mapper -- \
  pronunciation-mapper-mcp --vocab evals/vocabulary.json
```

**Codex CLI**

```bash
python -m pip install pronunciation-mapper
codex mcp add pronunciation-mapper -- \
  pronunciation-mapper-mcp --vocab evals/vocabulary.json
```

**GitHub Copilot CLI** (`~/.copilot/mcp-config.json` or `/mcp add`)

```json
{"mcpServers":{"pronunciation-mapper":{
  "command":"pronunciation-mapper-mcp",
  "args":["--vocab","evals/vocabulary.json"]}}}
```

For tool-contract details, guardrails, and agent usage instructions, see the portable skill file: [`skills/pronunciation-mapper/SKILL.md`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md).

## Local Ollama & Apple Silicon MLX Presets (Qwen3.5 & Gemma 4)

Inspect built-in local presets with `pronunciation-mapper presets`:

| Preset | Provider | Model | Default loopback endpoint |
| --- | --- | --- | --- |
| `ollama-qwen3.5` | `ollama` | `qwen3.5:4b` | `http://127.0.0.1:11434` |
| `ollama-gemma4` | `ollama` | `gemma4:e4b` | `http://127.0.0.1:11434` |
| `mlx-qwen3.5` | `mlx` | `mlx-community/Qwen3.5-4B-4bit` | `http://127.0.0.1:8080/v1` |
| `mlx-gemma4` | `mlx` | `mlx-community/gemma-4-e4b-it-4bit` | `http://127.0.0.1:8080/v1` |

The Apple Silicon MLX provider speaks to `mlx_lm.server` over Python stdlib HTTP with zero extra package dependencies. Both local providers enforce loopback-only SSRF protection by default (`localhost`, `127.0.0.1`, `::1`): cloud metadata, RFC1918 LAN, external hosts, and HTTP 3xx redirects are rejected unless you explicitly opt in with `allow_remote=True`.

**Measurement note**: Live Ollama and MLX inference latency and accuracy numbers are intentionally omitted because Ollama and `mlx_lm` weights were not installed on the verification host. Local preset wiring and SSRF blocking are verified against a local `127.0.0.1` loopback HTTP server. To benchmark live local models on your machine, start your local server and run:

```bash
python evals/run_v2.py --preset ollama-qwen3.5
python evals/run_v2.py --preset ollama-gemma4
python evals/run_v2.py --preset mlx-qwen3.5
python evals/run_v2.py --preset mlx-gemma4
```

## Before/After Korean STT CER & Keyword Accuracy

Before/after Korean STT metrics are computed with [`computing-Korean-STT-error-rates`](https://github.com/hyeonsangjeon/computing-Korean-STT-error-rates) (`nlptutti`, installed via the optional `[eval]` extra and not a core runtime dependency).

Verified offline deterministic results (Python 3.13.16, Apple Silicon `arm64`, `nlptutti` `0.0.0.24`):

### Golden Set (`evals/cases.jsonl` — 15 cases: 9 rewrite / 6 preserve, 9 keywords)

| Engine | Std micro CER | Std micro WER | CRR | Keyword Recall | Keyword F1 | False-rewrite | Latency (p50 / p95) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Raw ASR (before) | `0.5102` | `0.3889` | `0.4898` | `0.2857` | `0.4444` | — | — |
| V2 offline deterministic | `0.0000` (`-100.0%`) | `0.0000` (`-100.0%`) | `1.0000` | `1.0000` | `1.0000` | `0.0000` | `0.06ms` / `0.20ms` |

### Expanded Korean ASR DB-Term Benchmark (`evals/stt_benchmark_cases.jsonl` — 36 cases: 26 rewrite / 10 preserve, 33 keywords)

| Engine | Std micro CER | Norm micro CER | CRR | Std micro WER | KW Precision | KW Recall | KW F1 | Exact Acc | False-rewrite | Latency (p50 / p95) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Raw ASR (before) | `0.4878` | `0.4872` | `0.5122` | `0.2816` | `1.0000` | `0.1852` | `0.3125` | — | — | — |
| V2 offline deterministic (`fallback_threshold=0.35`) | `0.0216` (`-95.6%`) | `0.0216` | `0.9784` | `0.0115` (`-95.9%`) | `1.0000` | `0.9630` | `0.9811` | `0.9444` (34/36) | `0.0000` (0/10) | `0.16ms` / `0.30ms` |
| V1 deterministic (`threshold=0.50`, reference) | `0.0730` (`-85.0%`) | — | — | — | `0.8710` | `1.0000` | `0.9310` | — | `0.3000` (3/10) | — |

### 10,000-Term Candidate Benchmark

`benchmarks/benchmark_candidates.py --terms 10000 --repeats 20`: index build `19.758ms`, cold query `4.567ms`, cached median `0.001ms`.

Reproduce the before/after STT evaluation:

```bash
python -m pip install 'pronunciation-mapper[eval]' && python evals/run_stt_cer_eval.py --dataset all --provider offline
```

See the [documentation index](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/README.md), [similar-repository review](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/SIMILAR_REPOSITORY_REVIEW.md), [changelog](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/CHANGELOG.md), [V2 architecture document](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/V2_ARCHITECTURE.md), [V2.0.1 release record](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/releases/v2.0.1.md), the [GitHub Actions and external-tenant Foundry OIDC setup](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/CI_SETUP.md), the portable [agent skill](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md), and the full Korean [README](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/README.md).
