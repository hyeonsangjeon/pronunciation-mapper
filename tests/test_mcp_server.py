"""End-to-end subprocess and unit tests for pronunciation_mapper.mcp_server."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pronunciation_mapper import __version__
from pronunciation_mapper.mcp_server import (
    JSONRPC_INVALID_PARAMS,
    JSONRPC_INVALID_REQUEST,
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCPServerConfig,
    PronunciationMapperMCPServer,
    validate_loopback_host,
)
from pronunciation_mapper.v2 import (
    DecisionAction,
    ProviderConfigurationError,
    ProviderResponse,
    ProviderSelection,
    ReasonCode,
    UnsupportedProviderError,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
VOCAB_PATH = REPO_ROOT / "evals" / "vocabulary.json"
SKILL_PATH = REPO_ROOT / "skills" / "pronunciation-mapper" / "SKILL.md"

REQUIRED_STRUCTURED_FIELDS = {
    "original",
    "normalized",
    "rewritten",
    "changed",
    "mode",
    "provider",
    "model",
    "fallback_used",
    "decisions",
    "latency_ms",
}


def _spawn_server(*extra_args: str) -> subprocess.Popen[bytes]:
    cmd = [sys.executable, "-m", "pronunciation_mapper.mcp_server", *extra_args]
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
    )


def _send_ndjson(proc: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def _recv_ndjson(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line, "Expected NDJSON response line, got EOF"
    assert line.endswith(b"\n"), f"NDJSON frame must terminate with newline: {line!r}"
    return json.loads(line.decode("utf-8"))


def _send_content_length(
    proc: subprocess.Popen[bytes],
    message: dict[str, Any],
    *,
    header_name: str = "Content-Length",
    extra_headers: list[str] | None = None,
) -> int:
    assert proc.stdin is not None
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    lines = list(extra_headers or [])
    lines.append(f"{header_name}: {len(payload)}")
    header = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
    proc.stdin.write(header + payload)
    proc.stdin.flush()
    return len(payload)


def _recv_content_length(proc: subprocess.Popen[bytes]) -> tuple[dict[str, Any], bytes, int]:
    assert proc.stdout is not None
    headers: dict[str, str] = {}
    while True:
        line = proc.stdout.readline()
        assert line, "Expected Content-Length header line, got EOF"
        if line in (b"\r\n", b"\n"):
            break
        assert b":" in line, f"Malformed header line on stdout: {line!r}"
        key, value = line.decode("ascii").split(":", 1)
        headers[key.strip().lower()] = value.strip()

    assert "content-length" in headers, f"Missing Content-Length header in {headers}"
    declared_length = int(headers["content-length"])
    payload = proc.stdout.read(declared_length)
    assert len(payload) == declared_length, (
        f"Expected {declared_length} bytes, received {len(payload)}"
    )
    return json.loads(payload.decode("utf-8")), payload, declared_length


def _shutdown_and_assert_clean(proc: subprocess.Popen[bytes]) -> bytes:
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None
    proc.stdin.close()
    trailing_stdout = proc.stdout.read()
    stderr_bytes = proc.stderr.read()
    returncode = proc.wait(timeout=10)
    assert trailing_stdout == b"", (
        f"Unexpected non-JSON-RPC noise on stdout: {trailing_stdout!r}"
    )
    assert returncode == 0, (
        f"Server exited with {returncode}; stderr={stderr_bytes.decode('utf-8', 'replace')}"
    )
    return stderr_bytes


def test_e2e_lifecycle_and_ndjson_rewrite_and_preserve() -> None:
    proc = _spawn_server("--vocab", str(VOCAB_PATH))
    try:
        # 1. initialize (negotiates 2025-03-26)
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        init_resp = _recv_ndjson(proc)
        assert init_resp["jsonrpc"] == "2.0"
        assert init_resp["id"] == 1
        assert init_resp["result"] == {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": "pronunciation-mapper",
                "version": __version__,
            },
        }

        # Protocol version negotiation: 2024-11-05 echoed, unknown falls back to 2025-03-26
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
        )
        assert _recv_ndjson(proc)["result"]["protocolVersion"] == "2024-11-05"

        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "initialize",
                "params": {"protocolVersion": "1999-01-01"},
            },
        )
        assert _recv_ndjson(proc)["result"]["protocolVersion"] == "2025-03-26"

        # 2. notifications/initialized (must produce NO response)
        _send_ndjson(
            proc,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

        # 3. ping (proves notification emitted nothing before ping response)
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
        ping_resp = _recv_ndjson(proc)
        assert ping_resp == {"jsonrpc": "2.0", "id": 4, "result": {}}

        # 4. tools/list
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
        list_resp = _recv_ndjson(proc)
        tools = list_resp["result"]["tools"]
        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "normalize_asr_query"
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert schema["required"] == ["text"]
        expected_props = {
            "text",
            "db_terms",
            "custom_mappings",
            "mode",
            "provider",
            "preset",
            "model",
            "host",
            "threshold",
            "include_candidates",
        }
        assert set(schema["properties"].keys()) == expected_props
        assert schema["properties"]["mode"]["enum"] == ["offline", "v1", "v2"]
        assert schema["properties"]["mode"]["default"] == "offline"
        assert schema["properties"]["provider"]["enum"] == [
            "offline",
            "ollama",
            "mlx",
            "azure",
        ]
        assert schema["properties"]["include_candidates"]["default"] is True

        # 5. tools/call rewrite case ("트랜잭숑 로그" -> "transaction log")
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {"text": "트랜잭숑 로그"},
                },
            },
        )
        rewrite_resp = _recv_ndjson(proc)
        result = rewrite_resp["result"]
        assert result["isError"] is False
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "text"

        structured = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == structured
        assert REQUIRED_STRUCTURED_FIELDS.issubset(structured.keys())
        assert structured["original"] == "트랜잭숑 로그"
        assert structured["normalized"] == "트랜잭숑 로그"
        assert structured["rewritten"] == "transaction log"
        assert structured["changed"] is True
        assert structured["mode"] == "offline"
        assert structured["fallback_used"] is True
        assert isinstance(structured["decisions"], list)
        assert len(structured["decisions"]) >= 2
        assert isinstance(structured["latency_ms"], (int, float))
        assert structured["latency_ms"] >= 0
        assert "candidates" in structured

        # 6. tools/call preserve case ("오늘 날씨 알려줘" -> unchanged) with include_candidates=False
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {
                        "text": "오늘 날씨 알려줘",
                        "include_candidates": False,
                    },
                },
            },
        )
        preserve_resp = _recv_ndjson(proc)
        preserve_result = preserve_resp["result"]
        assert preserve_result["isError"] is False
        preserve_data = preserve_result["structuredContent"]
        assert preserve_data["original"] == "오늘 날씨 알려줘"
        assert preserve_data["rewritten"] == "오늘 날씨 알려줘"
        assert preserve_data["changed"] is False
        assert "candidates" not in preserve_data

        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_e2e_content_length_framing_multibyte_korean() -> None:
    proc = _spawn_server("--vocab", str(VOCAB_PATH))
    try:
        # Send initialize with mixed-case header + extra Content-Type header
        _send_content_length(
            proc,
            {
                "jsonrpc": "2.0",
                "id": "init-cl",
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            header_name="cOnTeNt-LeNgTh",
            extra_headers=["Content-Type: application/vscode-jsonrpc; charset=utf-8"],
        )
        init_resp, init_raw, init_len = _recv_content_length(proc)
        assert init_resp["id"] == "init-cl"
        assert len(init_raw) == init_len

        # Send notification in Content-Length framing (no response expected)
        _send_content_length(
            proc,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

        # Send multi-byte Korean ASR rewrite request in Content-Length framing
        req_msg = {
            "jsonrpc": "2.0",
            "id": "ko-1",
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {"text": "트랜잭숑 로그"},
            },
        }
        sent_bytes = _send_content_length(proc, req_msg)
        sent_chars = len(json.dumps(req_msg, ensure_ascii=False, separators=(",", ":")))
        assert sent_bytes > sent_chars  # Verify multi-byte UTF-8 request framing

        resp, raw_payload, declared_len = _recv_content_length(proc)
        decoded_text = raw_payload.decode("utf-8")
        assert len(raw_payload) == declared_len
        assert len(raw_payload) > len(decoded_text)  # Multi-byte UTF-8 response byte length
        assert resp["id"] == "ko-1"
        assert resp["result"]["isError"] is False
        assert resp["result"]["structuredContent"]["rewritten"] == "transaction log"
        assert resp["result"]["structuredContent"]["changed"] is True

        # Follow-up preserve case in same Content-Length session
        _send_content_length(
            proc,
            {
                "jsonrpc": "2.0",
                "id": "ko-2",
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {"text": "오늘 날씨 알려줘"},
                },
            },
        )
        resp2, raw2, len2 = _recv_content_length(proc)
        assert len(raw2) == len2
        assert len(raw2) > len(raw2.decode("utf-8"))
        assert resp2["result"]["structuredContent"]["rewritten"] == "오늘 날씨 알려줘"
        assert resp2["result"]["structuredContent"]["changed"] is False

        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_e2e_inline_vocab_and_custom_mappings_without_vocab_flag() -> None:
    proc = _spawn_server()
    try:
        # Without --vocab and without db_terms -> isError=True
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {"text": "알파 쿼리"},
                },
            },
        )
        empty_resp = _recv_ndjson(proc)
        assert empty_resp["result"]["isError"] is True

        # Inline db_terms + custom_mappings works without --vocab
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {
                        "text": "알파베타 상태",
                        "db_terms": ["alpha", "beta"],
                        "custom_mappings": {"알파": "alpha", "베타": "beta"},
                    },
                },
            },
        )
        inline_resp = _recv_ndjson(proc)
        assert inline_resp["result"]["isError"] is False
        data = inline_resp["result"]["structuredContent"]
        assert data["rewritten"] == "alpha beta 상태"
        assert data["changed"] is True

        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_e2e_repeatable_db_term_and_v1_mode() -> None:
    proc = _spawn_server("--vocab", str(VOCAB_PATH), "--db-term", "order_id")
    try:
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {
                        "text": "트랜잭숑 로그",
                        "mode": "v1",
                    },
                },
            },
        )
        resp = _recv_ndjson(proc)
        assert resp["result"]["isError"] is False
        data = resp["result"]["structuredContent"]
        assert REQUIRED_STRUCTURED_FIELDS.issubset(data.keys())
        assert data["original"] == "트랜잭숑 로그"
        assert data["normalized"] == "트랜잭숑 로그"
        assert data["rewritten"] == "transaction log"
        assert data["changed"] is True
        assert data["mode"] == "v1"
        assert data["fallback_used"] is False
        assert data["decisions"] == []
        assert data["latency_ms"] >= 0

        # Verify spoken number normalization in v1 mode
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {
                        "text": "어카운트넘버 사삼삼오삼칠 조회",
                        "mode": "v1",
                    },
                },
            },
        )
        num_resp = _recv_ndjson(proc)
        num_data = num_resp["result"]["structuredContent"]
        assert num_data["normalized"] == "어카운트넘버 433537 조회"
        assert num_data["rewritten"] == "account_no 433537 조회"
        assert num_data["changed"] is True

        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_e2e_error_handling_and_ssrf_rejection() -> None:
    proc = _spawn_server("--vocab", str(VOCAB_PATH))
    try:
        assert proc.stdin is not None

        # 1. Malformed JSON -> -32700 parse error
        proc.stdin.write(b"{not valid json\n")
        proc.stdin.flush()
        parse_err = _recv_ndjson(proc)
        assert parse_err["error"]["code"] == JSONRPC_PARSE_ERROR
        assert parse_err["id"] is None

        # 2. Invalid request (non-object) -> -32600
        proc.stdin.write(b"[1, 2, 3]\n")
        proc.stdin.flush()
        inv_req = _recv_ndjson(proc)
        assert inv_req["error"]["code"] == JSONRPC_INVALID_REQUEST

        # 3. Unknown method -> -32601
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 10, "method": "resources/list"})
        unknown_method = _recv_ndjson(proc)
        assert unknown_method["id"] == 10
        assert unknown_method["error"]["code"] == JSONRPC_METHOD_NOT_FOUND

        # 4. Invalid params on tools/call -> -32602
        _send_ndjson(
            proc,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {}},
        )
        inv_params = _recv_ndjson(proc)
        assert inv_params["id"] == 11
        assert inv_params["error"]["code"] == JSONRPC_INVALID_PARAMS

        # 5. Unknown tool -> isError=True
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "no_such_tool", "arguments": {}},
            },
        )
        unknown_tool = _recv_ndjson(proc)
        assert unknown_tool["id"] == 12
        assert unknown_tool["result"]["isError"] is True

        # 6. Missing text -> isError=True
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "normalize_asr_query", "arguments": {}},
            },
        )
        missing_text = _recv_ndjson(proc)
        assert missing_text["result"]["isError"] is True

        # 7. Empty db_terms override -> isError=True
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 14,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {"text": "트랜잭숑", "db_terms": []},
                },
            },
        )
        empty_vocab = _recv_ndjson(proc)
        assert empty_vocab["result"]["isError"] is True

        # 8. Non-loopback SSRF host rejected in mode="v2" (ollama, mlx, and omitted provider)
        for req_id, provider_args in (
            (15, {"provider": "ollama"}),
            (16, {"provider": "mlx"}),
            (17, {}),
        ):
            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {
                        "name": "normalize_asr_query",
                        "arguments": {
                            "text": "트랜잭숑 로그",
                            "mode": "v2",
                            "host": "http://169.254.169.254/latest/meta-data",
                            **provider_args,
                        },
                    },
                },
            )
            ssrf_resp = _recv_ndjson(proc)
            assert ssrf_resp["id"] == req_id
            assert ssrf_resp["result"]["isError"] is True
            assert ssrf_resp["result"]["structuredContent"]["code"] == "invalid_host"

        # 9. Server is still alive and responsive after all errors
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 18, "method": "ping"})
        assert _recv_ndjson(proc) == {"jsonrpc": "2.0", "id": 18, "result": {}}

        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.parametrize(
    "valid_host",
    [
        "http://localhost:11434",
        "https://localhost:8443",
        "http://LOCALHOST:11434",
        "http://127.0.0.1:11434",
        "https://127.0.0.1:8080/v1",
        "http://127.0.0.2:11434",
        "http://[::1]:11434",
        "https://[::1]:8080/v1",
    ],
)
def test_validate_loopback_host_accepts_loopback(valid_host: str) -> None:
    assert validate_loopback_host(valid_host) == valid_host


@pytest.mark.parametrize(
    "invalid_host",
    [
        "",
        "http://0.0.0.0:11434",
        "http://[::]:11434",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1:11434",
        "http://172.16.0.1:11434",
        "http://192.168.1.10:11434",
        "http://example.com:11434",
        "http://localhost.evil.com:11434",
        "http://user:pass@localhost:11434",
        "http://localhost@evil.com:11434",
        "http://@127.0.0.1:11434",
        "file:///etc/passwd",
        "ftp://127.0.0.1/model",
        "localhost:11434",
        "http://127.1:11434",
        "http://0177.0.0.1:11434",
        "http://2130706433:11434",
        "http://[::ffff:169.254.169.254]:80",
        "http://[::ffff:127.0.0.1]:11434",
        "http://127.0.0.1:11434?x=1",
        "http://127.0.0.1:11434#frag",
        "http://127.0.0.1:11434\r\nX-Injected: 1",
    ],
)
def test_validate_loopback_host_rejects_non_loopback_and_ssrf(invalid_host: str) -> None:
    with pytest.raises(ValueError):
        validate_loopback_host(invalid_host)


def test_v2_provider_options_and_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_calls: list[tuple[str, dict[str, Any]]] = []
    closed_flag = {"closed": False}

    class FakeLocalProvider:
        name = "ollama"
        model = "fake-local"

        async def decide(self, request):
            selections = tuple(
                ProviderSelection(
                    span_id=span.id,
                    action=DecisionAction.REPLACE,
                    candidate_id=span.candidates[0].id,
                    confidence=0.95,
                    reason_code=ReasonCode.CONTEXT,
                )
                for span in request.spans
            )
            return ProviderResponse(selections, self.name, self.model, {})

        async def aclose(self) -> None:
            closed_flag["closed"] = True

        def close(self) -> None:
            closed_flag["closed"] = True

    def fake_create_provider(name: str | None = None, **kwargs: Any):
        captured_calls.append((name or "", dict(kwargs)))
        if name == "mlx" and kwargs.get("preset") == "bad-preset":
            raise ProviderConfigurationError("unknown preset: bad-preset")
        if name == "mlx" and "preset" not in kwargs:
            raise UnsupportedProviderError("mlx not installed")
        return FakeLocalProvider()

    monkeypatch.setattr(
        "pronunciation_mapper.mcp_server.create_provider", fake_create_provider
    )

    server = PronunciationMapperMCPServer(
        MCPServerConfig(
            db_terms=("transaction", "log"),
            custom_mappings={"로그": "log"},
        )
    )

    # SSRF host must be rejected BEFORE create_provider is called
    ssrf_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑 로그",
                    "mode": "v2",
                    "provider": "ollama",
                    "host": "http://169.254.169.254/latest/meta-data",
                },
            },
        }
    )
    assert ssrf_resp is not None
    assert ssrf_resp["result"]["isError"] is True
    assert captured_calls == []

    # Without preset -> preset must NOT be passed in provider_options
    ok_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑 로그",
                    "mode": "v2",
                    "provider": "ollama",
                    "host": "http://127.0.0.1:11434",
                    "model": "qwen3.5:4b",
                },
            },
        }
    )
    assert ok_resp is not None
    assert ok_resp["result"]["isError"] is False
    assert ok_resp["result"]["structuredContent"]["rewritten"] == "transaction log"
    assert closed_flag["closed"] is True
    assert captured_calls[-1] == (
        "ollama",
        {"host": "http://127.0.0.1:11434", "model": "qwen3.5:4b"},
    )

    # UnsupportedProviderError -> isError=True
    unsupported_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑 로그",
                    "mode": "v2",
                    "provider": "mlx",
                    "host": "http://127.0.0.1:8080",
                },
            },
        }
    )
    assert unsupported_resp is not None
    assert unsupported_resp["result"]["isError"] is True
    assert unsupported_resp["result"]["structuredContent"]["code"] == "unsupported_provider"

    # ProviderConfigurationError with preset forwarded -> isError=True
    config_err_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑 로그",
                    "mode": "v2",
                    "provider": "mlx",
                    "host": "http://127.0.0.1:8080",
                    "preset": "bad-preset",
                },
            },
        }
    )
    assert config_err_resp is not None
    assert config_err_resp["result"]["isError"] is True
    assert (
        config_err_resp["result"]["structuredContent"]["code"]
        == "provider_configuration_error"
    )
    assert captured_calls[-1] == (
        "mlx",
        {"host": "http://127.0.0.1:8080", "preset": "bad-preset"},
    )

    # Preset without explicit provider passes name=None so create_provider infers it
    preset_only_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑 로그",
                    "mode": "v2",
                    "preset": "mlx-qwen3.5-4b",
                },
            },
        }
    )
    assert preset_only_resp is not None
    assert preset_only_resp["result"]["isError"] is False
    assert captured_calls[-1] == ("", {"preset": "mlx-qwen3.5-4b"})


def test_cli_help_and_list_vocab_file(tmp_path: Path) -> None:
    help_run = subprocess.run(
        [sys.executable, "-m", "pronunciation_mapper.mcp_server", "--help"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert help_run.returncode == 0
    for flag in (
        "--vocab",
        "--db-term",
        "--mode",
        "--provider",
        "--preset",
        "--model",
        "--host",
        "--threshold",
        "--framing",
    ):
        assert flag in help_run.stdout

    # List-format --vocab JSON file works end-to-end
    list_vocab = tmp_path / "terms.json"
    list_vocab.write_text(json.dumps(["transaction", "log"]), encoding="utf-8")

    proc = _spawn_server("--vocab", str(list_vocab), "--framing", "content-length")
    try:
        _send_content_length(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "normalize_asr_query",
                    "arguments": {"text": "트랜잭숑 로그"},
                },
            },
        )
        resp, raw, declared = _recv_content_length(proc)
        assert len(raw) == declared
        assert resp["result"]["isError"] is False
        assert resp["result"]["structuredContent"]["rewritten"] == "transaction log"
        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_skill_markdown_has_frontmatter_and_no_broken_links() -> None:
    text = SKILL_PATH.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: pronunciation-mapper" in text
    assert "normalize_asr_query" in text
    # Zero relative or root-absolute markdown links
    markdown_links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", text)
    for target in markdown_links:
        assert target.startswith(("https://", "http://")), (
            f"Unexpected relative or root-absolute link in SKILL.md: {target}"
        )


def test_content_length_framing_errors_halt_without_desync_and_env_ssrf_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    # 1. Malformed Content-Length header returns -32700 and terminates cleanly
    #    without misinterpreting trailing bytes as a new frame.
    proc = _spawn_server("--vocab", str(VOCAB_PATH), "--framing", "content-length")
    try:
        assert proc.stdin is not None
        proc.stdin.write(
            b'Content-Length: not-a-number\r\n\r\n{"jsonrpc":"2.0","id":99,"method":"ping"}\n'
        )
        proc.stdin.flush()
        err_resp, raw, declared = _recv_content_length(proc)
        assert len(raw) == declared
        assert err_resp["error"]["code"] == JSONRPC_PARSE_ERROR
        assert err_resp["id"] is None
        _shutdown_and_assert_clean(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # 2. Content-Length exceeding MAX_MESSAGE_BYTES in auto mode must NOT
    #    execute trailing payload bytes as NDJSON.
    server = PronunciationMapperMCPServer(
        MCPServerConfig(db_terms=("transaction",))
    )
    in_buf = io.BytesIO(
        b'Content-Length: 16777217\r\n\r\n{"jsonrpc":"2.0","id":42,"method":"ping"}\n'
    )
    out_buf = io.BytesIO()
    assert server.serve_streams(in_buf, out_buf) == 0
    written = out_buf.getvalue()
    assert written.startswith(b"Content-Length:")
    assert b'"id":42' not in written
    assert b"-32700" in written

    # 3. Non-loopback OLLAMA_HOST in environment is rejected before create_provider
    monkeypatch.setenv("OLLAMA_HOST", "http://169.254.169.254/latest/meta-data")
    called = []
    monkeypatch.setattr(
        "pronunciation_mapper.mcp_server.create_provider",
        lambda *args, **kwargs: called.append((args, kwargs)),
    )
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑",
                    "mode": "v2",
                    "provider": "ollama",
                },
            },
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is True
    assert resp["result"]["structuredContent"]["code"] == "invalid_host"
    assert called == []


@pytest.mark.parametrize("alias", ["mlx-lm", "apple-mlx"])
def test_mlx_env_provider_aliases_enforce_ssrf_and_forward_host(
    monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    monkeypatch.setenv("PRONUNCIATION_MAPPER_PROVIDER", alias)
    captured: list[tuple[Any, dict[str, Any]]] = []

    def fake_create_provider(name: str | None = None, **kwargs: Any):
        captured.append((name, dict(kwargs)))
        raise UnsupportedProviderError("stopped after validation")

    monkeypatch.setattr(
        "pronunciation_mapper.mcp_server.create_provider", fake_create_provider
    )
    server = PronunciationMapperMCPServer(
        MCPServerConfig(db_terms=("transaction",))
    )

    ssrf_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑",
                    "mode": "v2",
                    "host": "http://169.254.169.254/latest/meta-data",
                },
            },
        }
    )
    assert ssrf_resp is not None
    assert ssrf_resp["result"]["isError"] is True
    assert ssrf_resp["result"]["structuredContent"]["code"] == "invalid_host"
    assert captured == []

    loopback_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "normalize_asr_query",
                "arguments": {
                    "text": "트랜잭숑",
                    "mode": "v2",
                    "host": "http://127.0.0.1:8080/v1",
                },
            },
        }
    )
    assert loopback_resp is not None
    assert captured == [(alias, {"host": "http://127.0.0.1:8080/v1"})]


def test_validate_endpoints_reject_port_zero_localhost_subdomains_and_cgnat() -> None:
    from pronunciation_mapper.mcp_server import validate_azure_endpoint

    with pytest.raises(ValueError):
        validate_loopback_host("http://127.0.0.1:0")
    assert validate_loopback_host("http://localhost.:11434") == "http://localhost.:11434"

    for bad_azure in (
        "https://localhost.:443/api",
        "https://sub.localhost/api",
        "https://100.64.0.1/api",
        "https://[::ffff:100.64.0.1]/api",
        "https://example.com:0/api",
    ):
        with pytest.raises(ValueError):
            validate_azure_endpoint(bad_azure)
