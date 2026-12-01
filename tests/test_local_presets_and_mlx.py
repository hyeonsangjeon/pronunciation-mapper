import dataclasses
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import threading
import unittest
from unittest.mock import patch

from pronunciation_mapper.v2 import (
    AgenticPronunciationMapper,
    Candidate,
    CandidateSpan,
    DecisionProvider,
    DecisionRequest,
    InvalidProviderOutputError,
    LOCAL_PRESETS,
    LocalPreset,
    MlxProvider,
    OllamaProvider,
    ProviderConfigurationError,
    ProviderUnavailableError,
    create_provider,
    get_local_preset,
    list_local_presets,
    validate_local_endpoint,
)
from pronunciation_mapper.v2.models import DECISION_SCHEMA
from pronunciation_mapper.v2.prompts import SYSTEM_INSTRUCTIONS


DECISION_PAYLOAD = {
    "decisions": [
        {
            "span_id": "s0",
            "action": "replace",
            "candidate_id": "s0:c0",
            "confidence": 0.92,
            "reason_code": "context",
        }
    ]
}


def request_fixture() -> DecisionRequest:
    candidate = Candidate("s0:c0", "transaction", ("transaction",), 0.2, "phonetic")
    span = CandidateSpan("s0", 0, 5, "트랜잭숑", (candidate,))
    return DecisionRequest("트랜잭숑", (span,))


class _LocalTestServer:
    """Thread-safe local loopback HTTP server bound to an ephemeral port."""

    def __init__(self, handler_fn):
        self.requests: list[dict] = []
        self._handler_fn = handler_fn
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length else b""
                parent.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": raw_body,
                    }
                )
                status, headers, body = parent._handler_fn(self.path, raw_body)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                parent.requests.append(
                    {
                        "method": "GET",
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": b"",
                    }
                )
                status, headers, body = parent._handler_fn(self.path, b"")
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/v1"

    @property
    def root_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        return False


