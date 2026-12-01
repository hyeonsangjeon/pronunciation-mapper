"""로컬 모델 preset 레지스트리와 loopback 전용 SSRF 엔드포인트 검증기."""

from dataclasses import asdict, dataclass
import ipaddress
from types import MappingProxyType
from typing import Literal, Mapping
from urllib.parse import urlsplit, urlunsplit

from ..errors import ProviderConfigurationError


LocalProviderName = Literal["ollama", "mlx"]
LocalModelFamily = Literal["qwen3.5", "gemma4"]


def validate_local_endpoint(
    url: str,
    *,
    allow_remote: bool = False,
    provider_name: str = "local",
) -> str:
    """로컬 provider 엔드포인트 URL을 검증하고 정규화합니다.

    기본값(``allow_remote=False``)에서는 SSRF를 막기 위해 ``localhost`` 및
    리터럴 loopback IP(``127.0.0.1``, ``::1``, ``127.x.y.z``)만 허용합니다.
    """
    if not isinstance(url, str) or not url.strip():
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must be a non-empty URL string"
        )

    raw = url.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ProviderConfigurationError(
            f"{provider_name} endpoint contains whitespace or control characters"
        )
    if "\\" in raw:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must not contain backslashes"
        )
    if "?" in raw or "#" in raw:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must not contain query or fragment components"
        )

    try:
        parsed = urlsplit(raw)
    except ValueError as error:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint is not a valid URL"
        ) from error

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint scheme must be http or https (got {scheme or 'none'!r})"
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must not contain embedded userinfo credentials"
        )

    if parsed.query or parsed.fragment:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must not contain query or fragment components"
        )

    hostname = parsed.hostname
    if not hostname:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint must include a hostname"
        )
    if "%" in hostname:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint hostname must not contain zone identifiers"
        )

    try:
        port = parsed.port
    except ValueError as error:
        raise ProviderConfigurationError(
            f"{provider_name} endpoint has an invalid port"
        ) from error
    if port is not None and not (1 <= port <= 65535):
        raise ProviderConfigurationError(
            f"{provider_name} endpoint port must be between 1 and 65535"
        )

    if not allow_remote and not _is_loopback_host(hostname):
        raise ProviderConfigurationError(
            f"{provider_name} endpoint host {hostname!r} is blocked by loopback SSRF protection; "
            "use localhost, 127.0.0.1, or [::1], or opt in explicitly with allow_remote=True"
        )

    host_netloc = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_netloc}:{port}" if port is not None else host_netloc
    normalized_path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, normalized_path, "", ""))


def _is_loopback_host(hostname: str) -> bool:
    if hostname.rstrip(".").lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return address.is_loopback


@dataclass(frozen=True, slots=True)
class LocalPreset:
    name: str
    provider: LocalProviderName
    model: str
    base_url: str
    family: LocalModelFamily
    description: str
    serve_command: str
    eval_command: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


_PRESET_ITEMS: tuple[LocalPreset, ...] = (
    LocalPreset(
        name="ollama-qwen3.5",
        provider="ollama",
        model="qwen3.5:4b",
        base_url="http://127.0.0.1:11434",
        family="qwen3.5",
        description="Local Ollama preset with Qwen3.5 4B for bounded Korean ASR query rewriting.",
        serve_command="ollama pull qwen3.5:4b && ollama serve",
        eval_command="python evals/run_v2.py --preset ollama-qwen3.5",
    ),
    LocalPreset(
        name="ollama-gemma4",
        provider="ollama",
        model="gemma4:e4b",
        base_url="http://127.0.0.1:11434",
        family="gemma4",
        description="Local Ollama preset with Gemma 4 E4B for bounded Korean ASR query rewriting.",
        serve_command="ollama pull gemma4:e4b && ollama serve",
        eval_command="python evals/run_v2.py --preset ollama-gemma4",
    ),
    LocalPreset(
        name="mlx-qwen3.5",
        provider="mlx",
        model="mlx-community/Qwen3.5-4B-4bit",
        base_url="http://127.0.0.1:8080/v1",
        family="qwen3.5",
        description="Apple Silicon mlx_lm.server preset with Qwen3.5 4B (4-bit).",
        serve_command=(
            "mlx_lm.server --model mlx-community/Qwen3.5-4B-4bit "
            "--host 127.0.0.1 --port 8080"
        ),
        eval_command="python evals/run_v2.py --preset mlx-qwen3.5",
    ),
    LocalPreset(
        name="mlx-gemma4",
        provider="mlx",
        model="mlx-community/gemma-4-e4b-it-4bit",
        base_url="http://127.0.0.1:8080/v1",
        family="gemma4",
        description="Apple Silicon mlx_lm.server preset with Gemma 4 E4B IT (4-bit).",
        serve_command=(
            "mlx_lm.server --model mlx-community/gemma-4-e4b-it-4bit "
            "--host 127.0.0.1 --port 8080"
        ),
        eval_command="python evals/run_v2.py --preset mlx-gemma4",
    ),
)

LOCAL_PRESETS: Mapping[str, LocalPreset] = MappingProxyType(
    {preset.name: preset for preset in _PRESET_ITEMS}
)


def list_local_presets() -> tuple[LocalPreset, ...]:
    """등록된 로컬 모델 preset 목록을 반환합니다."""
    return _PRESET_ITEMS


def get_local_preset(name: str) -> LocalPreset:
    """이름으로 로컬 모델 preset을 조회합니다."""
    valid_names = ", ".join(LOCAL_PRESETS)
    if not isinstance(name, str) or not name.strip():
        raise ProviderConfigurationError(
            f"unknown local preset {name!r}; valid presets: {valid_names}"
        )
    normalized = name.strip().lower().replace("_", "-")
    preset = LOCAL_PRESETS.get(normalized)
    if preset is None:
        raise ProviderConfigurationError(
            f"unknown local preset {name!r}; valid presets: {valid_names}"
        )
    return preset
