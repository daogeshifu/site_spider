"""Resilient, SSRF-aware, Keep-Alive HTTP client built on Python's standard library."""

from __future__ import annotations

import base64
import email.utils
import http.client
import json
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import quote, unquote, urldefrag, urljoin, urlsplit

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 6
_NON_RETRY_CLIENT_STATUSES = {400, 401, 403, 404, 405, 410, 451}
_BINARY_MIME_PREFIXES = (
    "image/",
    "video/",
    "audio/",
    "font/",
    "application/pdf",
    "application/zip",
    "application/gzip",
    "application/x-gzip",
    "application/x-rar",
    "application/x-7z",
    "application/octet-stream",
    "application/msword",
    "application/vnd.",
)


class CrawlStoppedError(Exception):
    """Raised when a crawl job is explicitly stopped during network I/O or backoff."""


@dataclass
class HttpResponse:
    url: str  # Final URL after redirects
    status: int
    content_type: str
    body: bytes
    headers: dict[str, str]
    # Keep the inherited order used by runtime.network.Response's positional constructor.
    request_headers: dict[str, str] = field(default_factory=dict, kw_only=True)
    truncated: bool = field(default=False, kw_only=True)
    redirect_chain: list[dict[str, Any]] = field(default_factory=list, kw_only=True)
    redirect_blocked_reason: str = field(default="", kw_only=True)

    def text(self) -> str:
        charset = "utf-8"
        if "charset=" in self.content_type.lower():
            part = self.content_type.lower().split("charset=", 1)[1]
            charset = part.split(";", 1)[0].strip().strip('"').strip("'") or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        sec = float(cleaned)
        if sec >= 0:
            return min(30.0, sec)
    except ValueError:
        pass
    try:
        dt_val = email.utils.parsedate_to_datetime(cleaned)
        if dt_val is not None:
            delta = dt_val.timestamp() - time.time()
            return min(30.0, max(0.0, delta))
    except Exception:
        pass
    return None


