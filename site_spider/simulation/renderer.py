"""Compatibility alias pointing to shared site_spider.runtime.renderer."""

from __future__ import annotations

import sys

from ..runtime import renderer as _impl

sys.modules[__name__] = _impl
