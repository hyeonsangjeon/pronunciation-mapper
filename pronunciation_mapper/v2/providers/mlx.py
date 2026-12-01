"""Apple Silicon mlx_lm.server용 순수 stdlib OpenAI-compatible HTTP provider."""

import asyncio
import http.client
import json
import math
import os
from typing import Any
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from ..errors import (
    InvalidProviderOutputError,
    ProviderConfigurationError,
    ProviderError,
    ProviderUnavailableError,
)
from ..models import (
    DECISION_SCHEMA,
    DecisionRequest,
    ProviderResponse,
    parse_provider_payload,
)
from ..prompts import SYSTEM_INSTRUCTIONS
from .base import raise_classified_provider_error
from .presets import validate_local_endpoint


DEFAULT_MLX_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_MLX_MODEL = "mlx-community/Qwen3.5-4B-4bit"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """모든 3xx 리다이렉트를 차단해 리다이렉트 기반 SSRF 우회를 방지합니다."""

    def _reject_redirect(self, fp: Any, code: int) -> None:
        if fp is not None:
            close = getattr(fp, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # nosec B110
                    pass
        raise ProviderConfigurationError(
            f"MLX server returned an HTTP {code} redirect; "
            "redirects are disabled for loopback SSRF protection"
        )

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._reject_redirect(fp, code)

    def http_error_302(self, req, fp, code, msg, headers):
        self._reject_redirect(fp, code)

    http_error_300 = http_error_301 = http_error_303 = http_error_307 = (
        http_error_308
    ) = http_error_302


class MlxProvider:
    """로컬 ``mlx_lm.server`` OpenAI-compatible Chat Completions provider."""

    name = "mlx"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        host: str | None = None,
        model: str | None = None,
        timeout: float = 30.0,
        max_output_tokens: int = 2048,
        allow_remote: bool = False,
        max_response_bytes: int = 1_048_576,
        opener: Any | None = None,
    ):
        if base_url is not None:
            raw_endpoint = base_url
        elif host is not None:
            raw_endpoint = host
        else:
            raw_endpoint = (
                os.getenv("MLX_BASE_URL")
                or os.getenv("MLX_HOST")
                or DEFAULT_MLX_BASE_URL
            )

        self.allow_remote = bool(allow_remote)
        self.base_url = validate_local_endpoint(
            raw_endpoint,
            allow_remote=self.allow_remote,
            provider_name="MLX",
        )
        self.chat_completions_url = _build_chat_completions_url(self.base_url)
        self.model = model or os.getenv("MLX_MODEL") or DEFAULT_MLX_MODEL
        self.timeout = _positive_float(timeout, "timeout")
        self.max_output_tokens = _positive_int(max_output_tokens, "max_output_tokens")
        self.max_response_bytes = _positive_int(
            max_response_bytes, "max_response_bytes"
        )
        self._opener = opener

    async def decide(self, request: DecisionRequest) -> ProviderResponse:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ProviderConfigurationError("MLX model is missing; set MLX_MODEL")

        payload = json.dumps(
            request.to_provider_payload(), ensure_ascii=False, separators=(",", ":")
        )
        request_body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_INSTRUCTIONS},
                {"role": "user", "content": payload},
            ],
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
            "stream": False,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "pronunciation_decisions",
                    "strict": True,
                    "schema": DECISION_SCHEMA,
                },
            },
        }
        encoded_body = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
        http_request = urllib.request.Request(
            self.chat_completions_url,
            data=encoded_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )

        try:
            raw_bytes = await asyncio.to_thread(self._send_request, http_request)
        except ProviderError:
            raise
        except (TypeError, AssertionError):
            raise
        except urllib.error.HTTPError as error:
            status = error.code
            _close_quietly(error)
            if isinstance(status, int) and 300 <= status < 400:
                raise ProviderConfigurationError(
                    f"MLX server returned an HTTP {status} redirect; "
                    "redirects are disabled for loopback SSRF protection"
                ) from error
            if status in {400, 401, 403, 404, 422}:
                raise ProviderConfigurationError(
                    "MLX request was rejected by configuration or authorization "
                    f"(HTTP {status})"
                ) from error
            if status == 429 or (isinstance(status, int) and status >= 500):
                raise ProviderUnavailableError(
                    f"MLX is temporarily unavailable (HTTP {status})"
                ) from error
            raise ProviderUnavailableError(
                f"MLX request failed (HTTP {status})"
            ) from error
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            TimeoutError,
            asyncio.TimeoutError,
        ) as error:
            raise ProviderUnavailableError(
                f"MLX network request failed ({type(error).__name__})"
            ) from error
        except Exception as error:
            raise_classified_provider_error("MLX", error)

        try:
            envelope = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise InvalidProviderOutputError("MLX returned invalid JSON") from error

        content = _extract_message_content(envelope)
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as error:
            raise InvalidProviderOutputError(
                "MLX returned invalid JSON in message.content"
            ) from error

        usage = _extract_usage(envelope.get("usage"))
        return parse_provider_payload(
            parsed,
            provider=self.name,
            model=self.model,
            usage=usage,
        )

    def _send_request(self, http_request: urllib.request.Request) -> bytes:
        opener = self._opener if self._opener is not None else self._build_opener()
        with opener.open(http_request, timeout=self.timeout) as response:
            raw_bytes = response.read(self.max_response_bytes + 1)
        if len(raw_bytes) > self.max_response_bytes:
            raise InvalidProviderOutputError(
                f"MLX response exceeded max_response_bytes={self.max_response_bytes}"
            )
        return raw_bytes

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[urllib.request.BaseHandler] = [_NoRedirectHandler()]
        if not self.allow_remote:
            handlers.insert(0, urllib.request.ProxyHandler({}))
        return urllib.request.build_opener(*handlers)

    async def aclose(self) -> None:
        """No-op: stdlib urllib responses are opened and closed per request."""

    def close(self) -> None:
        """No-op: stdlib urllib responses are opened and closed per request."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> bool:
        await self.aclose()
        return False


def _build_chat_completions_url(base_url: str) -> str:
    path = urlsplit(base_url).path
    if path.endswith("/chat/completions"):
        return base_url
    if path.endswith("/v1"):
        return f"{base_url}/chat/completions"
    return f"{base_url}/v1/chat/completions"


def _extract_message_content(envelope: Any) -> str:
    if not isinstance(envelope, dict):
        raise InvalidProviderOutputError(
            "MLX response did not contain choices[0].message.content"
        )
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices:
        raise InvalidProviderOutputError(
            "MLX response did not contain choices[0].message.content"
        )
    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        raise InvalidProviderOutputError(
            "MLX response did not contain choices[0].message.content"
        )
    message = first_choice.get("message")
    if not isinstance(message, dict):
        raise InvalidProviderOutputError(
            "MLX response did not contain choices[0].message.content"
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise InvalidProviderOutputError(
            "MLX response did not contain choices[0].message.content"
        )
    return content


def _extract_usage(raw_usage: Any) -> dict[str, int | float | str | None]:
    if not isinstance(raw_usage, dict):
        return {}
    usage: dict[str, int | float | str | None] = {}
    for source_key, target_key in (
        ("prompt_tokens", "input_tokens"),
        ("completion_tokens", "output_tokens"),
        ("total_tokens", "total_tokens"),
    ):
        value = raw_usage.get(source_key)
        if not isinstance(value, bool) and isinstance(value, (int, float)):
            usage[target_key] = value
    return usage


def _positive_float(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        normalized = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{name} must be a positive finite number") from error
    if normalized <= 0 or not math.isfinite(normalized):
        raise ValueError(f"{name} must be a positive finite number")
    return normalized


def _positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _close_quietly(resource: Any) -> None:
    close = getattr(resource, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # nosec B110
            pass