class TestLocalPresetsAndFactory(unittest.TestCase):
    def test_registry_contains_four_expected_presets(self):
        presets = list_local_presets()
        self.assertEqual(len(presets), 4)
        self.assertEqual(
            set(LOCAL_PRESETS),
            {"ollama-qwen3.5", "ollama-gemma4", "mlx-qwen3.5", "mlx-gemma4"},
        )

        expected = {
            "ollama-qwen3.5": ("ollama", "qwen3.5:4b", "http://127.0.0.1:11434", "qwen3.5"),
            "ollama-gemma4": ("ollama", "gemma4:e4b", "http://127.0.0.1:11434", "gemma4"),
            "mlx-qwen3.5": (
                "mlx",
                "mlx-community/Qwen3.5-4B-4bit",
                "http://127.0.0.1:8080/v1",
                "qwen3.5",
            ),
            "mlx-gemma4": (
                "mlx",
                "mlx-community/gemma-4-e4b-it-4bit",
                "http://127.0.0.1:8080/v1",
                "gemma4",
            ),
        }
        for name, (provider, model, base_url, family) in expected.items():
            with self.subTest(preset=name):
                preset = get_local_preset(name)
                self.assertIsInstance(preset, LocalPreset)
                self.assertEqual(preset.name, name)
                self.assertEqual(preset.provider, provider)
                self.assertEqual(preset.model, model)
                self.assertEqual(preset.base_url, base_url)
                self.assertEqual(preset.family, family)
                self.assertTrue(preset.description)
                self.assertTrue(preset.serve_command)
                self.assertTrue(preset.eval_command)
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    preset.model = "mutated"  # type: ignore[misc]

    def test_get_local_preset_normalizes_case_and_underscores(self):
        self.assertEqual(get_local_preset("MLX_QWEN3.5").name, "mlx-qwen3.5")
        self.assertEqual(get_local_preset("Ollama_Gemma4").name, "ollama-gemma4")
        self.assertEqual(get_local_preset("  mlx-gemma4  ").name, "mlx-gemma4")

    def test_unknown_preset_raises_listing_valid_names(self):
        for bad_name in ("unknown-preset", "", "   "):
            with self.subTest(name=bad_name):
                with self.assertRaises(ProviderConfigurationError) as raised:
                    get_local_preset(bad_name)
                message = str(raised.exception)
                for valid in LOCAL_PRESETS:
                    self.assertIn(valid, message)

    def test_factory_creates_providers_for_all_presets(self):
        ollama_qwen = create_provider(preset="ollama-qwen3.5")
        self.assertIsInstance(ollama_qwen, OllamaProvider)
        self.assertEqual(ollama_qwen.model, "qwen3.5:4b")
        self.assertEqual(ollama_qwen.host, "http://127.0.0.1:11434")

        ollama_gemma = create_provider(preset="ollama-gemma4")
        self.assertIsInstance(ollama_gemma, OllamaProvider)
        self.assertEqual(ollama_gemma.model, "gemma4:e4b")
        self.assertEqual(ollama_gemma.host, "http://127.0.0.1:11434")

        mlx_qwen = create_provider(preset="mlx-qwen3.5")
        self.assertIsInstance(mlx_qwen, MlxProvider)
        self.assertIsInstance(mlx_qwen, DecisionProvider)
        self.assertEqual(mlx_qwen.model, "mlx-community/Qwen3.5-4B-4bit")
        self.assertEqual(mlx_qwen.base_url, "http://127.0.0.1:8080/v1")

        mlx_gemma = create_provider(preset="mlx-gemma4")
        self.assertIsInstance(mlx_gemma, MlxProvider)
        self.assertEqual(mlx_gemma.model, "mlx-community/gemma-4-e4b-it-4bit")
        self.assertEqual(mlx_gemma.base_url, "http://127.0.0.1:8080/v1")

    def test_factory_supports_mlx_aliases_and_overrides(self):
        for alias in ("mlx", "mlx-lm", "apple-mlx", "MLX_LM", "apple_mlx"):
            with self.subTest(alias=alias):
                provider = create_provider(alias)
                self.assertIsInstance(provider, MlxProvider)

        ollama_override = create_provider(
            "local",
            preset="ollama-qwen3.5",
            model="qwen3.5:9b",
            host="http://localhost:11435/",
        )
        self.assertIsInstance(ollama_override, OllamaProvider)
        self.assertEqual(ollama_override.model, "qwen3.5:9b")
        self.assertEqual(ollama_override.host, "http://localhost:11435")

        mlx_host_override = create_provider(
            "mlx-lm",
            preset="mlx-qwen3.5",
            model="custom/model",
            host="http://127.0.0.1:9090",
        )
        self.assertIsInstance(mlx_host_override, MlxProvider)
        self.assertEqual(mlx_host_override.model, "custom/model")
        self.assertEqual(mlx_host_override.base_url, "http://127.0.0.1:9090")
        self.assertEqual(
            mlx_host_override.chat_completions_url,
            "http://127.0.0.1:9090/v1/chat/completions",
        )

        mlx_base_url_override = create_provider(
            "apple-mlx",
            preset="mlx-gemma4",
            base_url="http://[::1]:8088/v1/",
        )
        self.assertIsInstance(mlx_base_url_override, MlxProvider)
        self.assertEqual(mlx_base_url_override.base_url, "http://[::1]:8088/v1")

    def test_factory_rejects_provider_and_preset_conflict(self):
        conflicts = (
            ("ollama", "mlx-qwen3.5"),
            ("local", "mlx-gemma4"),
            ("mlx", "ollama-qwen3.5"),
            ("mlx-lm", "ollama-gemma4"),
            ("azure", "ollama-qwen3.5"),
            ("foundry", "mlx-qwen3.5"),
            ("openai", "mlx-qwen3.5"),
        )
        for name, preset in conflicts:
            with self.subTest(name=name, preset=preset):
                with self.assertRaises(ProviderConfigurationError):
                    create_provider(name, preset=preset)

    def test_preset_ignores_conflicting_provider_env_var(self):
        with patch.dict(os.environ, {"PRONUNCIATION_MAPPER_PROVIDER": "azure"}):
            provider = create_provider(preset="mlx-qwen3.5")
            self.assertIsInstance(provider, MlxProvider)


