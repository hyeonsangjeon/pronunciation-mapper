"""명시적 provider 선택. Azure 장애 시 로컬 provider 자동 전환은 하지 않습니다."""

import os
from typing import Any

from ..errors import ProviderConfigurationError, UnsupportedProviderError
from .azure_foundry import AzureFoundryProvider
from .base import DecisionProvider
from .mlx import MlxProvider
from .ollama import OllamaProvider
from .presets import get_local_preset


_AZURE_ALIASES = frozenset({"azure", "foundry", "azure-foundry", "microsoft-foundry"})
_OLLAMA_ALIASES = frozenset({"ollama", "local"})
_MLX_ALIASES = frozenset({"mlx", "mlx-lm", "apple-mlx"})
_REFERENCE_ONLY_ALIASES = frozenset({"openai", "anthropic", "claude"})


def _canonical_provider_name(name: str) -> str:
    normalized = name.strip().lower().replace("_", "-")
    if normalized in _AZURE_ALIASES:
        return "azure"
    if normalized in _OLLAMA_ALIASES:
        return "ollama"
    if normalized in _MLX_ALIASES:
        return "mlx"
    return normalized


def create_provider(
    name: str | None = None,
    *,
    preset: str | None = None,
    **kwargs: Any,
) -> DecisionProvider:
    options = dict(kwargs)
    if preset is not None:
        resolved_preset = get_local_preset(preset)
        if name is not None and name.strip():
            requested = _canonical_provider_name(name)
            if requested != resolved_preset.provider:
                raise ProviderConfigurationError(
                    f"provider {name!r} conflicts with preset {resolved_preset.name!r} "
                    f"(expected provider {resolved_preset.provider!r})"
                )
        provider_name = resolved_preset.provider
        if options.get("model") is None:
            options["model"] = resolved_preset.model
        if provider_name == "ollama":
            if options.get("host") is None:
                options["host"] = resolved_preset.base_url
        elif provider_name == "mlx":
            if options.get("base_url") is None and options.get("host") is None:
                options["base_url"] = resolved_preset.base_url
    else:
        raw_name = name or os.getenv("PRONUNCIATION_MAPPER_PROVIDER") or "azure"
        provider_name = _canonical_provider_name(raw_name)

    if provider_name == "azure":
        return AzureFoundryProvider(**options)
    if provider_name == "ollama":
        return OllamaProvider(**options)
    if provider_name == "mlx":
        return MlxProvider(**options)
    if provider_name in _REFERENCE_ONLY_ALIASES:
        raise UnsupportedProviderError(
            f"{provider_name} is reference-only in V2; choose 'azure', 'ollama', or 'mlx'"
        )
    raise UnsupportedProviderError(f"unsupported provider: {provider_name}")
