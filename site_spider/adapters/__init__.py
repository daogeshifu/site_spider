"""Site-specific adapters that enhance generic HTML+Sitemap crawling when recognized."""

from __future__ import annotations

from .base import BaseSiteAdapter, list_adapters, match_adapter, register_adapter
from .huawei_community import HuaweiCommunityAdapter

__all__ = [
    "BaseSiteAdapter",
    "HuaweiCommunityAdapter",
    "list_adapters",
    "match_adapter",
    "register_adapter",
]
