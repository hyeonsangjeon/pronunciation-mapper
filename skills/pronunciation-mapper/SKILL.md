---
name: pronunciation-mapper
description: Normalize Korean ASR queries and speech-transcribed domain terms into canonical database vocabulary via the normalize_asr_query MCP tool. Use when mapping Korean phonetic misrecognitions, alias variants, or spoken Korean numbers to exact DB/schema identifiers.
---

# Pronunciation Mapper (`normalize_asr_query`)

Use the `normalize_asr_query` MCP tool to rewrite Korean speech-to-text (ASR) queries into exact canonical terms from a bounded database vocabulary while preserving Korean particles, spacing, punctuation, and ordinary non-vocabulary words.

## When to Use / Do Not Use

**When to Use**
- Normalizing Korean ASR queries containing phonetic typos of technical or domain terms (for example, `트랜잭숑 로그` -> `transaction log`).
- Mapping known Korean phonetic aliases to canonical identifiers (for example, `커스터머 조회` -> `customer 조회`, `엑스피엔36 서버에서 조회` -> `XPN36 server에서 조회`).
- Converting spoken Korean numbers embedded in queries (for example, `어카운트넘버 사삼삼오삼칠 조회` -> `account_no 433537 조회`).
- Running bounded query normalization before SQL generation, search execution, or RAG retrieval.

**Do Not Use**
- General Korean grammar correction, proofreading, or translation outside a target vocabulary.
- Open-ended query expansion or creative rewriting that invents terms not present in `db_terms`.
- Queries where no canonical vocabulary (`db_terms` or server `--vocab`) exists.

## Tool Contract (`normalize_asr_query`)

### Inputs

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `text` | `string` | Yes | — | Raw Korean ASR utterance or query to normalize. |
| `db_terms` | `string[]` | No | Server `--vocab` / `--db-term` | Canonical target vocabulary. Returns `isError: true` if empty after fallback. |
| `custom_mappings` | `Record<string, string>` | No | Server `--vocab` mappings | Optional alias-to-canonical overrides (`{"커스터머": "customer"}`). |
| `mode` | `"offline" \| "v1" \| "v2"` | No | `"offline"` | `offline`: deterministic V2 fallback; `v1`: `PronunciationMapper`; `v2`: bounded LLM decision agent. |
| `provider` | `"offline" \| "ollama" \| "mlx" \| "azure"` | No | Server default | Provider used when `mode="v2"`. |
| `preset` | `string` | No | Server default | Optional local model preset name for `mode="v2"`. |
| `model` | `string` | No | Server default | Model name (Ollama/MLX) or deployment name (Azure Foundry). |
| `host` | `string` | No | Server default | Loopback URL for `ollama`/`mlx`, or HTTPS endpoint for `azure`. |
| `threshold` | `number` (`0.0`–`1.0`) | No | Engine default | Phonetic distance cutoff (lower is stricter). |
| `include_candidates` | `boolean` | No | `true` | Include per-span bounded candidates in `structuredContent`. |

### Output (`structuredContent` & `content[0].text` JSON)

| Field | Type | Description |
| --- | --- | --- |
| `original` | `string` | Original input `text`. |
| `normalized` | `string` | Unicode- and Korean-number-normalized intermediate text. |
| `rewritten` | `string` | Final normalized query using only canonical `db_terms` (or unchanged source spans). |
| `changed` | `boolean` | `true` if `rewritten !== original`, else `false`. |
| `mode` | `string` | Executed mode (`"offline"`, `"v1"`, or `"v2"`). |
| `provider` | `string` | Provider or deterministic resolver that produced the output. |
| `model` | `string` | Model identifier used (empty string for offline/v1). |
| `fallback_used` | `boolean` | `true` when heuristic fallback ran instead of a live LLM decision. |
| `decisions` | `object[]` | Per-span decision trace (`span_id`, `source`, `replacement`, `action`, `confidence`, `reason_code`, `candidate_id`, `distance`). |
| `latency_ms` | `number` | End-to-end normalization latency in milliseconds. |
| `candidates` | `object[]` | Present when `include_candidates` is `true`; bounded candidate spans considered locally. |

Domain and validation errors (missing `text`, empty vocabulary, unknown tool, invalid host, unsupported provider) return MCP tool results with `isError: true` and a structured JSON error body.

### Example

```json
{
  "name": "normalize_asr_query",
  "arguments": {
    "text": "트랜잭숑 로그",
    "mode": "offline"
  }
}
```

```json
{
  "original": "트랜잭숑 로그",
  "normalized": "트랜잭숑 로그",
  "rewritten": "transaction log",
  "changed": true,
  "mode": "offline",
  "provider": "offline",
  "model": "",
  "fallback_used": true,
  "decisions": [
    {
      "span_id": "s0",
      "source": "트랜잭숑",
      "replacement": "transaction",
      "action": "replace",
      "confidence": 0.857143,
      "reason_code": "phonetic",
      "candidate_id": "s0:c0",
      "distance": 0.142857
    },
    {
      "span_id": "s1",
      "source": "로그",
      "replacement": "log",
      "action": "replace",
      "confidence": 1.0,
      "reason_code": "alias",
      "candidate_id": "s1:c0",
      "distance": 0.0
    }
  ],
  "latency_ms": 0.42
}
```

## 3-Line Setup Guides

Use `pronunciation-mapper-mcp` (when installed as a console script) or `python -m pronunciation_mapper.mcp_server` with `--vocab <path-to-vocabulary.json>` (or repeatable `--db-term`).

### Claude Code

```bash
pip install pronunciation-mapper
claude mcp add pronunciation-mapper -- python -m pronunciation_mapper.mcp_server --vocab vocabulary.json
# Or with console script: claude mcp add pronunciation-mapper -- pronunciation-mapper-mcp --vocab vocabulary.json
```

### Codex CLI

```bash
pip install pronunciation-mapper
codex mcp add pronunciation-mapper -- python -m pronunciation_mapper.mcp_server --vocab vocabulary.json
# Or with console script: codex mcp add pronunciation-mapper -- pronunciation-mapper-mcp --vocab vocabulary.json
```

### GitHub Copilot CLI

Add to `~/.copilot/mcp-config.json` (or run `/mcp add` with the same command):

```json
{"mcpServers":{"pronunciation-mapper":{"command":"python","args":["-m","pronunciation_mapper.mcp_server","--vocab","vocabulary.json"]}}}
```

Replace `"command": "python", "args": ["-m", "pronunciation_mapper.mcp_server", ...]` with `"command": "pronunciation-mapper-mcp", "args": ["--vocab", "vocabulary.json"]` when using the installed console script.

## Safety & Guardrails

- **Bounded DB vocabulary**: Every replacement is strictly constrained to canonical entries in `db_terms` (preserving attached Korean particles, spacing, and punctuation). Ordinary text without matching terms is left untouched, and empty vocabularies fail safely with `isError: true`.
- **Loopback-only local LLM**: In `mode="v2"`, local providers (`ollama`, `mlx`) enforce `http`/`https` loopback hosts (`localhost`, `127.0.0.1`, `::1`, or `ip.is_loopback`) before provider initialization. Unspecified (`0.0.0.0`, `::`), cloud metadata (`169.254.169.254`), RFC1918 LAN, external hosts, credentials-in-URL, and non-HTTP schemes are rejected with `isError: true`.
- **Deterministic offline fallback**: Default `mode="offline"` runs entirely locally with zero network calls or API keys, returning full bounded decision traces. In `mode="v2"`, provider unavailability falls back deterministically to local heuristics without silently routing data between cloud and local providers.
