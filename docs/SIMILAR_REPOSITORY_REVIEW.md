# 유사 저장소 조사와 적용 기록

- 조사 기준일: 2026-08-13
- 목적: 한국어 ASR 고유명사 query rewriting의 정확도·처리량·운영 안전성을 높이되, DB vocabulary 밖 생성을 허용하지 않는 V2 경계를 유지한다.

## 결론

V2의 `발음 후보 검색 → bounded model decision → 로컬 검증` 구조는 유지한다. 자유형 multi-agent rewrite보다 이 문제에 맞고, 모델이 임의 replacement를 생성하지 못하게 하는 현재 안전 경계도 유효하다.

이번 개편에는 다음을 적용했다.

1. RapidFuzz의 C++ Levenshtein 구현으로 후보 거리 계산을 가속한다.
2. 반복 후보 조회는 정규화된 token을 key로 하는 크기 제한 LRU cache로 재사용하고 mapping 변경 시 무효화한다. 민감 환경에서는 이 cache를 끌 수 있다.
3. vocabulary와 mapping index를 immutable snapshot으로 한 번에 교체해 읽기와 갱신이 겹쳐도 partial index가 노출되지 않게 한다.
4. Foundry/Ollama 호출은 문장별 계약을 유지한 채 `rewrite_many()`에서 제한된 동시성으로 실행한다.
5. Foundry Responses의 terminal status를 출력 JSON보다 먼저 검증해 incomplete/failed 응답을 정상 결정으로 오인하지 않는다.
6. 짧은 canonical 문자열이 오탈자 안에 우연히 포함됐다는 이유만으로 후보 검색이 차단되는 문제를 수정한다.

## 조사 대상

