"""Environment configuration loader (.env) with zero third-party dependencies."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_env_file(env_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not env_path.exists():
        return values

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].strip()
        values[key] = val
    return values


def _as_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


def _as_optional_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if cleaned in ("", "auto"):
        return None
    return cleaned in ("1", "true", "yes", "on", "y")


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower().strip("[]")
    if cleaned in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _as_int(raw: str | None, default: int, min_val: int | None = None) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    if min_val is not None and val < min_val:
        return min_val
    return val


def _as_float(raw: str | None, default: float, min_val: float | None = None) -> float:
    if raw is None or raw == "":
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    if min_val is not None and val < min_val:
        return min_val
    return val


def _as_csv_tuple(raw: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    items = [item.strip().lower() for item in raw.split(",") if item.strip()]
    return tuple(items)


DEFAULT_STRIP_PARAMS: tuple[str, ...] = (
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "spm",
)

DEFAULT_EXCLUDE_EXTENSIONS: tuple[str, ...] = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".mp4", ".mp3", ".avi", ".mov", ".wmv", ".flv",
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2",
    ".css", ".js", ".mjs", ".woff", ".woff2", ".ttf", ".eot", ".otf", ".map",
    ".dmg", ".exe", ".apk", ".ipa",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
)


@dataclass
class AppConfig:
    """Application & crawler default settings loaded from .env + process env."""

    env_file: Path = field(default_factory=lambda: PROJECT_ROOT / ".env")

    # Web server
    app_host: str = "127.0.0.1"
    app_port: int = 8765
    app_debug: bool = False
    auto_open_browser: bool = False
    app_auth_token: str = ""
    max_concurrent_tasks: int = 1
    simulation_max_concurrency: int = 4

    # Output
    output_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "output")
    split_subdomain_output: bool = True
    export_xlsx: bool = True

    # Crawler defaults
    default_scope: str = "subpath"
    default_crawl_mode: str = "two_phase"
    structure_max_depth: int = 2
    default_max_depth: int = 5
    default_max_pages: int = 2000
    default_max_sitemaps: int = 80
    default_max_adapter_urls: int = 0
    default_detail_per_pattern: int = 10
    default_workers: int = 6
    default_delay: float = 0.2
    default_timeout: int = 20
    default_retries: int = 3

    # Network
    user_agent: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    http_proxy: str = ""
    https_proxy: str = ""
    verify_ssl: bool = True
    # Allow crawling private/loopback IPs. None ("auto") allows them only when
    # the server binds to loopback (127.0.0.1/localhost/::1); non-loopback binds block SSRF by default.
    allow_private_network: bool | None = None
    # Allow DNS-resolved Fake-IP pools (198.18.0.0/15, etc.) for crawler simulation.
    # None ("auto") enables it only when the server binds to loopback (127.0.0.1/localhost/::1).
    simulation_allow_fake_ip: bool | None = None

    @property
    def effective_allow_private_network(self) -> bool:
        if self.allow_private_network is not None:
            return self.allow_private_network
        return _is_loopback_host(self.app_host)

    @property
    def effective_simulation_allow_fake_ip(self) -> bool:
        if self.simulation_allow_fake_ip is not None:
            return self.simulation_allow_fake_ip
        return _is_loopback_host(self.app_host)

    # Rules
    use_sitemap: bool = True
    respect_robots: bool = True
    ignore_query_params: bool = False
    strip_query_params: tuple[str, ...] = DEFAULT_STRIP_PARAMS
    exclude_extensions: tuple[str, ...] = DEFAULT_EXCLUDE_EXTENSIONS
    enable_site_adapters: bool = True
    discover_js_links: bool = True
    js_render_mode: str = "auto"  # auto | structure_only | all | off

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize defaults for the Web UI frontend."""
        return {
            "app_host": self.app_host,
            "app_port": self.app_port,
            "auth_required": bool(self.app_auth_token),
            "allow_private_network": self.effective_allow_private_network,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "output_dir": str(self.output_dir),
            "split_subdomain_output": self.split_subdomain_output,
            "export_xlsx": self.export_xlsx,
            "default_scope": self.default_scope,
            "default_crawl_mode": self.default_crawl_mode,
            "structure_max_depth": self.structure_max_depth,
            "default_max_depth": self.default_max_depth,
            "default_max_pages": self.default_max_pages,
            "default_max_sitemaps": self.default_max_sitemaps,
            "default_max_adapter_urls": self.default_max_adapter_urls,
            "default_detail_per_pattern": self.default_detail_per_pattern,
            "default_workers": self.default_workers,
            "default_delay": self.default_delay,
            "default_timeout": self.default_timeout,
            "default_retries": self.default_retries,
            "use_sitemap": self.use_sitemap,
            "discover_js_links": self.discover_js_links,
            "js_render_mode": self.js_render_mode,
            "respect_robots": self.respect_robots,
            "ignore_query_params": self.ignore_query_params,
            "enable_site_adapters": self.enable_site_adapters,
            "verify_ssl": self.verify_ssl,
            "has_proxy": bool(self.http_proxy or self.https_proxy),
        }


