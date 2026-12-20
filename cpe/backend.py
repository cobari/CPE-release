"""Select the optional local search accelerator once per process."""

from __future__ import annotations

import os
import warnings
from importlib import import_module
from types import ModuleType

_API_VERSION = 3
_REQUIRED = (
    "Normalizer",
    "Segmenter",
    "PlacementPlan",
    "EndMap",
    "document_postings",
    "literal_segments",
)


def _select(mode: str) -> ModuleType | None:
    if mode == "python":
        return None
    if mode not in {"rust", "auto"}:
        raise ValueError("CPE_ENGINE must be auto, python or rust")
    try:
        extension = import_module("cpe._native")
        if getattr(extension, "API_VERSION", None) != _API_VERSION or any(
            not callable(getattr(extension, name, None)) for name in _REQUIRED
        ):
            raise ImportError("incompatible CPE native API")
    except ImportError as error:
        if mode == "rust":
            raise ImportError(
                "CPE_ENGINE=rust requires a compatible native extension"
            ) from error
        if not isinstance(error, ModuleNotFoundError) or error.name != "cpe._native":
            warnings.warn(
                f"Using the Python search engine ({error})",
                RuntimeWarning,
                stacklevel=2,
            )
        return None
    return extension


native = _select(os.environ.get("CPE_ENGINE", "auto"))


def engine_name() -> str:
    return "rust" if native is not None else "python"
