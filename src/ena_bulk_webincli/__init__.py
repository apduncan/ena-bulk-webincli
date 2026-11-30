"""Bulk validation and submission of reads to ENA using Webin-CLI."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("ena-bulk-webincli")
except PackageNotFoundError:  # pragma: no cover - not installed
    __version__ = "0.2.0"

__all__ = ["__version__"]
