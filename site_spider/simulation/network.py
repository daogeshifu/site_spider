"""Compatibility alias pointing to shared site_spider.runtime.network."""

from __future__ import annotations

import sys

from ..runtime import network as _impl

sys.modules[__name__] = _impl
