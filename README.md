# Pronunciation Mapper V2

[![PyPI](https://img.shields.io/pypi/v/pronunciation-mapper)](https://pypi.org/project/pronunciation-mapper/)
[![Python](https://img.shields.io/pypi/pyversions/pronunciation-mapper)](https://pypi.org/project/pronunciation-mapper/)
[![CI](https://github.com/hyeonsangjeon/pronunciation-mapper/actions/workflows/ci.yml/badge.svg)](https://github.com/hyeonsangjeon/pronunciation-mapper/actions/workflows/ci.yml)
[![Downloads](https://img.shields.io/pypi/dm/pronunciation-mapper?label=downloads%2Fmonth)](https://pypistats.org/packages/pronunciation-mapper)
[![License](https://img.shields.io/pypi/l/pronunciation-mapper)](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/LICENSE)

[English](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/README-EN.md) · [사용 매뉴얼](https://hyeonsangjeon.github.io/pronunciation-mapper/) · [PyPI](https://pypi.org/project/pronunciation-mapper/)

한국어 ASR 결과를 DB의 고유명사·기술 용어로 안전하게 정규화하는 Query Rewriting 라이브러리입니다.

V2는 기존 자모/편집거리 휴리스틱을 버리지 않습니다. 로컬에서 exact mapping과 발음 top‑K 후보를 만든 뒤, **Microsoft Foundry를 기본 decision agent**로 사용해 문맥상 올바른 후보 ID만 선택합니다. 로컬 옵션으로 **Ollama**와 **Apple Silicon MLX**(`mlx_lm.server`, 순수 stdlib OpenAI-compatible HTTP)를 지원하며, 추가 런타임 의존성이 없는 경량 stdio **MCP 서버(`normalize_asr_query`)**와 이식 가능한 에이전트 스킬([`skills/pronunciation-mapper/SKILL.md`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md))을 함께 제공합니다. OpenAI·Claude provider는 reference-only입니다.

| 실행 방식 | Provider | 인증 | 용도 |
| --- | --- | --- | --- |
| Deterministic core | 로컬 휴리스틱 | 없음 | exact alias, 숫자 정규화, V1 호환 API/CLI |
| 기본 decision agent | Microsoft Foundry | Microsoft Entra ID | 문맥이 필요한 bounded candidate 선택 |
| 선택형 local agent | Ollama | 없음 (기본 loopback 전용) | 명시적으로 선택하는 로컬 모델 실행 (`ollama-qwen3.5`, `ollama-gemma4`) |
| 선택형 local agent (Apple Silicon) | MLX (`mlx_lm.server`) | 없음 (기본 loopback 전용) | 추가 의존성 없는 stdlib OpenAI-compatible HTTP 로컬 추론 (`mlx-qwen3.5`, `mlx-gemma4`) |
| MCP 서버 & 에이전트 스킬 | stdio JSON-RPC 2.0 (`normalize_asr_query`) | 없음 | 추가 런타임 의존성 없이 Claude Code·Codex CLI·GitHub Copilot CLI에 연동 |
| Reference only | OpenAI·Claude | 해당 없음 | V2 adapter를 제공하지 않는 확장 계약 참고 |

로컬 Ollama·MLX 엔드포인트는 SSRF 방지를 위해 기본적으로 loopback(`localhost`, `127.0.0.1`, `::1`)만 허용합니다. 원격 호스트를 사용하려면 `allow_remote=True`를 명시해야 하며, MLX 클라이언트는 3xx 리다이렉트도 차단합니다.

Python 3.10–3.13을 CI에서 검증하며 기존 `PronunciationMapper` API와 CLI를 유지합니다.

다운로드 배지는 PSF의 공개 PyPI 통계를 사용하는 [pypistats](https://pypistats.org/)의 최근 월간 집계이며, 알려진 mirror를 제외하고 하루 한 번 갱신됩니다. 신규 package는 첫 집계 전까지 색인 대기 상태로 보일 수 있습니다.

## 왜 하이브리드인가

LLM에게 문장 전체를 자유롭게 다시 쓰게 하면 DB vocabulary 밖의 단어 생성, 대소문자·ID 훼손, 비용 증가, 재현성 저하가 생깁니다. V2는 모델의 권한을 의도적으로 줄입니다.

> **ASR text → 로컬 숫자·alias 정규화 → 자모/편집거리 top‑K → Foundry·Ollama·MLX의 candidate ID 선택 → 로컬 계약 검증 → `RewriteResult`**

Exact alias는 provider 호출 없이 적용합니다. 모델이 `keep`/`abstain`을 선택하면 원문을 보존하고, provider가 실패하거나 계약 밖 응답을 내면 명시한 deterministic fallback을 적용합니다.

핵심 불변식은 다음과 같습니다.

- 모델은 로컬에서 생성된 candidate ID만 선택할 수 있습니다.
- 최종 canonical term은 항상 `db_terms` 안에 있어야 합니다.
- 허용된 span 밖의 공백·구두점·텍스트는 보존합니다.
- `keep`과 `abstain`을 정상 결과로 취급합니다.
- provider 장애나 잘못된 JSON은 설정된 fallback으로 처리합니다.
- provider 간 자동 전환은 하지 않습니다. Azure에서 로컬 provider(Ollama·MLX)로 데이터를 보내는 정책은 사용자가 명시해야 합니다.

## 설치

기존 로컬 매퍼만 사용할 때:

```bash
python -m pip install pronunciation-mapper
```

Microsoft Foundry 기본 구성:

```bash
python -m pip install 'pronunciation-mapper[foundry]'
az login

export FOUNDRY_PROJECT_ENDPOINT='https://<account>.services.ai.azure.com/api/projects/<project>'
export FOUNDRY_MODEL='<deployment-name>'
```

`FOUNDRY_MODEL`은 catalog model ID가 아니라 Foundry의 **배포 이름**이며 Responses API structured output을 지원하는 배포여야 합니다. 로컬에서는 `DefaultAzureCredential`이 `az login` 세션을 사용하고, Azure 운영 환경에서는 Managed Identity credential 주입을 권장합니다.

`foundry` extra에 `openai` 패키지가 포함되지만 이는 `AIProjectClient.get_openai_client()`가 사용하는 Azure Responses 전송 클라이언트입니다. `OPENAI_API_KEY`나 OpenAI 계정은 필요하지 않습니다.

Ollama 옵션:

```bash
python -m pip install 'pronunciation-mapper[ollama]'
ollama pull qwen3.5:4b

export OLLAMA_HOST='http://localhost:11434'
export OLLAMA_MODEL='qwen3.5:4b'
```

Ollama 모델은 자동으로 pull하지 않습니다. structured output 품질과 한국어 고유명사 정확도는 모델마다 다르므로 이 저장소의 eval set으로 확인해야 합니다.

저장소를 수정하거나 전체 테스트를 실행하는 개발 환경은 source checkout에서 설치합니다.

```bash
python -m pip install -e '.[dev,foundry,ollama]'
```

## 빠른 시작

### 네트워크 없이 — V1 호환 API

```python
from pronunciation_mapper import PronunciationMapper

mapper = PronunciationMapper(
    ["customer", "server", "데이터베이스"],
    custom_mappings={"서버": "server"},
)

query = "커스터머,  서버에서 조회"
result = mapper.map_sentence(query)

print(f"입력: {query}")
print(f"출력: {result}")
```

실행 결과:

```text
입력: 커스터머,  서버에서 조회
출력: customer,  server에서 조회
```

### Microsoft Foundry — 기본

```python
import asyncio

from pronunciation_mapper import AgenticPronunciationMapper


async def main():
    async with AgenticPronunciationMapper(
        db_terms=["XPN36", "account_no", "transaction", "server", "log"],
        custom_mappings={
            "엑스피엔36": "XPN36",
            "어카운트넘버": "account_no",
            "서버": "server",
            "로그": "log",
        },
        # provider를 생략하면 azure가 기본입니다.
    ) as mapper:
        query = "엑스피엔36 서버에서 어카운트넘버 사삼삼오삼칠의 트랜잭숑 로그"
        result = await mapper.rewrite(query)

        print(f"입력: {query}")
        print(f"출력: {result.rewritten_text}")
        print(f"provider: {result.provider}")
        print(f"fallback: {result.fallback_used}")


asyncio.run(main())
```

실행 결과:

```text
입력: 엑스피엔36 서버에서 어카운트넘버 사삼삼오삼칠의 트랜잭숑 로그
출력: XPN36 server에서 account_no 433537의 transaction log
provider: azure-foundry
fallback: False
```

이 예제에서 exact mapping과 숫자 변환은 로컬에서 처리되고, 발음 후보인 `트랜잭숑 → transaction`은 Foundry가 후보 ID를 선택합니다. 모델이 `keep` 또는 `abstain`을 선택하면 해당 입력은 그대로 보존될 수 있습니다.

### 여러 문장을 제한된 동시성으로 처리

온라인 요청을 하나의 큰 prompt로 합치지 않고 문장별 `RewriteResult`와 실패 범위를 유지합니다. `max_concurrency`는 동시에 실행할 provider 요청 수이며 결과 순서는 입력 순서와 같습니다. 한 번에 받는 문장은 기본 256개까지이고 `max_batch_size`로 조절합니다.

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

성공적인 Foundry 판정의 출력 예시:

```text
트랜잭숑 로그 -> transaction log
커스터머 조회 -> customer 조회
서버 상태 -> server 상태
```

V1 로컬 API도 전체 입력을 먼저 검증하고 순서대로 처리하는 `map_sentences()`를 제공합니다.

```python
from pronunciation_mapper import PronunciationMapper

mapper = PronunciationMapper(
    ["customer", "server"],
    custom_mappings={"고객": "customer", "서버": "server"},
)
outputs = mapper.map_sentences(["고객 조회", "서버 상태"])
print(outputs)
```

```text
['customer 조회', 'server 상태']
```

### Ollama — 명시적 선택

```python
with AgenticPronunciationMapper(
    db_terms=["customer", "transaction", "server", "log"],
    custom_mappings={
        "서버": "server",
        "로그": "log",
    },
    provider="ollama",
    provider_options={"model": "qwen3.5:4b"},
) as mapper:
    query = "트랜잭숑 서버 로그"
    result = mapper.rewrite_sync(query)

    print(f"입력: {query}")
    print(f"출력: {result.rewritten_text}")
    print(f"provider: {result.provider}")
```

실행 결과 예시:

```text
입력: 트랜잭숑 서버 로그
출력: transaction server log
provider: ollama
```

모델의 `confidence`, 판단 근거, latency와 token usage는 실행마다 달라질 수 있습니다. 상세 정보가 필요하면 `result.to_dict()`를 출력하세요.

이미 event loop가 실행 중이면 `rewrite_sync()` 대신 `await rewrite()`를 사용해야 합니다.
factory가 만든 provider는 mapper context manager가 종료합니다. 직접 주입한 custom provider/client의 수명은 호출자가 관리합니다.

## 로컬 Ollama · Apple Silicon MLX 프리셋 (Qwen3.5 · Gemma 4)

v2.1.0은 로컬 추론을 바로 연결할 수 있는 4개의 내장 프리셋을 제공합니다. `pronunciation-mapper presets`로 목록을 확인할 수 있습니다.

| 프리셋 | Provider | 모델 | 기본 엔드포인트 | 비고 |
| --- | --- | --- | --- | --- |
| `ollama-qwen3.5` | `ollama` | `qwen3.5:4b` | `http://127.0.0.1:11434` | `pronunciation-mapper[ollama]` 필요 |
| `ollama-gemma4` | `ollama` | `gemma4:e4b` | `http://127.0.0.1:11434` | `pronunciation-mapper[ollama]` 필요 |
| `mlx-qwen3.5` | `mlx` | `mlx-community/Qwen3.5-4B-4bit` | `http://127.0.0.1:8080/v1` | stdlib HTTP, 추가 의존성 없음 (`mlx_lm.server` 대상) |
| `mlx-gemma4` | `mlx` | `mlx-community/gemma-4-e4b-it-4bit` | `http://127.0.0.1:8080/v1` | stdlib HTTP, 추가 의존성 없음 (`mlx_lm.server` 대상) |

두 provider 모두 SSRF 방지를 위해 기본적으로 loopback(`localhost`, `127.0.0.1`, `::1`) 엔드포인트만 허용합니다. 원격 호스트를 사용해야 한다면 `allow_remote=True`를 명시해야 하며, MLX 클라이언트는 3xx 리다이렉트도 차단합니다.

Python에서는 `provider_options={"preset": ...}` 또는 `create_provider(preset=...)`로 선택합니다.

```python
from pronunciation_mapper import AgenticPronunciationMapper
from pronunciation_mapper.v2 import create_provider

with AgenticPronunciationMapper(
    db_terms=["customer", "transaction", "server", "log"],
    custom_mappings={"서버": "server", "로그": "log"},
    provider_options={"preset": "mlx-qwen3.5"},
) as mapper:
    result = mapper.rewrite_sync("트랜잭숑 서버 로그")

# provider 인스턴스를 직접 구성할 때
ollama_provider = create_provider(preset="ollama-gemma4")
```

CLI 및 평가 실행 예시:

```bash
pronunciation-mapper presets
pronunciation-mapper rewrite '트랜잭숑 서버 로그' --preset mlx-qwen3.5

# 로컬 Ollama / Apple Silicon MLX 서버가 실행 중인 환경에서 평가
python evals/run_v2.py --preset ollama-qwen3.5
python evals/run_v2.py --preset mlx-gemma4
```

> **측정 정직성 안내 (Honest measurement disclosure)**
> 릴리스 검증 호스트에는 Ollama 및 `mlx_lm` 모델 가중치가 설치되어 있지 않아, 이 문서에는 라이브 Ollama/MLX 추론 지연 시간과 정확도 수치를 기재하지 않습니다. 로컬 프리셋 라우팅과 loopback SSRF 차단은 단위 테스트 및 로컬 loopback HTTP(`127.0.0.1`) 통합 테스트로 검증했으며, Ollama 또는 Apple Silicon 호스트에서 위 명령으로 실제 추론 결과를 직접 재현할 수 있습니다.

## MCP 서버 (`normalize_asr_query`) 및 에이전트 스킬 (`SKILL.md`)

순수 Python 표준 라이브러리만으로 구현한 JSON-RPC 2.0 stdio MCP 서버를 내장합니다. 추가 런타임 의존성이 없으며, `NDJSON`과 `Content-Length` 프레이밍을 자동 감지하고 `normalize_asr_query` 도구를 제공합니다. 에이전트가 도구 사용 시점과 입출력 계약을 일관되게 따를 수 있도록 이식 가능한 스킬 문서([`skills/pronunciation-mapper/SKILL.md`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md))도 함께 포함합니다.

실행 진입점은 세 가지 모두 동일하게 동작합니다.

```bash
pronunciation-mapper-mcp --vocab evals/vocabulary.json
pronunciation-mapper mcp --vocab evals/vocabulary.json
python -m pronunciation_mapper.mcp_server --vocab evals/vocabulary.json
```

### 3줄 연동 가이드

**Claude Code**

```bash
python -m pip install pronunciation-mapper
claude mcp add pronunciation-mapper -- pronunciation-mapper-mcp --vocab evals/vocabulary.json
# 에이전트 스킬 참고: https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md
```

**Codex CLI**

```bash
python -m pip install pronunciation-mapper
codex mcp add pronunciation-mapper -- pronunciation-mapper-mcp --vocab evals/vocabulary.json
# 에이전트 스킬 참고: https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md
```

**GitHub Copilot CLI**

1. `python -m pip install pronunciation-mapper`
2. `~/.copilot/mcp-config.json`에 아래 항목을 추가합니다.
   ```json
   {"mcpServers":{"pronunciation-mapper":{"command":"pronunciation-mapper-mcp","args":["--vocab","evals/vocabulary.json"]}}}
   ```
3. 에이전트 스킬은 [`skills/pronunciation-mapper/SKILL.md`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md)를 참조합니다.

## 대형 vocabulary와 Unicode

후보 거리 계산은 기존 normalized Levenshtein 의미를 유지하면서 RapidFuzz의 C++ 구현을 사용합니다. 반복 후보 조회는 기본 1,024개까지 메모리 LRU에 보관하며 mapping을 추가하면 자동으로 무효화됩니다. Provider 응답과 문장 전체는 cache하지 않지만, 정규화된 lexical token과 결정적 ranking은 LRU key/value로 process memory에 남습니다. 민감한 입력을 메모리에도 보관하지 않아야 하는 환경에서는 `candidate_cache_size=0`을 사용하세요.

```python
from pronunciation_mapper import PronunciationMapper

db_terms = ["customer", "transaction", "server"]
mapper = PronunciationMapper(db_terms, candidate_cache_size=2048)
mapper.rank_candidates("트랜잭숑")
mapper.rank_candidates("트랜잭숑")

print(mapper.candidate_cache_info())
mapper.clear_candidate_cache()
```

입력과 vocabulary는 기본적으로 Unicode NFC로 정규화해 분해형 한글도 같은 용어로 처리합니다. Fullwidth ASCII 등 compatibility 문자를 합치려면 `unicode_normalization="NFKC"`, 원문 code point를 그대로 유지하려면 `None`을 선택합니다. 이 옵션과 `candidate_cache_size`는 V1·V2 생성자에서 모두 사용할 수 있습니다. 구두점과 emoji는 제거하지 않습니다.

## 결과 계약

`rewrite()`는 문자열뿐 아니라 판단 근거와 운영 metadata를 포함한 `RewriteResult`를 반환합니다.

```python
result.rewritten_text   # 최종 검색 질의
result.provider         # local-deterministic / azure-foundry / ollama / mlx
result.model            # 실제 deployment/model 이름
result.fallback_used    # provider 실패 fallback 여부
result.decisions        # span별 candidate, action, confidence, reason, distance
result.latency_ms
result.usage             # provider가 제공한 token/시간 정보
result.diagnostics
```

`confidence`는 모델의 bounded decision confidence입니다. V1 tuple의 두 번째 값은 반대로 **0이 가장 좋은 편집 거리**이므로 서로 같은 값으로 취급하면 안 됩니다.

## 실패 정책

```python
AgenticPronunciationMapper(..., fallback_strategy="heuristic")  # 기본: V1 후보 적용
AgenticPronunciationMapper(..., fallback_strategy="original")   # 원문/숫자 정규화만 유지
AgenticPronunciationMapper(..., fallback_strategy="raise")      # provider 오류 전파
```

모델이 정상적으로 `keep` 또는 `abstain`을 선택한 경우는 provider 실패가 아니며 heuristic fallback을 적용하지 않습니다. confidence가 `minimum_confidence`보다 낮아도 원문을 보존합니다.
V2의 기본 heuristic fallback 거리는 `0.35`로 V1 기본값보다 보수적이며, `threshold=`를 명시하면 그 값을 사용합니다.

## 안전 한계와 숫자 처리

기본값은 입력 4,096자, lexical span 64개, token 256자까지입니다. `max_input_chars`, `max_spans`, `max_token_chars`로 조절할 수 있으며 초과 입력은 임의로 잘라 보내지 않고 거부합니다. Foundry transport는 timeout 30초, retry 1회, output 2,048 token으로 제한합니다. Ollama도 timeout 30초와 output 2,048 token 상한을 적용하고 thinking mode를 끕니다. Apple Silicon MLX 클라이언트 역시 timeout 30초와 output 2,048 token 상한을 적용하며, Ollama·MLX 모두 기본적으로 loopback(`localhost`, `127.0.0.1`, `::1`)만 허용합니다(`allow_remote=True`로 명시적 해제 가능, MLX는 3xx 리다이렉트 차단).

한글 숫자는 명백한 단위·counter(`일억 원`, `321번`) 또는 긴 번호 문맥만 결정적으로 바꿉니다. `일일이`, `사이사이`, `천만 다행`처럼 숫자와 모양이 같은 일반어는 보존합니다. 프로젝트별 짧은 ID나 숫자형 고유명사는 golden set과 명시적 mapping으로 관리하는 것이 안전합니다.

## CLI

V1 명령은 그대로 유지됩니다.

```bash
pronunciation-mapper map-word 커스터머
pronunciation-mapper map-sentence '그라운드에 있는 데이타베이스 확인'
pronunciation-mapper add-mapping 고객 customer --save
```

V2:

```bash
pronunciation-mapper rewrite \
  '엑스피엔36 서버에서 트랜잭숑 로그' \
  --db-terms examples/db_terms.json \
  --provider azure \
  --json

pronunciation-mapper rewrite '트랜잭숑 로그' \
  --provider ollama \
  --model qwen3.5:4b

pronunciation-mapper presets
pronunciation-mapper rewrite '트랜잭숑 로그' --preset mlx-qwen3.5
pronunciation-mapper mcp --vocab evals/vocabulary.json
```

DB 용어 파일은 문자열 배열 또는 `{"terms": [...]}` 형식을 지원합니다.

## 테스트와 평가

```bash
python -m unittest discover -v
python -m pytest -q

# 외부 provider 없이 deterministic fallback baseline
python evals/run_v2.py --provider offline

# 실제 환경에서 opt-in
python evals/run_v2.py --provider azure --concurrency 4
python evals/run_v2.py --provider ollama --concurrency 2
python evals/run_v2.py --preset ollama-qwen3.5
python evals/run_v2.py --preset mlx-gemma4
```

배포 전에는 최소한 exact accuracy, false rewrite rate, abstention 품질, latency, provider 실패율을 비교하세요. 자동 LLM judge보다 이 도메인의 golden mapping exact match를 1차 release gate로 두는 편이 적합합니다.

## 한국어 STT 보정 전·후 CER 및 키워드 정확도 실측 (`computing-Korean-STT-error-rates` 연계)

한국어 STT 오류율 평가 도구 [`computing-Korean-STT-error-rates`](https://github.com/hyeonsangjeon/computing-Korean-STT-error-rates)(`nlptutti`, 선택 extra `pronunciation-mapper[eval]`)와 연계해 보정 전(raw ASR)과 보정 후의 CER·WER·CRR 및 핵심 키워드 Precision/Recall/F1을 정량 측정할 수 있습니다.

아래 수치는 **외부 LLM 없이 결정적(offline) 경로만 실행한 실측 결과**입니다(측정 환경: Python `3.13.16`, Apple Silicon `arm64`, `nlptutti` `0.0.0.24`, 명령: `evals/run_stt_cer_eval.py --dataset all --provider offline` 및 `--provider v1`).

### Golden Set ([`evals/cases.jsonl`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/evals/cases.jsonl), 15문장: rewrite 9 / preserve 6, 키워드 9개)

| 지표 (V2 offline deterministic) | 보정 전 (Raw ASR) | 보정 후 | 변화 |
| --- | --- | --- | --- |
| Standard micro CER | `0.5102` | `0.0000` | `-100.0%` |
| Normalized micro CER | `0.5076` | `0.0000` | `-100.0%` |
| CRR | `0.4898` | `1.0000` | `+0.5102` |
| Standard micro WER | `0.3889` | `0.0000` | `-100.0%` |
| Keyword Precision | `1.0000` | `1.0000` | `0.0000` |
| Keyword Recall | `0.2857` | `1.0000` | `+0.7143` |
| Keyword F1 | `0.4444` | `1.0000` | `+0.5556` |

- Exact accuracy: `1.0000` (`15/15`), False-rewrite rate: `0.0000` (`0/6`), Latency: p50 `0.06ms` / p95 `0.20ms`

### Expanded Korean ASR DB-Term Benchmark ([`evals/stt_benchmark_cases.jsonl`](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/evals/stt_benchmark_cases.jsonl), 36문장: rewrite 26 / preserve 10, 키워드 33개)

| 지표 | 보정 전 (Raw ASR) | V2 offline (`fallback_threshold=0.35`) | V1 deterministic (`threshold=0.50`, 비교 참고) |
| --- | --- | --- | --- |
| Standard micro CER | `0.4878` | `0.0216` (`-95.6%`) | `0.0730` (`-85.0%`) |
| Normalized micro CER | `0.4872` | `0.0216` | — |
| CRR | `0.5122` | `0.9784` | — |
| Standard micro WER | `0.2816` | `0.0115` (`-95.9%`) | — |
| Keyword Precision | `1.0000` | `1.0000` | `0.8710` |
| Keyword Recall | `0.1852` | `0.9630` (`+0.7778`) | `1.0000` |
| Keyword F1 | `0.3125` | `0.9811` (`+0.6686`) | `0.9310` |
| Exact accuracy | — | `0.9444` (`34/36`) | — |
| False-rewrite rate | — | `0.0000` (`0/10`) | `0.3000` (`3/10`) |

- V2 offline Latency: p50 `0.16ms` / p95 `0.30ms`
- V1(`threshold=0.50`)은 키워드 Recall이 `1.0000`에 도달하지만 보존 문장 10개 중 3개(`0.3000`)에서 오교체가 발생해 Precision(`0.8710`)과 CER(`0.0730`)이 악화됩니다. 반면 V2는 보수적인 `fallback_threshold=0.35`로 오교체를 `0/10`(`0.0000`)으로 막고, 실제로 발음이 모호한 토큰만 bounded LLM 후보 선택에 남깁니다.

### 대형 Vocabulary(10,000 terms) 후보 탐색 벤치마크

`benchmarks/benchmark_candidates.py --terms 10000 --repeats 20` 기준 실측값:

- 인덱스 구축(index build): `19.758ms`
- 콜드 쿼리(cold query): `4.567ms`
- 캐시 적중 중앙값(cached median): `0.001ms`

### 재현 명령

```bash
python -m pip install 'pronunciation-mapper[eval]' && python evals/run_stt_cer_eval.py --dataset all --provider offline
```

V1 비교 측정은 위 명령에서 `--provider v1`으로 실행할 수 있습니다.

## 문서

- [PyPI 패키지](https://pypi.org/project/pronunciation-mapper/)
- [에이전트 스킬 (`SKILL.md`)](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/skills/pronunciation-mapper/SKILL.md)
- [한국어 STT CER/키워드 평가 스크립트](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/evals/run_stt_cer_eval.py)
- [확장 한국어 ASR DB 용어 벤치마크](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/evals/stt_benchmark_cases.jsonl)
- [computing-Korean-STT-error-rates (`nlptutti`)](https://github.com/hyeonsangjeon/computing-Korean-STT-error-rates)
- [문서와 기록 안내](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/README.md)
- [PyPI 릴리스 운영](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/PYPI_RELEASE.md)
- [변경 기록](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/CHANGELOG.md)
- [V2.0.1 릴리스 기록](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/releases/v2.0.1.md)
- [V2 아키텍처와 마이그레이션](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/V2_ARCHITECTURE.md)
- [유사 저장소 조사와 적용 기록](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/SIMILAR_REPOSITORY_REVIEW.md)
- [아키텍처 결정 기록](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/decisions/README.md)
- [GitHub Actions와 외부 tenant Foundry OIDC 설정](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/docs/CI_SETUP.md)
- [V2 eval dataset](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/evals/cases.jsonl)
- [환경 변수 예시](https://github.com/hyeonsangjeon/pronunciation-mapper/blob/main/.env.example)

## 라이선스

MIT