class TestLoopbackSsrfProtection(unittest.TestCase):
    ALLOWED_LOOPBACK_URLS = (
        ("http://127.0.0.1:11434", "http://127.0.0.1:11434"),
        ("http://127.0.0.1:11434/", "http://127.0.0.1:11434"),
        ("http://127.0.0.2:8080/v1/", "http://127.0.0.2:8080/v1"),
        ("http://localhost:8080/v1", "http://localhost:8080/v1"),
        ("http://LOCALHOST.:8080/v1/", "http://localhost.:8080/v1"),
        ("http://[::1]:8080/v1", "http://[::1]:8080/v1"),
        ("https://localhost:8443/v1", "https://localhost:8443/v1"),
    )

    REJECTED_REMOTE_HOSTS = (
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:8080",
        "http://[::]:8080",
        "http://10.0.0.1:11434",
        "http://172.16.0.1:8080",
        "http://192.168.1.5:8080",
        "https://evil.example.com",
        "http://localhost.evil.example.com:8080",
    )

    REJECTED_ALWAYS = (
        "file:///etc/passwd",
        "ftp://127.0.0.1:8080",
        "http://user:pass@127.0.0.1:8080",
        "http://user@localhost:11434",
        "http://127.0.0.1:8080/v1?api_key=secret",
        "http://127.0.0.1:8080/v1#section",
        "http://",
        "",
        "   ",
    )

    def test_loopback_urls_allowed_for_ollama_and_mlx(self):
        for raw_url, expected in self.ALLOWED_LOOPBACK_URLS:
            with self.subTest(url=raw_url):
                self.assertEqual(validate_local_endpoint(raw_url), expected)
                ollama = OllamaProvider(host=raw_url)
                self.assertEqual(ollama.host, expected)
                mlx = MlxProvider(base_url=raw_url)
                self.assertEqual(mlx.base_url, expected)

    def test_remote_and_ssrf_urls_rejected_by_default(self):
        for bad_url in self.REJECTED_REMOTE_HOSTS:
            with self.subTest(url=bad_url):
                for factory in (
                    lambda u: validate_local_endpoint(u),
                    lambda u: OllamaProvider(host=u),
                    lambda u: MlxProvider(base_url=u),
                ):
                    with self.assertRaises(ProviderConfigurationError) as raised:
                        factory(bad_url)
                    message = str(raised.exception)
                    self.assertIn("loopback SSRF protection", message)
                    self.assertIn("allow_remote=True", message)

    def test_unsafe_schemes_userinfo_and_query_always_rejected(self):
        for bad_url in self.REJECTED_ALWAYS:
            for allow_remote in (False, True):
                with self.subTest(url=bad_url, allow_remote=allow_remote):
                    with self.assertRaises(ProviderConfigurationError):
                        validate_local_endpoint(bad_url, allow_remote=allow_remote)
                    with self.assertRaises(ProviderConfigurationError):
                        OllamaProvider(host=bad_url, allow_remote=allow_remote)
                    with self.assertRaises(ProviderConfigurationError):
                        MlxProvider(base_url=bad_url, allow_remote=allow_remote)

    def test_allow_remote_opt_in_permits_remote_http_endpoints(self):
        for remote_url in (
            "http://10.0.0.1:11434/",
            "http://192.168.1.5:8080/v1",
            "https://remote-llm.example.com:8443/v1/",
        ):
            with self.subTest(url=remote_url):
                expected = remote_url.rstrip("/")
                ollama = OllamaProvider(host=remote_url, allow_remote=True)
                self.assertEqual(ollama.host, expected)
                mlx = MlxProvider(base_url=remote_url, allow_remote=True)
                self.assertEqual(mlx.base_url, expected)


class TestMlxProviderConfiguration(unittest.TestCase):
    def test_chat_completions_url_resolution(self):
        cases = (
            ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1/chat/completions"),
            ("http://127.0.0.1:8080/v1", "http://127.0.0.1:8080/v1/chat/completions"),
            ("http://127.0.0.1:8080/v1/", "http://127.0.0.1:8080/v1/chat/completions"),
            (
                "http://127.0.0.1:8080/api/v1",
                "http://127.0.0.1:8080/api/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/v1/chat/completions",
                "http://127.0.0.1:8080/v1/chat/completions",
            ),
            (
                "http://127.0.0.1:8080/custom",
                "http://127.0.0.1:8080/custom/v1/chat/completions",
            ),
        )
        for base_url, expected in cases:
            with self.subTest(base_url=base_url):
                provider = MlxProvider(base_url=base_url)
                self.assertEqual(provider.chat_completions_url, expected)

    def test_validation_of_limits_and_env_defaults(self):
        for timeout in (0, -1, float("inf"), float("nan"), True, "30"):
            with self.subTest(timeout=timeout):
                with self.assertRaises(ValueError):
                    MlxProvider(timeout=timeout)
        for value in (0, -1, 1.5, True):
            with self.subTest(max_output_tokens=value):
                with self.assertRaises(ValueError):
                    MlxProvider(max_output_tokens=value)
            with self.subTest(max_response_bytes=value):
                with self.assertRaises(ValueError):
                    MlxProvider(max_response_bytes=value)

        with patch.dict(
            os.environ,
            {
                "MLX_BASE_URL": "http://localhost:8123/v1/",
                "MLX_MODEL": "mlx-community/gemma-4-e4b-it-4bit",
            },
            clear=False,
        ):
            provider = MlxProvider()
            self.assertEqual(provider.base_url, "http://localhost:8123/v1")
            self.assertEqual(provider.model, "mlx-community/gemma-4-e4b-it-4bit")


