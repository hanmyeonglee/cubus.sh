"""Model registry and default factory wiring all 6 cubus.sh GPU worker models."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.config import Settings
from app.models.base import ModelAdapter
from app.models.classifiers import AmberClassifier, BgeM3ZeroShotClassifier
from app.models.encoders import BgeM3Encoder, ClapEncoder, Siglip2Encoder
from app.models.llm import LlamaChatModel


class ModelRegistry:
    """Registry mapping canonical model IDs and aliases to ModelAdapter instances."""

    def __init__(self, adapters: Sequence[ModelAdapter]) -> None:
        self._models: dict[str, ModelAdapter] = {}
        self._aliases: dict[str, str] = {}
        for adapter in adapters:
            if adapter.model_id in self._models:
                raise ValueError(f"Duplicate model_id registered: {adapter.model_id!r}")
            self._models[adapter.model_id] = adapter
            self._aliases[adapter.model_id] = adapter.model_id
            for alias in adapter.aliases:
                self._aliases[alias] = adapter.model_id

    def resolve_id(self, name: str) -> str | None:
        return self._aliases.get(name.strip())

    def get(self, model_id: str) -> ModelAdapter:
        canonical = self.resolve_id(model_id)
        if canonical is None:
            raise KeyError(f"Unknown model {model_id!r}")
        return self._models[canonical]

    def all_models(self) -> list[ModelAdapter]:
        return list(self._models.values())

    def model_cards(self) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for adapter in self._models.values():
            cards.append(
                {
                    "id": adapter.model_id,
                    "aliases": list(adapter.aliases),
                    "capabilities": list(adapter.capabilities),
                    "dim": adapter.dim,
                    "loaded": adapter.is_loaded,
                    "loaded_device": adapter.loaded_device,
                }
            )
        return cards


def build_default_registry(settings: Settings) -> ModelRegistry:
    """Build the default 6-model registry backed by settings.models_dir."""
    hf_cache = settings.models_dir / "huggingface"
    return ModelRegistry(
        [
            BgeM3Encoder(cache_dir=hf_cache, precision=settings.precision, revision=settings.bge_m3_revision),
            Siglip2Encoder(cache_dir=hf_cache, precision=settings.precision, revision=settings.siglip2_revision),
            ClapEncoder(cache_dir=hf_cache, precision=settings.precision, revision=settings.clap_revision),
            AmberClassifier(models_dir=settings.models_dir, cache_dir=hf_cache, precision=settings.precision),
            BgeM3ZeroShotClassifier(models_dir=settings.models_dir, cache_dir=hf_cache, precision=settings.precision),
            LlamaChatModel(
                models_dir=settings.models_dir,
                llama_dir=settings.llama_dir,
                model_url=settings.llama_model_url,
                model_filename=settings.llama_model_filename,
                model_sha256=settings.llama_model_sha256,
                cuda_gpu_layers=settings.llama_gpu_layers,
                threads=settings.llama_threads,
            ),
        ]
    )


__all__ = [
    "AmberClassifier",
    "BgeM3Encoder",
    "BgeM3ZeroShotClassifier",
    "ClapEncoder",
    "LlamaChatModel",
    "ModelAdapter",
    "ModelRegistry",
    "Siglip2Encoder",
    "build_default_registry",
]