def load_config(env_path: Path | None = None) -> AppConfig:
    """Load configuration from .env file with OS environment variable overrides."""
    target_env = env_path or (PROJECT_ROOT / ".env")
    file_vals = _parse_env_file(target_env)

    def get(key: str, default: str | None = None) -> str | None:
        if key in os.environ and os.environ[key] != "":
            return os.environ[key]
        if key in file_vals:
            return file_vals[key]
        return default

    raw_output_dir = get("OUTPUT_DIR", "./output") or "./output"
    out_path = Path(raw_output_dir)
    if not out_path.is_absolute():
        out_path = (PROJECT_ROOT / out_path).resolve()

    default_scope = (get("DEFAULT_SCOPE", "subpath") or "subpath").strip().lower()
    if default_scope not in ("root", "subdomain", "subpath"):
        default_scope = "subpath"

    default_mode = (get("DEFAULT_CRAWL_MODE", "two_phase") or "two_phase").strip().lower()
    if default_mode not in ("two_phase", "structure_only", "sitemap_only"):
        default_mode = "two_phase"

    js_render_mode = (get("JS_RENDER_MODE", "auto") or "auto").strip().lower()
    if js_render_mode not in ("auto", "structure_only", "all", "off"):
        js_render_mode = "auto"

    return AppConfig(
        env_file=target_env,
        app_host=(get("APP_HOST", "127.0.0.1") or "127.0.0.1").strip(),
        app_port=_as_int(get("APP_PORT"), 8765, min_val=1),
        app_debug=_as_bool(get("APP_DEBUG"), False),
        auto_open_browser=_as_bool(get("AUTO_OPEN_BROWSER"), False),
        app_auth_token=(get("APP_AUTH_TOKEN", "") or "").strip(),
        max_concurrent_tasks=min(8, _as_int(get("MAX_CONCURRENT_TASKS"), 1, min_val=1)),
        simulation_max_concurrency=min(16, _as_int(get("SIMULATION_MAX_CONCURRENCY"), 4, min_val=1)),
        output_dir=out_path,
        split_subdomain_output=_as_bool(get("SPLIT_SUBDOMAIN_OUTPUT"), True),
        export_xlsx=_as_bool(get("EXPORT_XLSX"), True),
        default_scope=default_scope,
        default_crawl_mode=default_mode,
        structure_max_depth=_as_int(get("STRUCTURE_MAX_DEPTH"), 2, min_val=1),
        default_max_depth=_as_int(get("DEFAULT_MAX_DEPTH"), 5, min_val=1),
        default_max_pages=_as_int(get("DEFAULT_MAX_PAGES"), 2000, min_val=0),
        default_max_sitemaps=_as_int(get("DEFAULT_MAX_SITEMAPS"), 80, min_val=0),
        default_max_adapter_urls=_as_int(get("DEFAULT_MAX_ADAPTER_URLS"), 0, min_val=0),
        default_detail_per_pattern=_as_int(get("DEFAULT_DETAIL_PER_PATTERN"), 10, min_val=0),
        default_workers=_as_int(get("DEFAULT_WORKERS"), 6, min_val=1),
        default_delay=_as_float(get("DEFAULT_DELAY"), 0.2, min_val=0.0),
        default_timeout=_as_int(get("DEFAULT_TIMEOUT"), 20, min_val=3),
        default_retries=_as_int(get("DEFAULT_RETRIES"), 3, min_val=1),
        user_agent=get("USER_AGENT") or AppConfig.user_agent,
        accept_language=get("ACCEPT_LANGUAGE") or AppConfig.accept_language,
        http_proxy=(get("HTTP_PROXY", "") or "").strip(),
        https_proxy=(get("HTTPS_PROXY", "") or "").strip(),
        verify_ssl=_as_bool(get("VERIFY_SSL"), True),
        allow_private_network=_as_optional_bool(get("ALLOW_PRIVATE_NETWORK")),
        simulation_allow_fake_ip=_as_optional_bool(get("SIMULATION_ALLOW_FAKE_IP")),
        use_sitemap=_as_bool(get("USE_SITEMAP"), True),
        discover_js_links=_as_bool(get("DISCOVER_JS_LINKS"), True),
        js_render_mode=js_render_mode,
        respect_robots=_as_bool(get("RESPECT_ROBOTS"), True),
        ignore_query_params=_as_bool(get("IGNORE_QUERY_PARAMS"), False),
        strip_query_params=_as_csv_tuple(get("STRIP_QUERY_PARAMS"), DEFAULT_STRIP_PARAMS),
        exclude_extensions=_as_csv_tuple(get("EXCLUDE_EXTENSIONS"), DEFAULT_EXCLUDE_EXTENSIONS),
        enable_site_adapters=_as_bool(get("ENABLE_SITE_ADAPTERS"), True),
    )