class TestMlxProviderLoopbackHttp(unittest.IsolatedAsyncioTestCase):
    async def test_valid_structured_decision_usage_and_end_to_end_rewrite(self):
        def handler(path, raw_body):
            payload = {
                "id": "chatcmpl-test",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(DECISION_PAYLOAD),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 42,
                    "completion_tokens": 17,
                    "total_tokens": 59,
                },
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")

        with _LocalTestServer(handler) as server:
            async with MlxProvider(
                base_url=server.base_url,
                model="mlx-community/Qwen3.5-4B-4bit",
                max_output_tokens=512,
            ) as provider:
                response = await provider.decide(request_fixture())

            self.assertEqual(response.provider, "mlx")
            self.assertEqual(response.model, "mlx-community/Qwen3.5-4B-4bit")
            self.assertEqual(response.selections[0].candidate_id, "s0:c0")
            self.assertEqual(
                response.usage,
                {"input_tokens": 42, "output_tokens": 17, "total_tokens": 59},
            )

            self.assertEqual(len(server.requests), 1)
            sent = server.requests[0]
            self.assertEqual(sent["path"], "/v1/chat/completions")
            sent_json = json.loads(sent["body"].decode("utf-8"))
            self.assertEqual(sent_json["model"], "mlx-community/Qwen3.5-4B-4bit")
            self.assertEqual(sent_json["temperature"], 0)
            self.assertEqual(sent_json["max_tokens"], 512)
            self.assertFalse(sent_json["stream"])
            self.assertEqual(sent_json["messages"][0]["role"], "system")
            self.assertEqual(sent_json["messages"][0]["content"], SYSTEM_INSTRUCTIONS)
            self.assertEqual(sent_json["messages"][1]["role"], "user")
            self.assertEqual(
                sent_json["response_format"],
                {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "pronunciation_decisions",
                        "strict": True,
                        "schema": DECISION_SCHEMA,
                    },
                },
            )

            mapper = AgenticPronunciationMapper(
                ["transaction"],
                provider="mlx",
                provider_options={"base_url": server.base_url},
            )
            try:
                result = await mapper.rewrite("트랜잭숑 로그")
            finally:
                await mapper.aclose()

            self.assertFalse(result.fallback_used)
            self.assertEqual(result.provider, "mlx")
            self.assertEqual(result.rewritten_text, "transaction 로그")
            self.assertEqual(result.usage["total_tokens"], 59)

    async def test_malformed_json_raises_and_triggers_deterministic_fallback(self):
        def handler(path, raw_body):
            payload = {
                "choices": [{"message": {"role": "assistant", "content": "{not-valid-json"}}]
            }
            return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode("utf-8")

        with _LocalTestServer(handler) as server:
            provider = MlxProvider(base_url=server.base_url)
            with self.assertRaises(InvalidProviderOutputError):
                await provider.decide(request_fixture())

            mapper = AgenticPronunciationMapper(
                ["transaction"],
                provider="mlx",
                provider_options={"base_url": server.base_url},
            )
            try:
                result = await mapper.rewrite("트랜잭숑 로그")
            finally:
                await mapper.aclose()

            self.assertTrue(result.fallback_used)
            self.assertEqual(result.rewritten_text, "transaction 로그")
            self.assertIn("provider-fallback:InvalidProviderOutputError", result.diagnostics)

    async def test_http_400_and_503_classified_without_leaking_body(self):
        secret = "SUPER_SECRET_INTERNAL_TOKEN_12345"
        cases = (
            (400, ProviderConfigurationError),
            (401, ProviderConfigurationError),
            (403, ProviderConfigurationError),
            (404, ProviderConfigurationError),
            (422, ProviderConfigurationError),
            (429, ProviderUnavailableError),
            (500, ProviderUnavailableError),
            (503, ProviderUnavailableError),
        )
        for status_code, expected_error in cases:
            with self.subTest(status=status_code):
                def handler(path, raw_body, code=status_code):
                    body = json.dumps({"error": f"details: {secret}"}).encode("utf-8")
                    return code, {"Content-Type": "application/json"}, body

                with _LocalTestServer(handler) as server:
                    provider = MlxProvider(base_url=server.base_url)
                    with self.assertRaises(expected_error) as raised:
                        await provider.decide(request_fixture())
                    self.assertNotIn(secret, str(raised.exception))

    async def test_http_302_redirect_is_blocked_without_following(self):
        def metadata_redirect_handler(path, raw_body):
            return (
                302,
                {"Location": "http://169.254.169.254/latest/meta-data/"},
                b"",
            )

        with _LocalTestServer(metadata_redirect_handler) as server:
            provider = MlxProvider(base_url=server.base_url)
            with self.assertRaises(ProviderConfigurationError) as raised:
                await provider.decide(request_fixture())
            self.assertIn("redirect", str(raised.exception).lower())
            self.assertEqual(len(server.requests), 1)

        # Also prove a 307 redirect to a live secondary loopback target is never followed.
        def target_handler(path, raw_body):
            return 200, {"Content-Type": "application/json"}, b"{}"

        with _LocalTestServer(target_handler) as target_server:
            def redirector_handler(path, raw_body):
                return (
                    307,
                    {"Location": f"{target_server.base_url}/chat/completions"},
                    b"",
                )

            with _LocalTestServer(redirector_handler) as redirector:
                provider = MlxProvider(base_url=redirector.base_url)
                with self.assertRaises(ProviderConfigurationError):
                    await provider.decide(request_fixture())
                self.assertEqual(len(redirector.requests), 1)
                self.assertEqual(len(target_server.requests), 0)

    async def test_response_exceeding_max_response_bytes_rejected(self):
        valid_body = json.dumps(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": json.dumps(DECISION_PAYLOAD)}}
                ]
            }
        ).encode("utf-8")

        def exact_handler(path, raw_body):
            return 200, {"Content-Type": "application/json"}, valid_body

        with _LocalTestServer(exact_handler) as server:
            exact_provider = MlxProvider(
                base_url=server.base_url,
                max_response_bytes=len(valid_body),
            )
            response = await exact_provider.decide(request_fixture())
            self.assertEqual(response.selections[0].candidate_id, "s0:c0")

            smaller_provider = MlxProvider(
                base_url=server.base_url,
                max_response_bytes=len(valid_body) - 1,
            )
            with self.assertRaises(InvalidProviderOutputError):
                await smaller_provider.decide(request_fixture())

    async def test_missing_choices_and_injected_opener(self):
        class _FakeResponse:
            def __init__(self, body: bytes):
                self._body = body

            def read(self, size: int = -1) -> bytes:
                return self._body[:size] if size >= 0 else self._body

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        class _FakeOpener:
            def __init__(self, body: bytes):
                self.body = body
                self.requests = []

            def open(self, request, timeout=None):
                self.requests.append((request, timeout))
                return _FakeResponse(self.body)

        for bad_body in (b"not-json", b"{}", b'{"choices": []}', b'{"choices": [{}]}'):
            with self.subTest(body=bad_body):
                provider = MlxProvider(opener=_FakeOpener(bad_body))
                with self.assertRaises(InvalidProviderOutputError):
                    await provider.decide(request_fixture())

        good_body = json.dumps(
            {
                "choices": [
                    {"message": {"role": "assistant", "content": json.dumps(DECISION_PAYLOAD)}}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            }
        ).encode("utf-8")
        opener = _FakeOpener(good_body)
        provider = MlxProvider(timeout=12.0, opener=opener)
        response = await provider.decide(request_fixture())
        self.assertEqual(response.usage, {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8})
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(opener.requests[0][1], 12.0)

    async def test_connection_refused_maps_to_provider_unavailable(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            unused_port = sock.getsockname()[1]

        provider = MlxProvider(base_url=f"http://127.0.0.1:{unused_port}/v1", timeout=2.0)
        with self.assertRaises(ProviderUnavailableError):
            await provider.decide(request_fixture())

    async def test_sync_context_manager_and_empty_model_guard(self):
        with MlxProvider() as provider:
            provider.model = "   "
            with self.assertRaises(ProviderConfigurationError):
                await provider.decide(request_fixture())


if __name__ == "__main__":
    unittest.main()
