"""Pure-stdlib JSON-RPC 2.0 MCP stdio server for pronunciation-mapper.

Supports both NDJSON (line-delimited JSON-RPC 2.0) and Content-Length framing
over raw binary stdio streams (``sys.stdin.buffer`` / ``sys.stdout.buffer``).
All diagnostics and errors are written strictly to ``sys.stderr``.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import ipaddress
import json
import math
import os
import sys
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal
from urllib.parse import urlsplit

from . import __version__
from .mapper import PronunciationMapper
from .utils import convert_korean_numbers_correctly
from .v2 import (
    AgenticPronunciationMapper,
    DecisionRequest,
    ProviderConfigurationError,
    ProviderResponse,
    ProviderUnavailableError,
    RewriteResult,
    UnsupportedProviderError,
    create_provider,
)
from .v2.errors import PronunciationMapperV2Error

SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-03-26", "2024-11-05"})
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAPPER_CACHE_SIZE = 16

VALID_MODES = frozenset({"offline", "v1", "v2"})
VALID_PROVIDERS = frozenset({"offline", "ollama", "mlx", "azure"})
LOCAL_PROVIDERS = frozenset({"ollama", "mlx", "mlx-lm", "apple-mlx", "local"})
VALID_FRAMINGS = frozenset({"auto", "ndjson", "content-length"})

FramingMode = Literal["auto", "ndjson", "content-length"]
WireFraming = Literal["ndjson", "content-length"]

TOOL_NAME = "normalize_asr_query"

ALLOWED_TOOL_ARGUMENTS = frozenset(
    {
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
)

NORMALIZE_ASR_QUERY_TOOL: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "Normalize a Korean ASR query into canonical database vocabulary terms "
        "using deterministic offline matching, V1 heuristics, or bounded V2 "
        "agentic candidate selection."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "Raw Korean ASR query or utterance to normalize.",
            },
            "db_terms": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Canonical database vocabulary terms. Falls back to the "
                    "server's configured vocabulary when omitted."
                ),
            },
            "custom_mappings": {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": (
                    "Optional alias-to-canonical-term overrides. Falls back to "
                    "the server's configured mappings when omitted."
                ),
            },
            "mode": {
                "type": "string",
                "enum": ["offline", "v1", "v2"],
                "default": "offline",
                "description": (
                    "Normalization mode: 'offline' (deterministic V2 fallback), "
                    "'v1' (PronunciationMapper), or 'v2' (bounded LLM provider)."
                ),
            },
            "provider": {
                "type": "string",
                "enum": ["offline", "ollama", "mlx", "azure"],
                "description": "Provider selection for v2 mode (or 'offline').",
            },
            "preset": {
                "type": "string",
                "description": "Optional provider preset name.",
            },
            "model": {
                "type": "string",
                "description": "Model or Foundry deployment name for v2 mode.",
            },
            "host": {
                "type": "string",
                "description": (
                    "Loopback host URL for local providers (ollama/mlx) or "
                    "HTTPS endpoint URL for azure."
                ),
            },
            "threshold": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": (
                    "Phonetic distance threshold in [0.0, 1.0] (lower is stricter)."
                ),
            },
            "include_candidates": {
                "type": "boolean",
                "default": True,
                "description": (
                    "Include bounded candidate span details in the structured output."
                ),
            },
        },
        "required": ["text"],
        "additionalProperties": False,
    },
}


class OfflineDeterministicProvider:
    """Internal provider that triggers V2's deterministic heuristic fallback."""

    name = "offline"
    model = ""

    async def decide(self, request: DecisionRequest) -> ProviderResponse:
        raise ProviderUnavailableError(
            "offline mode disables external LLM calls and uses deterministic fallback"
        )

    async def aclose(self) -> None:
        return None

    def close(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    """Immutable runtime defaults for the MCP server."""

    db_terms: tuple[str, ...] = ()
    custom_mappings: Mapping[str, str] = field(default_factory=dict)
    mode: str = "offline"
    provider: str | None = None
    preset: str | None = None
    model: str | None = None
    host: str | None = None
    threshold: float | None = None
    framing: FramingMode = "auto"

    def __post_init__(self) -> None:
        if not isinstance(self.custom_mappings, dict):
            object.__setattr__(self, "custom_mappings", dict(self.custom_mappings))


@dataclass(frozen=True, slots=True)
class _IncomingFrame:
    framing: WireFraming
    payload: bytes | None = None
    parse_error: str | None = None
    eof: bool = False


def _is_unit_interval_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return 0.0 <= float(value) <= 1.0


def validate_loopback_host(host: str) -> str:
    """Enforce that local provider hosts strictly target loopback over HTTP(S).

    Allows only ``http``/``https`` URLs targeting ``localhost``, ``127.0.0.1``,
    ``::1``, or any canonical IP literal whose ``is_loopback`` property is true.
    Rejects ``0.0.0.0``, ``169.254.169.254``, RFC1918 LAN addresses, external
    hostnames, credentials in URLs, non-HTTP schemes, and parser differentials.
    """
    if not isinstance(host, str) or not host:
        raise ValueError("host must be a non-empty URL string")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in host) or "\\" in host:
        raise ValueError("host must not contain whitespace, control characters, or backslashes")

    parsed = urlsplit(host)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"host scheme must be http or https, got '{parsed.scheme or 'none'}'")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("host URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("host URL must not contain query parameters or fragments")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"host URL contains an invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("host URL port must be between 1 and 65535")

    hostname = parsed.hostname
    if not hostname or "%" in hostname:
        raise ValueError("host URL must specify a valid loopback hostname or IP")

    if hostname.rstrip(".").lower() == "localhost":
        return host

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError as exc:
        raise ValueError(
            f"local provider host '{hostname}' is not a loopback address "
            "(allowed: localhost, 127.0.0.1, ::1, or loopback IP)"
        ) from exc

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        raise ValueError(
            f"local provider host '{hostname}' uses an IPv4-mapped IPv6 address"
        )
    if not ip.is_loopback:
        raise ValueError(
            f"local provider host '{hostname}' is not a loopback address"
        )
    return host


def validate_azure_endpoint(endpoint: str) -> str:
    """Validate that an Azure Foundry endpoint override is a safe HTTPS URL."""
    if not isinstance(endpoint, str) or not endpoint:
        raise ValueError("endpoint must be a non-empty HTTPS URL string")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in endpoint) or "\\" in endpoint:
        raise ValueError("endpoint must not contain whitespace, control characters, or backslashes")

    parsed = urlsplit(endpoint)
    if parsed.scheme.lower() != "https":
        raise ValueError("azure endpoint must use the https scheme")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("azure endpoint must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("azure endpoint must not contain query parameters or fragments")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"azure endpoint contains an invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("azure endpoint port must be between 1 and 65535")

    hostname = parsed.hostname
    if not hostname or "%" in hostname:
        raise ValueError("azure endpoint must specify a valid hostname")

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        host_lower = hostname.rstrip(".").lower()
        if host_lower == "localhost" or host_lower.endswith(".localhost"):
            raise ValueError("azure endpoint cannot target localhost")
        return endpoint

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
        or ip.is_multicast
    ):
        raise ValueError(f"azure endpoint cannot target non-public IP '{hostname}'")
    return endpoint


