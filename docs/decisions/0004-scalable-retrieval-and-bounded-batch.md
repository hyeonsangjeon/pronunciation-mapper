# 0004. 결정적 후보 검색 가속과 bounded batch

- 상태: Accepted
- 결정일: 2026-08-13

## 배경

V2는 모델에 전달할 top-K 후보를 만들기 위해 모든 canonical term과 alias의 발음 거리를 계산한다. 기존 순수 Python Levenshtein은 10,000개 규모 vocabulary에서 단일 token 조회가 약 192ms였고, 반복 문장은 provider 호출도 직렬로 수행했다. Mapping 갱신 중 파생 index를 in-place로 채워 동시 읽기가 partial 상태를 볼 가능성도 있었다.

성능 때문에 후보 수나 검증을 줄이면 bounded agent의 안전성과 candidate recall을 훼손한다. 온라인 문장 여러 개를 하나의 prompt에 합치면 token budget, span ID, 개인정보와 실패 범위가 함께 커진다.

## 결정

- normalized Levenshtein 의미와 tie ordering은 유지하고 거리 계산 구현만 RapidFuzz로 교체한다.
- 정규화된 lexical token과 결정적인 후보 ranking을 bounded in-memory LRU의 key/value로 저장한다. Provider 응답과 문장 전체는 저장하지 않으며, 민감 환경은 `candidate_cache_size=0`으로 cache를 끈다.
- Mapping 또는 vocabulary가 바뀌면 후보 cache를 즉시 비운다.
- 모든 파생 index는 immutable snapshot으로 완성한 뒤 한 번에 게시한다.
- Bulk mapping은 전체 입력을 먼저 검증하고 index를 한 번만 재구축한다.
- `rewrite_many()`는 문장별 `rewrite()` 계약을 유지하고 semaphore로 동시 요청 수를 제한한다.
- Batch 중 하나가 예상 밖 예외를 내면 아직 끝나지 않은 sibling task를 취소하고 drain한다.
- Eval runner도 같은 batch API를 사용하고 concurrency를 report metadata에 기록한다.
- Foundry 응답은 `completed` status만 파싱한다. incomplete/failed/cancelled 등은 로컬 fallback 정책이 처리할 provider 오류로 분류한다.

## 결과

- 후보와 threshold 의미를 바꾸지 않고 대형 vocabulary의 CPU 비용을 줄인다.
- 반복 token은 network 결과가 아닌 결정적 로컬 계산만 재사용한다.
- Mapping 갱신과 조회가 겹쳐도 partial dictionary iteration을 피한다.
- 여러 요청의 입력 순서와 문장별 trace/fallback 결과가 유지된다.
- `asyncio.to_thread()`로 이미 시작된 Foundry HTTP 호출은 Python task 취소만으로 중단되지 않을 수 있다. Async transport lifecycle은 별도 결정으로 다룬다.
- Azure Global Batch는 장시간 offline backfill용이며 이 online batch API와 분리한다.
