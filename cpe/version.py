"""The CPE version that every entry point and export reports."""

from __future__ import annotations

from datetime import UTC, datetime
from importlib import metadata

# Packaged programs can lack the distribution metadata. A test keeps this equal
# to pyproject.toml.
FALLBACK_VERSION = "5.1"


def cpe_version() -> str:
    try:
        return metadata.version("classic-pattern-explorer")
    except metadata.PackageNotFoundError:
        return FALLBACK_VERSION


def export_stamp() -> dict[str, str]:
    """Which program wrote a file and when, for citing or repeating a search."""
    now = datetime.now(UTC).replace(microsecond=0)
    return {"cpe_version": cpe_version(), "exported_at": now.isoformat()}
