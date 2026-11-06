"""Explicit ONNX Runtime provider selection and observable CPU fallback."""

import logging
from collections.abc import Callable, Sequence
from typing import TypeVar


logger = logging.getLogger(__name__)

CPU_PROVIDER = "CPUExecutionProvider"
CUDA_PROVIDER = "CUDAExecutionProvider"
SUPPORTED_PROVIDERS = frozenset({CPU_PROVIDER, CUDA_PROVIDER})
_T = TypeVar("_T")


def select_providers(
    requested: Sequence[str],
    available: Sequence[str],
) -> tuple[str, ...]:
    ordered = tuple(requested)
    if not ordered or any(provider not in SUPPORTED_PROVIDERS for provider in ordered):
        raise ValueError("Providers must explicitly contain CPUExecutionProvider and/or CUDAExecutionProvider.")
    if CPU_PROVIDER not in ordered:
        raise ValueError("CPUExecutionProvider must be included as the explicit fallback.")

    available_set = set(available)
    if ordered[0] == CUDA_PROVIDER and CUDA_PROVIDER not in available_set:
        logger.warning(
            "CUDAExecutionProvider is unavailable; using CPUExecutionProvider."
        )
        return (CPU_PROVIDER,)

    selected = tuple(provider for provider in ordered if provider in available_set)
    if not selected:
        raise RuntimeError("No requested ONNX Runtime execution provider is available.")
    if selected[0] != ordered[0]:
        logger.warning(
            "Requested provider %s is unavailable; using %s.",
            ordered[0],
            selected[0],
        )
    return selected


def create_with_provider_fallback(
    factory: Callable[[Sequence[str]], _T],
    requested: Sequence[str],
    available: Sequence[str],
    active_provider: Callable[[_T], str],
) -> tuple[_T, str]:
    selected = select_providers(requested, available)
    try:
        instance = factory(selected)
        actual_provider = active_provider(instance)
    except Exception as exc:
        if selected[0] != CUDA_PROVIDER:
            raise
        logger.warning(
            "CUDA provider initialization failed; retrying on CPU: %s",
            exc,
        )
        instance = factory((CPU_PROVIDER,))
        actual_provider = active_provider(instance)

    if actual_provider != selected[0]:
        if selected[0] == CUDA_PROVIDER and actual_provider == CPU_PROVIDER:
            logger.warning(
                "CUDA provider initialization fell back to CPUExecutionProvider."
            )
        elif actual_provider not in selected:
            raise RuntimeError(
                f"Runtime selected unexpected provider {actual_provider!r}."
            )
        else:
            raise RuntimeError(
                f"Runtime did not select the configured primary provider "
                f"{selected[0]!r}."
            )
    return instance, actual_provider
