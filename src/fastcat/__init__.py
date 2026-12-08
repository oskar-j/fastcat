#!/usr/bin/env python

import logging
from importlib.metadata import PackageNotFoundError, version

from fastcat.engines import DATABUS, DEFAULT_ENGINE, WIKI_ARCHIVE
from fastcat.interface import ExportResult, FastCat, LoadResult

# fastcat logs, and the app decides what to show. Without a handler of its
# own, Python would print fastcat's warnings to stderr by itself.
logging.getLogger(__name__).addHandler(logging.NullHandler())

try:
    __version__ = version("fastcat")
except PackageNotFoundError:  # running straight from a source checkout
    __version__ = "0.0.0.dev0"

__all__ = ["FastCat", "LoadResult", "ExportResult", "DATABUS", "DEFAULT_ENGINE", "WIKI_ARCHIVE", "__version__"]