def load_vocabulary_file(
    path: str | os.PathLike[str],
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Load vocabulary JSON supporting a list or ``{"terms": [...], "mappings": {...}}``."""
    file_path = Path(path)
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read vocabulary file '{file_path}': {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON in vocabulary file '{file_path}': {exc.msg}"
        ) from exc

    if isinstance(data, list):
        terms = _validate_string_list(data, "vocabulary list")
        return tuple(dict.fromkeys(terms)), {}

    if isinstance(data, dict):
        if "terms" not in data:
            raise ValueError(
                f"Vocabulary object in '{file_path}' must contain a 'terms' list"
            )
        terms = _validate_string_list(data["terms"], "'terms'")
        raw_mappings = data.get("mappings", {})
        if raw_mappings is None:
            mappings: dict[str, str] = {}
        else:
            mappings = _validate_string_mapping(raw_mappings, "'mappings'")
        return tuple(dict.fromkeys(terms)), mappings

    raise ValueError(
        f"Vocabulary file '{file_path}' must be a JSON array or an object with 'terms'"
    )


def _validate_string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array of non-empty strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{label} must contain only non-empty strings")
        result.append(item)
    return result


def _validate_string_mapping(value: Any, label: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object mapping non-empty strings to strings")
    result: dict[str, str] = {}
    for key, val in value.items():
        if not isinstance(key, str) or not key or not isinstance(val, str) or not val:
            raise ValueError(f"{label} must contain only non-empty string key/value pairs")
        result[key] = val
    return result


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": result,
    }


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": code,
            "message": message,
        },
    }


def _tool_success(structured: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(structured, ensure_ascii=False),
            }
        ],
        "structuredContent": structured,
        "isError": False,
    }


def _tool_error(
    message: str,
    *,
    code: str = "validation_error",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": message, "code": code}
    if details:
        payload["details"] = details
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "structuredContent": payload,
        "isError": True,
    }


def _looks_like_header_line(line: bytes) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith((b"{", b"[")):
        return False
    if b":" not in stripped:
        return False
    name, _ = stripped.split(b":", 1)
    return name.strip().lower() in {b"content-length", b"content-type"}


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


MAX_HEADER_LINE_BYTES = 16 * 1024


def _read_bounded_line(stream: BinaryIO, limit: int) -> tuple[bytes, bool]:
    """Read a line up to ``limit`` bytes; returns ``(data, exceeded)``."""
    data = stream.readline(limit + 1)
    if len(data) > limit and not data.endswith(b"\n"):
        return data, True
    if len(data) > limit:
        return data, True
    return data, False


def _read_content_length_frame(
    stream: BinaryIO,
    first_line: bytes,
) -> _IncomingFrame:
    headers: dict[bytes, bytes] = {}
    header_error: str | None = None
    line: bytes | None = first_line

    while True:
        if line is None:
            line, exceeded = _read_bounded_line(stream, MAX_HEADER_LINE_BYTES)
            if exceeded:
                return _IncomingFrame(
                    framing="content-length",
                    parse_error=f"Header line exceeds maximum ({MAX_HEADER_LINE_BYTES} bytes)",
                    eof=True,
                )
            if not line:
                return _IncomingFrame(
                    framing="content-length",
                    parse_error="Unexpected EOF while reading headers",
                    eof=True,
                )
        if line in (b"\r\n", b"\n") or not line.strip():
            break
        if b":" not in line:
            header_error = "Malformed header line"
        else:
            raw_key, raw_value = line.split(b":", 1)
            key = raw_key.strip().lower()
            value = raw_value.strip()
            if key == b"content-length" and key in headers and headers[key] != value:
                header_error = "Conflicting Content-Length headers"
            else:
                headers[key] = value
        line = None

    if header_error is not None:
        return _IncomingFrame(
            framing="content-length", parse_error=header_error, eof=True
        )

    raw_length = headers.get(b"content-length")
    if raw_length is None:
        return _IncomingFrame(
            framing="content-length",
            parse_error="Missing Content-Length header",
            eof=True,
        )

    try:
        length_text = raw_length.decode("ascii")
        if not (length_text.isascii() and length_text.isdigit()):
            raise ValueError("Content-Length must be a non-negative integer")
        content_length = int(length_text)
    except (UnicodeDecodeError, ValueError):
        return _IncomingFrame(
            framing="content-length",
            parse_error="Invalid Content-Length header",
            eof=True,
        )

    if content_length > MAX_MESSAGE_BYTES:
        return _IncomingFrame(
            framing="content-length",
            parse_error=f"Content-Length exceeds maximum ({MAX_MESSAGE_BYTES} bytes)",
            eof=True,
        )

    payload = _read_exact(stream, content_length)
    if len(payload) < content_length:
        return _IncomingFrame(
            framing="content-length",
            parse_error="Unexpected EOF before reading full Content-Length payload",
            eof=True,
        )
    return _IncomingFrame(framing="content-length", payload=payload)


def _read_frame(stream: BinaryIO, framing: FramingMode) -> _IncomingFrame | None:
    line_limit = MAX_HEADER_LINE_BYTES if framing == "content-length" else MAX_MESSAGE_BYTES
    while True:
        first_line, exceeded = _read_bounded_line(stream, line_limit)
        if exceeded:
            err_framing: WireFraming = (
                "content-length" if framing == "content-length" else "ndjson"
            )
            return _IncomingFrame(
                framing=err_framing,
                parse_error=f"Message line exceeds maximum ({line_limit} bytes)",
                eof=True,
            )
        if not first_line:
            return None
        if not first_line.strip():
            continue
        break

    if framing == "ndjson":
        return _IncomingFrame(framing="ndjson", payload=first_line)
    if framing == "content-length":
        return _read_content_length_frame(stream, first_line)
    if _looks_like_header_line(first_line):
        return _read_content_length_frame(stream, first_line)
    return _IncomingFrame(framing="ndjson", payload=first_line)


def _write_frame(
    stream: BinaryIO,
    message: dict[str, Any],
    framing: WireFraming,
) -> None:
    payload = json.dumps(
        message,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii")
        stream.write(header + payload)
    else:
        stream.write(payload + b"\n")
    stream.flush()


async def _close_provider_async(provider: Any) -> None:
    if provider is None:
        return
    aclose = getattr(provider, "aclose", None)
    if callable(aclose):
        result = aclose()
        if inspect.isawaitable(result):
            await result
        return
    close = getattr(provider, "close", None)
    if callable(close):
        close()


class PronunciationMapperMCPServer:
    """Stdio JSON-RPC 2.0 MCP server exposing ``normalize_asr_query``."""

    def __init__(self, config: MCPServerConfig | None = None) -> None:
        self.config = config or MCPServerConfig()
        self._initialized = False
        self._offline_cache: OrderedDict[
            tuple[tuple[str, ...], tuple[tuple[str, str], ...], float | None],
            AgenticPronunciationMapper,
        ] = OrderedDict()
        self._v1_cache: OrderedDict[
            tuple[tuple[str, ...], tuple[tuple[str, str], ...], float | None],
            PronunciationMapper,
        ] = OrderedDict()

    def serve_stdio(self) -> int:
        return self.serve_streams(sys.stdin.buffer, sys.stdout.buffer)

    def serve_streams(
        self,
        in_stream: BinaryIO,
        out_stream: BinaryIO,
    ) -> int:
        active_framing: FramingMode = self.config.framing
        while True:
            frame = _read_frame(in_stream, active_framing)
            if frame is None:
                return 0

            if active_framing == "auto" and frame.framing == "content-length":
                active_framing = "content-length"

            response_framing: WireFraming = (
                frame.framing
                if self.config.framing == "auto"
                else self.config.framing
            )

            if frame.parse_error is not None:
                response: dict[str, Any] | None = _jsonrpc_error(
                    None,
                    JSONRPC_PARSE_ERROR,
                    f"Parse error: {frame.parse_error}",
                )
            else:
                assert frame.payload is not None
                response = self.handle_raw_payload(frame.payload)

            if response is not None:
                try:
                    _write_frame(out_stream, response, response_framing)
                except BrokenPipeError:
                    return 0

            if frame.eof:
                return 0

    def handle_raw_payload(self, payload: bytes) -> dict[str, Any] | None:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            return _jsonrpc_error(
                None,
                JSONRPC_PARSE_ERROR,
                f"Parse error: invalid UTF-8 ({exc})",
            )
        try:
            message = json.loads(text)
        except json.JSONDecodeError as exc:
            return _jsonrpc_error(
                None,
                JSONRPC_PARSE_ERROR,
                f"Parse error: invalid JSON ({exc.msg})",
            )
        return self.handle_message(message)

    def handle_message(self, message: Any) -> dict[str, Any] | None:
        return self._dispatch_message(message, run_async=asyncio.run)

    async def handle_message_async(self, message: Any) -> dict[str, Any] | None:
        validated = self._validate_envelope(message)
        if validated is None:
            return None
        if isinstance(validated, dict):
            return validated

        req_id, method, params = validated
        if method == "initialize":
            return _jsonrpc_result(req_id, self._handle_initialize(params))
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, self._handle_tools_list())
        if method == "tools/call":
            tool_params = self._parse_tools_call_params(req_id, params)
            if isinstance(tool_params, dict):
                return tool_params
            tool_name, arguments = tool_params
            result = await self._execute_tool_async(tool_name, arguments)
            return _jsonrpc_result(req_id, result)
        return _jsonrpc_error(
            req_id,
            JSONRPC_METHOD_NOT_FOUND,
            f"Method not found: {method}",
        )

    def _dispatch_message(
        self,
        message: Any,
        *,
        run_async: Any,
    ) -> dict[str, Any] | None:
        validated = self._validate_envelope(message)
        if validated is None:
            return None
        if isinstance(validated, dict):
            return validated

        req_id, method, params = validated
        if method == "initialize":
            return _jsonrpc_result(req_id, self._handle_initialize(params))
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return _jsonrpc_result(req_id, self._handle_tools_list())
        if method == "tools/call":
            tool_params = self._parse_tools_call_params(req_id, params)
            if isinstance(tool_params, dict):
                return tool_params
            tool_name, arguments = tool_params
            try:
                result = run_async(self._execute_tool_async(tool_name, arguments))
            except Exception as exc:  # pragma: no cover - defensive loop guard
                print(
                    f"[pronunciation-mapper-mcp] unexpected error in tools/call: {exc}",
                    file=sys.stderr,
                )
                result = _tool_error(f"Internal tool error: {exc}", code="internal_error")
            return _jsonrpc_result(req_id, result)
        return _jsonrpc_error(
            req_id,
            JSONRPC_METHOD_NOT_FOUND,
            f"Method not found: {method}",
        )

    def _validate_envelope(
        self,
        message: Any,
    ) -> dict[str, Any] | tuple[Any, str, dict[str, Any]] | None:
        if not isinstance(message, dict):
            return _jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: expected a JSON object",
            )

        has_id = "id" in message
        req_id = message.get("id")
        if has_id and (
            isinstance(req_id, bool)
            or not isinstance(req_id, (str, int, type(None)))
        ):
            return _jsonrpc_error(
                None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: 'id' must be a string, integer, or null",
            )

        if message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(
                req_id if has_id else None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: 'jsonrpc' must be '2.0'",
            )

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(
                req_id if has_id else None,
                JSONRPC_INVALID_REQUEST,
                "Invalid Request: 'method' must be a non-empty string",
            )

        if not has_id:
            if method == "notifications/initialized":
                self._initialized = True
            return None

        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            return _jsonrpc_error(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "Invalid params: expected a JSON object",
            )
        return req_id, method, {} if params is None else params

    @staticmethod
    def _parse_tools_call_params(
        req_id: Any,
        params: dict[str, Any],
    ) -> dict[str, Any] | tuple[str, dict[str, Any]]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "Invalid params: 'name' must be a non-empty string",
            )
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            return _jsonrpc_error(
                req_id,
                JSONRPC_INVALID_PARAMS,
                "Invalid params: 'arguments' must be an object",
            )
        return tool_name, arguments

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        client_version = params.get("protocolVersion")
        if (
            isinstance(client_version, str)
            and client_version in SUPPORTED_PROTOCOL_VERSIONS
        ):
            negotiated = client_version
        else:
            negotiated = DEFAULT_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {
                    "listChanged": False,
                }
            },
            "serverInfo": {
                "name": "pronunciation-mapper",
                "version": __version__,
            },
        }

    @staticmethod
    def _handle_tools_list() -> dict[str, Any]:
        return {
            "tools": [NORMALIZE_ASR_QUERY_TOOL],
        }

    async def _execute_tool_async(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if tool_name != TOOL_NAME:
            return _tool_error(
                f"Unknown tool: {tool_name}",
                code="unknown_tool",
            )
        try:
            return await self._normalize_asr_query(arguments)
        except Exception as exc:  # pragma: no cover - defensive guard
            print(
                f"[pronunciation-mapper-mcp] tool '{tool_name}' failed: {exc}",
                file=sys.stderr,
            )
            return _tool_error(str(exc), code="internal_error")

    async def _normalize_asr_query(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        unknown_keys = sorted(set(arguments) - ALLOWED_TOOL_ARGUMENTS)
        if unknown_keys:
            return _tool_error(
                f"Unexpected argument(s): {', '.join(unknown_keys)}",
                code="invalid_argument",
            )

        if "text" not in arguments or not isinstance(arguments["text"], str):
            return _tool_error(
                "'text' is required and must be a string",
                code="invalid_argument",
            )
        text = arguments["text"]

        # Resolve vocabulary and custom mappings with server default fallback.
        raw_db_terms = arguments.get("db_terms")
        if raw_db_terms is None:
            db_terms = list(self.config.db_terms)
        else:
            try:
                db_terms = _validate_string_list(raw_db_terms, "'db_terms'")
            except ValueError as exc:
                return _tool_error(str(exc), code="invalid_argument")

        if not db_terms:
            return _tool_error(
                "db_terms must not be empty; pass 'db_terms' or start the server "
                "with --vocab / --db-term",
                code="empty_vocabulary",
            )

        raw_custom_mappings = arguments.get("custom_mappings")
        if raw_custom_mappings is None:
            custom_mappings = dict(self.config.custom_mappings)
        else:
            try:
                call_mappings = _validate_string_mapping(
                    raw_custom_mappings, "'custom_mappings'"
                )
            except ValueError as exc:
                return _tool_error(str(exc), code="invalid_argument")
            if raw_db_terms is None:
                custom_mappings = {**self.config.custom_mappings, **call_mappings}
            else:
                custom_mappings = call_mappings

        # Validate mode.
        raw_mode = arguments.get("mode")
        mode = self.config.mode if raw_mode is None else raw_mode
        if not isinstance(mode, str) or mode not in VALID_MODES:
            return _tool_error(
                f"'mode' must be one of {sorted(VALID_MODES)}",
                code="invalid_argument",
            )

        # Validate provider.
        raw_provider = arguments.get("provider")
        if raw_provider is not None and (
            not isinstance(raw_provider, str) or raw_provider not in VALID_PROVIDERS
        ):
            return _tool_error(
                f"'provider' must be one of {sorted(VALID_PROVIDERS)}",
                code="invalid_argument",
            )

        # Validate optional string parameters.
        preset = self.config.preset
        if "preset" in arguments and arguments["preset"] is not None:
            if not isinstance(arguments["preset"], str) or not arguments["preset"].strip():
                return _tool_error(
                    "'preset' must be a non-empty string",
                    code="invalid_argument",
                )
            preset = arguments["preset"].strip()

        model = self.config.model
        if "model" in arguments and arguments["model"] is not None:
            if not isinstance(arguments["model"], str) or not arguments["model"].strip():
                return _tool_error(
                    "'model' must be a non-empty string",
                    code="invalid_argument",
                )
            model = arguments["model"].strip()

        host = self.config.host
        if "host" in arguments and arguments["host"] is not None:
            if not isinstance(arguments["host"], str) or not arguments["host"].strip():
                return _tool_error(
                    "'host' must be a non-empty string",
                    code="invalid_argument",
                )
            host = arguments["host"].strip()

        # Validate threshold.
        raw_threshold = arguments.get("threshold")
        threshold = self.config.threshold if raw_threshold is None else raw_threshold
        if threshold is not None:
            if not _is_unit_interval_number(threshold):
                return _tool_error(
                    "'threshold' must be a finite number between 0.0 and 1.0",
                    code="invalid_argument",
                )
            threshold = float(threshold)

        # Validate include_candidates.
        include_candidates = arguments.get("include_candidates", True)
        if not isinstance(include_candidates, bool):
            return _tool_error(
                "'include_candidates' must be a boolean",
                code="invalid_argument",
            )

        if mode == "v1":
            return self._run_v1(
                text=text,
                db_terms=db_terms,
                custom_mappings=custom_mappings,
                threshold=threshold,
                include_candidates=include_candidates,
            )

        if mode == "offline":
            return await self._run_offline(
                text=text,
                db_terms=db_terms,
                custom_mappings=custom_mappings,
                threshold=threshold,
                include_candidates=include_candidates,
                reported_mode="offline",
            )

        # mode == "v2"
        effective_provider = self._resolve_v2_provider(
            call_provider=raw_provider,
            host=host,
            preset=preset,
        )
        if effective_provider == "offline":
            return await self._run_offline(
                text=text,
                db_terms=db_terms,
                custom_mappings=custom_mappings,
                threshold=threshold,
                include_candidates=include_candidates,
                reported_mode="v2",
            )

        return await self._run_v2(
            text=text,
            db_terms=db_terms,
            custom_mappings=custom_mappings,
            provider_name=effective_provider,
            preset=preset,
            model=model,
            host=host,
            threshold=threshold,
            include_candidates=include_candidates,
        )

    def _resolve_v2_provider(
        self,
        *,
        call_provider: str | None,
        host: str | None,
        preset: str | None,
    ) -> str | None:
        if call_provider is not None:
            return call_provider
        if self.config.provider is not None:
            return self.config.provider
        if preset is not None:
            return None
        env_provider = os.getenv("PRONUNCIATION_MAPPER_PROVIDER")
        if env_provider and env_provider.strip():
            return env_provider.strip().lower().replace("_", "-")
        if host is not None:
            return "ollama"
        return "azure"

    def _get_v1_mapper(
        self,
        db_terms: list[str],
        custom_mappings: dict[str, str],
        threshold: float | None,
    ) -> PronunciationMapper:
        key = (
            tuple(db_terms),
            tuple(sorted(custom_mappings.items())),
            threshold,
        )
        cached = self._v1_cache.get(key)
        if cached is not None:
            self._v1_cache.move_to_end(key)
            return cached
        mapper = PronunciationMapper(
            db_terms,
            threshold=threshold,
            custom_mappings=custom_mappings,
        )
        self._v1_cache[key] = mapper
        if len(self._v1_cache) > MAPPER_CACHE_SIZE:
            self._v1_cache.popitem(last=False)
        return mapper

    def _get_offline_mapper(
        self,
        db_terms: list[str],
        custom_mappings: dict[str, str],
        threshold: float | None,
    ) -> AgenticPronunciationMapper:
        key = (
            tuple(db_terms),
            tuple(sorted(custom_mappings.items())),
            threshold,
        )
        cached = self._offline_cache.get(key)
        if cached is not None:
            self._offline_cache.move_to_end(key)
            return cached
        mapper = AgenticPronunciationMapper(
            db_terms,
            custom_mappings=custom_mappings,
            provider=OfflineDeterministicProvider(),
            threshold=threshold,
            fallback_strategy="heuristic",
        )
        self._offline_cache[key] = mapper
        if len(self._offline_cache) > MAPPER_CACHE_SIZE:
            self._offline_cache.popitem(last=False)
        return mapper

    def _run_v1(
        self,
        *,
        text: str,
        db_terms: list[str],
        custom_mappings: dict[str, str],
        threshold: float | None,
        include_candidates: bool,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            mapper = self._get_v1_mapper(db_terms, custom_mappings, threshold)
            normalized = convert_korean_numbers_correctly(
                mapper.normalize_unicode(text)
            )
            rewritten = mapper.map_sentence(text)
        except (ValueError, TypeError) as exc:
            return _tool_error(str(exc), code="validation_error")

        latency_ms = round((time.perf_counter() - started) * 1000, 3)
        structured: dict[str, Any] = {
            "original": text,
            "normalized": normalized,
            "rewritten": rewritten,
            "changed": rewritten != text,
            "mode": "v1",
            "provider": "v1-heuristic",
            "model": "",
            "fallback_used": False,
            "decisions": [],
            "latency_ms": latency_ms,
        }
        if include_candidates:
            structured["candidates"] = []
        return _tool_success(structured)

    async def _run_offline(
        self,
        *,
        text: str,
        db_terms: list[str],
        custom_mappings: dict[str, str],
        threshold: float | None,
        include_candidates: bool,
        reported_mode: str,
    ) -> dict[str, Any]:
        try:
            mapper = self._get_offline_mapper(db_terms, custom_mappings, threshold)
            result = await mapper.rewrite(text)
        except (ValueError, TypeError, PronunciationMapperV2Error) as exc:
            return _tool_error(str(exc), code="validation_error")

        structured = self._format_rewrite_result(
            result=result,
            mode=reported_mode,
            mapper=mapper,
            include_candidates=include_candidates,
        )
        return _tool_success(structured)

    async def _run_v2(
        self,
        *,
        text: str,
        db_terms: list[str],
        custom_mappings: dict[str, str],
        provider_name: str | None,
        preset: str | None,
        model: str | None,
        host: str | None,
        threshold: float | None,
        include_candidates: bool,
    ) -> dict[str, Any]:
        provider_options: dict[str, Any] = {}
        normalized_provider = (
            provider_name.lower().replace("_", "-")
            if isinstance(provider_name, str)
            else ""
        )

        if provider_name is None or normalized_provider in LOCAL_PROVIDERS:
            effective_host = host
            if effective_host is None:
                if normalized_provider in {"mlx", "mlx-lm", "apple-mlx"}:
                    env_host = (
                        os.getenv("MLX_BASE_URL")
                        or os.getenv("MLX_HOST")
                        or os.getenv("MLX_LM_HOST")
                    )
                elif normalized_provider in {"ollama", "local"}:
                    env_host = os.getenv("OLLAMA_HOST")
                else:
                    env_host = None
                if env_host and env_host.strip():
                    effective_host = env_host.strip()
            if effective_host is not None:
                try:
                    validate_loopback_host(effective_host)
                except ValueError as exc:
                    return _tool_error(str(exc), code="invalid_host")
                if host is not None:
                    provider_options["host"] = host
        elif normalized_provider in {"azure", "foundry", "azure-foundry", "microsoft-foundry"}:
            if host is not None:
                try:
                    validate_azure_endpoint(host)
                except ValueError as exc:
                    return _tool_error(str(exc), code="invalid_host")
                provider_options["endpoint"] = host

        if model is not None:
            provider_options["model"] = model
        if preset is not None:
            provider_options["preset"] = preset

        provider_instance: Any = None
        try:
            provider_instance = create_provider(provider_name, **provider_options)
            mapper = AgenticPronunciationMapper(
                db_terms,
                custom_mappings=custom_mappings,
                provider=provider_instance,
                threshold=threshold,
                fallback_strategy="heuristic",
            )
            result = await mapper.rewrite(text)
        except UnsupportedProviderError as exc:
            return _tool_error(str(exc), code="unsupported_provider")
        except ProviderConfigurationError as exc:
            return _tool_error(str(exc), code="provider_configuration_error")
        except TypeError as exc:
            return _tool_error(
                f"Provider '{provider_name or preset or 'default'}' rejected options: {exc}",
                code="provider_configuration_error",
            )
        except (PronunciationMapperV2Error, ValueError) as exc:
            return _tool_error(str(exc), code="provider_error")
        finally:
            await _close_provider_async(provider_instance)

        structured = self._format_rewrite_result(
            result=result,
            mode="v2",
            mapper=mapper,
            include_candidates=include_candidates,
        )
        return _tool_success(structured)

    @staticmethod
    def _format_rewrite_result(
        *,
        result: RewriteResult,
        mode: str,
        mapper: AgenticPronunciationMapper,
        include_candidates: bool,
    ) -> dict[str, Any]:
        structured: dict[str, Any] = {
            "original": result.original_text,
            "normalized": result.normalized_text,
            "rewritten": result.rewritten_text,
            "changed": result.rewritten_text != result.original_text,
            "mode": mode,
            "provider": result.provider,
            "model": result.model,
            "fallback_used": result.fallback_used,
            "decisions": [asdict(decision) for decision in result.decisions],
            "latency_ms": result.latency_ms,
        }
        if include_candidates:
            spans = mapper.candidate_generator.generate(result.normalized_text)
            structured["candidates"] = [span.to_dict() for span in spans]
        return structured


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pronunciation-mapper-mcp",
        description="Stdio MCP server exposing normalize_asr_query for Korean ASR normalization.",
    )
    parser.add_argument(
        "--vocab",
        help="Path to vocabulary JSON file (list of terms or {'terms': [...], 'mappings': {...}}).",
    )
    parser.add_argument(
        "--db-term",
        action="append",
        default=[],
        help="Canonical DB term to add to the default vocabulary (repeatable).",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_MODES),
        default="offline",
        help="Default normalization mode (default: offline).",
    )
    parser.add_argument(
        "--provider",
        choices=sorted(VALID_PROVIDERS),
        default=None,
        help="Default provider for v2 mode.",
    )
    parser.add_argument(
        "--preset",
        default=None,
        help="Default provider preset name for v2 mode.",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Default model or deployment name for v2 mode.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Default loopback host URL (ollama/mlx) or HTTPS endpoint (azure).",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=None,
        help="Default phonetic distance threshold in [0.0, 1.0].",
    )
    parser.add_argument(
        "--framing",
        choices=["auto", "ndjson", "content-length"],
        default="auto",
        help="Stdio wire framing mode (default: auto).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    terms: list[str] = []
    mappings: dict[str, str] = {}

    if args.vocab:
        try:
            vocab_terms, vocab_mappings = load_vocabulary_file(args.vocab)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        terms.extend(vocab_terms)
        mappings.update(vocab_mappings)

    for term in args.db_term:
        if not isinstance(term, str) or not term:
            print("Error: --db-term must be a non-empty string", file=sys.stderr)
            return 2
        terms.append(term)

    if args.threshold is not None and not _is_unit_interval_number(args.threshold):
        print(
            "Error: --threshold must be a finite number between 0.0 and 1.0",
            file=sys.stderr,
        )
        return 2

    if args.host is not None and args.provider in LOCAL_PROVIDERS:
        try:
            validate_loopback_host(args.host)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    config = MCPServerConfig(
        db_terms=tuple(dict.fromkeys(terms)),
        custom_mappings=mappings,
        mode=args.mode,
        provider=args.provider,
        preset=args.preset,
        model=args.model,
        host=args.host,
        threshold=args.threshold,
        framing=args.framing,
    )
    server = PronunciationMapperMCPServer(config)
    try:
        return server.serve_stdio()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
