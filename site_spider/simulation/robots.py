"""Compatibility alias pointing to shared site_spider.runtime.robots."""

from __future__ import annotations

import sys

from ..runtime import robots as _impl

sys.modules[__name__] = _impl
