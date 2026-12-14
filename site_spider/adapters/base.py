"""Abstract base interface and registry for site-specific crawl adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

from ..http_client import ResilientHttpClient
from ..scope import ScopePolicy
from ..storage import SiteUrlStore


class BaseSiteAdapter(ABC):
    """Base contract for optional site adapters that augment generic HTML + Sitemap crawling."""

    name: str = ""
    display_name: str = ""
    limit_reached: bool = False
    incomplete: bool = False
    # The crawler supplies the same ingestion and access checks used by the generic engine.
    ingest: Callable[[list[dict[str, Any]]], int] | None = None
    can_fetch: Callable[[str], bool] | None = None

    def publish(self, store: SiteUrlStore, rows: list[dict[str, Any]]) -> int:
        return self.ingest(rows) if self.ingest else store.upsert_urls(rows)

    @classmethod
    @abstractmethod
    def match(cls, policy: ScopePolicy, client: ResilientHttpClient) -> "BaseSiteAdapter | None":
        """Return an initialized adapter instance if this adapter applies to the target policy."""

    def extra_sitemaps(self) -> list[str]:
        return []

    def on_prepare_supplement(self, store: SiteUrlStore) -> None:
        """Optional hook run when preparing a supplemental crawl cache."""

    def collect_structure(
        self,
        store: SiteUrlStore,
        log: Callable[[str, str], None],
        on_progress: Callable[[str], None],
        homepage_html: str = "",
    ) -> int:
        return 0

    def collect_details(
        self,
        store: SiteUrlStore,
        max_urls: int,
        log: Callable[[str, str], None],
        on_progress: Callable[[str], None],
        pause_check: Callable[[], None],
        should_stop: Callable[[], bool],
    ) -> int:
        return 0


_REGISTRY: list[type[BaseSiteAdapter]] = []


def register_adapter(adapter_cls: type[BaseSiteAdapter]) -> type[BaseSiteAdapter]:
    if adapter_cls not in _REGISTRY:
        _REGISTRY.append(adapter_cls)
    return adapter_cls


def list_adapters() -> list[dict[str, str]]:
    return [
        {"name": cls.name, "display_name": cls.display_name or cls.name}
        for cls in _REGISTRY
    ]


def match_adapter(policy: ScopePolicy, client: ResilientHttpClient) -> BaseSiteAdapter | None:
    for adapter_cls in _REGISTRY:
        matched = adapter_cls.match(policy, client)
        if matched is not None:
            return matched
    return None