def _is_binary_content_type(content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return False
    return any(mime.startswith(prefix) for prefix in _BINARY_MIME_PREFIXES)


def _redirect_target(current_url: str, location: str) -> tuple[str, str]:
    if not location:
        return "", "重定向缺少 Location"
    try:
        target = urldefrag(urljoin(current_url, location)).url
        parts = urlsplit(target)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
            return target, "重定向目标不是有效的 HTTP 或 HTTPS 地址"
        if parts.username is not None or parts.password is not None:
            return "", "重定向目标包含账号或密码"
        return target, ""
    except ValueError:
        return "", "重定向目标地址无效"


class ResilientHttpClient:
    """Thread-safe HTTP client with Keep-Alive pool, SSRF guard, Retry-After backoff, and pause/stop hooks."""

    def __init__(
        self,
        user_agent: str,
        accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8",
        timeout: int = 20,
        retries: int = 3,
        delay: float = 0.2,
        verify_ssl: bool = True,
        http_proxy: str = "",
        https_proxy: str = "",
        allow_private_network: bool = True,
        allow_fake_ip: bool = False,
        pause_check: Callable[[], None] | None = None,
        stop_event: threading.Event | None = None,
        redirect_guard: Callable[[str, str], str] | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.accept_language = accept_language
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self.verify_ssl = verify_ssl
        self.http_proxy = (http_proxy or "").strip()
        self.https_proxy = (https_proxy or "").strip()
        self.allow_private_network = allow_private_network
        self.allow_fake_ip = allow_fake_ip
        self.pause_check = pause_check
        self.stop_event = stop_event
        self.redirect_guard = redirect_guard

        if verify_ssl:
            self._ssl_ctx = ssl.create_default_context()
        else:
            self._ssl_ctx = ssl._create_unverified_context()

        # Per-host rate limiting & Retry-After backoff state
        self._host_lock = threading.Lock()
        self._host_next_allowed: dict[str, float] = {}
        self._host_min_delay: dict[str, float] = {}
        self._host_last_started: dict[str, float] = {}

        # Thread-local Keep-Alive connection pool for direct connections
        self._pool_local = threading.local()
        self._all_conns_lock = threading.Lock()
        self._all_conns: set[http.client.HTTPConnection] = set()

    def set_host_min_delay(self, host: str, delay_seconds: float) -> None:
        clean = (host or "").strip().lower()
        if not clean or delay_seconds <= 0:
            return
        with self._host_lock:
            current = self._host_min_delay.get(clean, 0.0)
            self._host_min_delay[clean] = max(current, float(delay_seconds))

    def note_host_backoff(self, host: str, seconds: float) -> None:
        clean = (host or "").strip().lower()
        if not clean or seconds <= 0:
            return
        target = time.monotonic() + min(30.0, float(seconds))
        with self._host_lock:
            prev = self._host_next_allowed.get(clean, 0.0)
            if target > prev:
                self._host_next_allowed[clean] = target

    def _wait_host_budget(self, host: str) -> None:
        clean = (host or "").strip().lower()
        # Claim only an immediately available slot. Sleeping workers must recheck
        # after a pause or Retry-After so they cannot start together on wakeup.
        while True:
            with self._host_lock:
                now = time.monotonic()
                min_delay = self._host_min_delay.get(clean, 0.0)
                next_ok = self._host_next_allowed.get(clean, 0.0)
                if clean in self._host_last_started:
                    # A newly parsed Crawl-delay applies after the robots request itself.
                    next_ok = max(next_ok, self._host_last_started[clean] + min_delay)
                if now >= next_ok:
                    gap = max(min_delay, self.delay * random.uniform(1.0, 1.1))
                    self._host_last_started[clean] = now
                    self._host_next_allowed[clean] = now + gap
                    return
            self._sleep_interruptible(next_ok - now)

    def _sleep_interruptible(self, seconds: float) -> None:
        if seconds <= 0:
            return
        end_time = time.monotonic() + seconds
        while True:
            if self.stop_event is not None and self.stop_event.is_set():
                raise CrawlStoppedError("Task stopped")
            if self.pause_check is not None:
                self.pause_check()
            remaining = end_time - time.monotonic()
            if remaining <= 0:
                break
            chunk = min(0.2, remaining)
            if self.stop_event is not None:
                if self.stop_event.wait(chunk):
                    raise CrawlStoppedError("Task stopped")
            else:
                time.sleep(chunk)

    def _decompress(self, raw: bytes, encoding: str, max_bytes: int = 12 * 1024 * 1024) -> bytes:
        return self._decode_body(raw, encoding, max_bytes)[0]

    @staticmethod
    def _decode_body(raw: bytes, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
        enc = (encoding or "").lower().strip()
        if enc not in ("gzip", "x-gzip", "deflate") or not raw:
            return raw[:max_bytes], len(raw) > max_bytes
        try:
            stream = zlib.decompressobj(16 + zlib.MAX_WBITS if enc != "deflate" else zlib.MAX_WBITS)
            decoded = stream.decompress(raw, max_bytes + 1)
        except zlib.error:
            if enc != "deflate":
                raise
            stream = zlib.decompressobj(-zlib.MAX_WBITS)
            decoded = stream.decompress(raw, max_bytes + 1)
        return decoded[:max_bytes], len(decoded) > max_bytes or not stream.eof

    def _read_body(self, response: http.client.HTTPResponse, encoding: str, max_bytes: int) -> tuple[bytes, bool]:
        """Bound the wire and decoded bodies independently, including proxied responses."""
        wire = response.read(max_bytes + 1)
        decoded, partial = self._decode_body(wire, encoding, max_bytes)
        unread = getattr(response, "length", None)
        return decoded, partial or len(wire) > max_bytes or (isinstance(unread, int) and unread > 0)

    def _get_pool(self) -> OrderedDict[tuple[str, str, int], http.client.HTTPConnection]:
        pool = getattr(self._pool_local, "conns", None)
        if pool is None:
            pool = OrderedDict()
            self._pool_local.conns = pool
        return pool

    def _discard_conn(self, key: tuple[str, str, int], conn: http.client.HTTPConnection | None) -> None:
        pool = self._get_pool()
        if pool.get(key) is conn:
            pool.pop(key, None)
        if conn is not None:
            with self._all_conns_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _acquire_direct_conn(
        self,
        scheme: str,
        host: str,
        port: int,
    ) -> tuple[http.client.HTTPConnection, bool]:
        pool = self._get_pool()
        key = (scheme, host, port)
        cached = pool.get(key)
        if cached is not None and cached.sock is not None:
            pool.move_to_end(key)
            return cached, True

        if cached is not None:
            self._discard_conn(key, cached)

        from .runtime.network import validate_host_addresses

        addresses = validate_host_addresses(
            host,
            port,
            allow_private=self.allow_private_network,
            allow_fake_ip=self.allow_fake_ip,
        )
        conn = http.client.HTTPConnection(host, port, timeout=self.timeout)
        sock = None
        for idx, (_, _, _, _, endpoint) in enumerate(addresses):
            try:
                sock = socket.create_connection((endpoint[0], port), self.timeout)
                break
            except OSError:
                if idx == len(addresses) - 1:
                    raise
        if sock is None:
            raise OSError(f"无法连接到 {host}:{port}")
        if scheme == "https":
            try:
                sock = self._ssl_ctx.wrap_socket(sock, server_hostname=host)
            except Exception:
                sock.close()
                raise
        conn.sock = sock

        while len(pool) >= 8:
            _, evicted = pool.popitem(last=False)
            with self._all_conns_lock:
                self._all_conns.discard(evicted)
            try:
                evicted.close()
            except Exception:
                pass
        pool[key] = conn
        with self._all_conns_lock:
            self._all_conns.add(conn)
        return conn, False

    def _proxy_for(self, scheme: str) -> str:
        if scheme == "https":
            return self.https_proxy or self.http_proxy
        return self.http_proxy

    def _open_proxy_conn(
        self,
        url: str,
        parts,
        host: str,
        port: int,
        proxy_url: str,
        req_headers: dict[str, str],
    ) -> tuple[http.client.HTTPConnection, str, dict[str, str]]:
        proxy = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
        if proxy.scheme not in ("http", "https") or not proxy.hostname:
            raise ValueError("代理地址格式无效，仅支持 HTTP/HTTPS 代理。")
        proxy_port = proxy.port or (443 if proxy.scheme == "https" else 80)
        auth: dict[str, str] = {}
        if proxy.username is not None:
            raw = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode("utf-8")
            auth["Proxy-Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(
                proxy.hostname,
                proxy_port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
            conn.set_tunnel(host, port, headers=auth or None)
            safe = "/%:@!$&'()*+,;=-._~"
            target = quote(parts.path or "/", safe=safe)
            if parts.query:
                target += "?" + quote(parts.query, safe=safe + "?")
            return conn, target, {**req_headers, "Connection": "close"}
        conn = http.client.HTTPConnection(proxy.hostname, proxy_port, timeout=self.timeout)
        return conn, url, {**req_headers, **auth, "Connection": "close"}

    def _single_hop(
        self,
        url: str,
        method: str,
        req_headers: dict[str, str],
        data: bytes | None,
        max_bytes: int,
        skip_binary_body: bool,
    ) -> HttpResponse:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"仅支持 HTTP/HTTPS 网址: {url}")
        host = parts.hostname.lower()
        port = parts.port or (443 if scheme == "https" else 80)

        proxy_url = self._proxy_for(scheme)
        if proxy_url:
            if not self.allow_private_network:
                from .runtime.network import is_private_or_local_host

                if is_private_or_local_host(host):
                    raise ValueError("目标地址为非公网或本地地址，已被安全策略拦截。")
            conn, target, send_headers = self._open_proxy_conn(url, parts, host, port, proxy_url, req_headers)
            try:
                conn.request(method, target, body=data, headers=send_headers)
                with conn.getresponse() as resp:
                    status = int(resp.status)
                    resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                    content_type = resp_headers.get("content-type", "")
                    if skip_binary_body and _is_binary_content_type(content_type):
                        raw, truncated = b"", False
                    else:
                        raw, truncated = self._read_body(resp, resp_headers.get("content-encoding", ""), max_bytes)
                    return HttpResponse(url, status, content_type, raw, resp_headers, truncated=truncated)
            finally:
                conn.close()

        safe = "/%:@!$&'()*+,;=-._~"
        target = quote(parts.path or "/", safe=safe)
        if parts.query:
            target += "?" + quote(parts.query, safe=safe + "?")
        send_headers = {**req_headers, "Host": parts.netloc, "Connection": "keep-alive"}
        key = (scheme, host, port)

        for retry_stale in (True, False):
            conn, reused = self._acquire_direct_conn(scheme, host, port)
            try:
                conn.request(method, target, body=data, headers=send_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                content_type = resp_headers.get("content-type", "")
                conn_hdr = resp_headers.get("connection", "").lower()
                if skip_binary_body and _is_binary_content_type(content_type):
                    resp.close()
                    self._discard_conn(key, conn)
                    raw, truncated = b"", False
                else:
                    raw, truncated = self._read_body(resp, resp_headers.get("content-encoding", ""), max_bytes)
                    if truncated or "close" in conn_hdr or resp.will_close:
                        resp.close()
                        self._discard_conn(key, conn)
                return HttpResponse(url, status, content_type, raw, resp_headers, truncated=truncated)
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError):
                self._discard_conn(key, conn)
                if reused and retry_stale:
                    continue
                raise
            except Exception:
                self._discard_conn(key, conn)
                raise
        raise RuntimeError(f"无法建立连接: {url}")

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        max_bytes: int = 12 * 1024 * 1024,
        allow_non_2xx: bool = False,
        skip_binary_body: bool = False,
        redirect_allowed: Callable[[str], bool] | None = None,
    ) -> HttpResponse:
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": self.accept_language,
            "Accept-Encoding": "gzip, deflate",
        }
        if headers:
            req_headers.update(headers)

        from .runtime.network import FetchError

        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            if self.stop_event is not None and self.stop_event.is_set():
                raise CrawlStoppedError("Task stopped")
            if self.pause_check is not None:
                self.pause_check()

            current_url = url
            current_method = method
            current_data = data
            chain: list[dict[str, Any]] = []
            visited = {(method, urldefrag(url).url)}
            try:
                resp: HttpResponse | None = None
                for hop in range(_MAX_REDIRECTS + 1):
                    hop_host = (urlsplit(current_url).hostname or "").lower()
                    self._wait_host_budget(hop_host)
                    resp = self._single_hop(
                        current_url,
                        current_method,
                        req_headers,
                        current_data,
                        max_bytes=max_bytes,
                        skip_binary_body=skip_binary_body,
                    )
                    if resp.status not in _REDIRECT_STATUSES:
                        break
                    next_url, reason = _redirect_target(current_url, resp.headers.get("location", "").strip())
                    chain.append({"from": current_url, "to": next_url, "status_code": resp.status})
                    if resp.status in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                        current_method = "GET"
                        current_data = None
                    if not reason:
                        if (current_method, next_url) in visited:
                            reason = "重定向循环"
                        elif hop == _MAX_REDIRECTS:
                            reason = "重定向次数过多"
                        elif skip_binary_body and self.redirect_guard is not None:
                            reason = self.redirect_guard(current_url, next_url)
                        elif redirect_allowed and not redirect_allowed(next_url):
                            # API and sitemap hosts may differ from the target website.
                            # Loading robots.txt itself never sets this callback.
                            reason = "robots.txt 未允许访问重定向目标"
                    if reason:
                        resp.redirect_chain = chain
                        resp.redirect_blocked_reason = reason
                        return resp
                    visited.add((current_method, next_url))
                    current_url = next_url
                assert resp is not None
                resp.redirect_chain = chain
                status = resp.status
                if status in _NON_RETRY_CLIENT_STATUSES:
                    if allow_non_2xx:
                        return resp
                    raise urllib.error.HTTPError(resp.url, status, f"HTTP {status}", resp.headers, None)

                if status == 429 or status >= 500:
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                    backoff = retry_after if retry_after is not None else min(15.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    self.note_host_backoff(urlsplit(resp.url).hostname or "", backoff)
                    last_err = urllib.error.HTTPError(resp.url, status, f"HTTP {status}", resp.headers, None)
                    if attempt < self.retries:
                        self._sleep_interruptible(backoff)
                        continue
                    if allow_non_2xx:
                        return resp
                    raise last_err

                return resp
            except CrawlStoppedError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in _NON_RETRY_CLIENT_STATUSES:
                    raise
                last_err = exc
                if attempt < self.retries:
                    backoff = min(15.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    self._sleep_interruptible(backoff)
            except (FetchError, ValueError) as exc:
                # SSRF blocks or invalid URLs should fail immediately without pointless retries.
                if skip_binary_body and chain and resp is not None:
                    resp.redirect_chain = chain
                    resp.redirect_blocked_reason = f"重定向目标不可访问（{exc}）"
                    return resp
                raise RuntimeError(str(exc)) from exc
            except (
                urllib.error.URLError,
                ssl.SSLError,
                TimeoutError,
                http.client.HTTPException,
                ConnectionError,
                zlib.error,
                OSError,
            ) as exc:
                last_err = exc
                if attempt == self.retries and skip_binary_body and chain and resp is not None:
                    resp.redirect_chain = chain
                    resp.redirect_blocked_reason = f"请求重定向目标失败（{exc}）"
                    return resp
                if attempt < self.retries:
                    backoff = min(15.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    self._sleep_interruptible(backoff)

        raise RuntimeError(f"请求失败（重试 {self.retries} 次）: {url} ({last_err})")

    def get_json(
        self,
        url: str,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        validate: Callable[[dict[str, Any]], None] | None = None,
        redirect_allowed: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        req_headers = {"Accept": "application/json"}
        data: bytes | None = None
        if payload is not None:
            req_headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        if headers:
            req_headers.update(headers)
        attempts = self.retries if validate else 1
        for attempt in range(1, attempts + 1):
            resp = self.request(url, method=method, headers=req_headers, data=data, redirect_allowed=redirect_allowed)
            if resp.redirect_blocked_reason:
                raise ValueError(resp.redirect_blocked_reason)
            try:
                result = json.loads(resp.body)
                if validate:
                    if not isinstance(result, dict):
                        raise ValueError("API 响应不是 JSON 对象")
                    validate(result)
                return result
            except ValueError as exc:
                # Adaptive backoff on API-level throttling (e.g. Sentinel 418 / rate limit)
                if "418" in str(exc) or "rate" in str(exc).lower() or "blocked" in str(exc).lower():
                    self.note_host_backoff(urlsplit(url).hostname or "", min(10.0, 2.0 * attempt))
                if attempt == attempts:
                    raise
                self._sleep_interruptible(min(15.0, 1.5 ** attempt))

    def close(self) -> None:
        with self._all_conns_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