| 프로젝트 | 확인한 패턴 | 이번 판단 |
| --- | --- | --- |
| [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz) | MIT, C++ 기반 edit distance와 collection matching | core dependency로 채택. 기존 normalized Levenshtein 결과의 동등성을 테스트한다. |
| [g2pK](https://github.com/Kyubyong/g2pK) | idiom → 영문 변환 → 형태 분석 → 숫자 → 음운 규칙의 단계형 한국어 G2P | 단계 분리 개념은 유효하지만 MeCab/NLTK를 기본 의존성으로 넣지 않는다. 선택형 backend는 후속 평가 대상으로 둔다. |
| [KSS G2P](https://github.com/hyunwoongko/kss) | 형태 분석 backend와 영문·숫자 변환 정책을 분리한 maintained G2P | optional pronunciation backend 후보. 현재 단순 Jamo baseline보다 golden set에서 개선될 때만 도입한다. |
| [NeMo Text Processing](https://github.com/NVIDIA/NeMo-text-processing/releases/tag/r1.2.0) | Korean ITN을 whitelist·전화번호·날짜·시간·수치 유형으로 분류 | Pynini 의존성은 도입하지 않는다. 숫자 규칙을 유형별 stage로 재설계하는 후속 근거로 사용한다. |
| [Whisper text normalizer](https://github.com/openai/whisper/blob/5f86d1d86363843179951550570367b37c5d6f78/whisper/normalizers/basic.py) | Unicode normalization과 symbol policy를 명시적으로 분리 | NFC 기본, NFKC 선택 정책을 도입하되 rewrite 대상이 아닌 구두점·emoji를 제거하지 않는다. |
| [sherpa-onnx hotwords](https://k2-fsa.github.io/sherpa/onnx/hotwords/index.html) | phrase별 context score를 갖는 trie 기반 biasing | 대형 vocabulary의 weighted term profile/trie를 위한 후속 후보. weight로 threshold를 우회하지 않는다. |
| [JiWER](https://github.com/jitsi/jiwer) | WER/MER/WIL과 alignment를 함께 계산 | eval dataset에 span별 정답 label을 먼저 추가한 뒤 진단 지표로 도입한다. exact match gate는 유지한다. |
| [QUITE](https://github.com/Yuyang-Song/QUITE) | feedback-aware agent, 검증 단계, batch 실행, 반복 상한 | SQL 최적화용 다중 agent를 그대로 가져오지 않는다. 이 저장소에는 bounded 단일 resolver와 평가·검증 분리가 더 적합하다. |
| [Haystack AsyncPipeline](https://docs.haystack.deepset.ai/docs/asyncpipeline) | 독립 작업의 제한 동시 실행 | 여러 문장을 한 prompt로 합치지 않고 semaphore로 문장별 실패 범위와 순서를 보존한다. |
| [Microsoft Foundry Responses API](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/responses-api) | project-scoped Responses, structured output, Entra 인증 | 기존 기본 provider를 유지하고 terminal response status 검증을 보강한다. |

## 로컬 감사에서 확인한 결함

### 짧은 canonical substring의 false block

기존 코드는 어떤 DB term이든 token 내부에 포함되면 token 전체의 fuzzy 후보 생성을 막았다. 따라서 vocabulary에 `a`가 있을 때 `tranzaction` 안의 `a` 때문에 `transaction` 후보가 생성되지 않았다. exact term, 조사 suffix, punctuation identifier 보호는 유지하되 1~2자의 소문자 term이 더 긴 lexical token 내부에 우연히 등장한 경우는 보호 범위로 보지 않는다.

### 갱신 중 partial index 공개

기존 `_refresh_indexes()`는 빈 dictionary를 instance에 먼저 할당한 뒤 채웠다. 한 thread가 mapping을 추가하는 동안 다른 thread가 후보를 읽으면 `dictionary changed size during iteration`이 발생할 수 있었다. 새 구현은 모든 파생 index를 local에서 완성한 뒤 하나의 immutable snapshot으로 게시한다.

### vocabulary 밖 mapping의 발음 오염

direct mapping은 canonical vocabulary 밖 target을 거부하면서도 발음 정규화는 그 target을 사용했다. 잘못된 mapping 하나가 정상 fuzzy 후보까지 없앨 수 있었으므로, 발음 alias도 target이 canonical vocabulary에 있을 때만 사용한다.

## 성능 기준

Apple Silicon의 이 저장소 개발 환경에서 합성 vocabulary 10,000개로 실행한 기준이다. 변경 전 순수 Python 후보 조회는 평균 약 192ms였다. 개편 후 전체 cold 후보 조회는 약 8.2ms, 같은 조회의 LRU hit 중앙값은 약 0.002ms였다. Cold path는 약 23배 빨라졌고 무작위 ASCII/Jamo pair에서 기존 거리 값과 동등했다.

이 수치는 일반적인 하드웨어 보장을 뜻하지 않는다. CI에는 불안정한 절대 시간 assertion 대신 거리 parity, cache hit/무효화, 대형 vocabulary benchmark script와 결과 형식을 검증한다.

## 보류한 항목

- NeMo/Pynini를 core에 직접 추가하지 않는다. 설치 크기와 플랫폼 제약이 현재 package의 범위를 넘는다.
- KSS/MeCab G2P를 기본값으로 바꾸지 않는다. domain golden set에서 정확도 개선과 latency를 먼저 확인한다.
- provider 응답은 기본 cache하지 않는다. deployment 이름이 같아도 모델이 바뀔 수 있고 확률적 결과와 장애를 고정할 위험이 있다.
- LLM이 새 후보나 replacement 문자열을 생성하게 하지 않는다.
- 대형 offline backfill용 Azure Global Batch와 online `rewrite_many()`를 같은 API로 취급하지 않는다.

## 후속 순서

1. eval case에 stable `expected_decisions`와 category tag를 추가한다.
2. candidate recall@K/MRR, WER/CER와 category slice를 진단 지표로 추가한다.
3. 전화번호·날짜·시간·소수·cardinal을 분리한 normalization stage와 trace event를 설계한다.
4. KSS pronunciation backend와 weighted term profile을 opt-in 실험으로 비교한다.
5. vocabulary가 수십만 단위가 되면 trie/BK-tree/ANN shortlist를 현재 exact·threshold 계약 앞단에 추가한다.
