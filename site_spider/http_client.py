"""Resilient, pause/stop-aware HTTP client built on Python's standard library."""

from __future__ import annotations

import gzip
import http.client
import json
import random
import ssl
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass
from typing import Any, Callable


class CrawlStoppedError(Exception):
    """Raised when a crawl job is explicitly stopped during network I/O or backoff."""


@dataclass
class HttpResponse:
    url: str  # Final URL after redirects
    status: int
    content_type: str
    body: bytes
    headers: dict[str, str]

    def text(self) -> str:
        charset = "utf-8"
        if "charset=" in self.content_type.lower():
            part = self.content_type.lower().split("charset=", 1)[1]
            charset = part.split(";", 1)[0].strip().strip('"').strip("'") or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class ResilientHttpClient:
    """Thread-safe HTTP client with polite jitter delay, exponential backoff, proxy, and pause/stop hooks."""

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
        pause_check: Callable[[], None] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.accept_language = accept_language
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self.verify_ssl = verify_ssl
        self.pause_check = pause_check
        self.stop_event = stop_event

        if verify_ssl:
            self._ssl_ctx = ssl.create_default_context()
        else:
            self._ssl_ctx = ssl._create_unverified_context()

        handlers: list[Any] = [urllib.request.HTTPSHandler(context=self._ssl_ctx)]
        proxies: dict[str, str] = {}
        if http_proxy:
            proxies["http"] = http_proxy
        if https_proxy:
            proxies["https"] = https_proxy
        if proxies:
            handlers.insert(0, urllib.request.ProxyHandler(proxies))

        self._opener = urllib.request.build_opener(*handlers)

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

    def _decompress(self, raw: bytes, encoding: str) -> bytes:
        enc = (encoding or "").lower().strip()
        if enc == "gzip":
            try:
                return gzip.decompress(raw)
            except Exception:
                return raw
        if enc == "deflate":
            try:
                return zlib.decompress(raw)
            except Exception:
                try:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
                except Exception:
                    return raw
        return raw

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        max_bytes: int = 12 * 1024 * 1024,
        allow_non_2xx: bool = False,
    ) -> HttpResponse:
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": self.accept_language,
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
        }
        if headers:
            req_headers.update(headers)

        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            if self.stop_event is not None and self.stop_event.is_set():
                raise CrawlStoppedError("Task stopped")
            if self.pause_check is not None:
                self.pause_check()

            if self.delay > 0:
                self._sleep_interruptible(self.delay * random.uniform(0.7, 1.3))

            req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    status = int(getattr(resp, "status", 200))
                    final_url = resp.geturl() or url
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    content_type = resp_headers.get("content-type", "")
                    raw = resp.read(max_bytes)
                    raw = self._decompress(raw, resp_headers.get("content-encoding", ""))
                    return HttpResponse(
                        url=final_url,
                        status=status,
                        content_type=content_type,
                        body=raw,
                        headers=resp_headers,
                    )
            except urllib.error.HTTPError as exc:
                last_err = exc
                status = int(exc.code)
                if allow_non_2xx and status in (400, 401, 403, 404, 405, 410, 451):
                    resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                    return HttpResponse(
                        url=exc.geturl() or url,
                        status=status,
                        content_type=resp_headers.get("content-type", ""),
                        body=b"",
                        headers=resp_headers,
                    )
                if status in (400, 401, 403, 404, 405, 410, 451):
                    raise
                if attempt < self.retries:
                    backoff = min(15.0, (1.5 ** attempt) + random.uniform(0.2, 0.8))
                    self._sleep_interruptible(backoff)
            except CrawlStoppedError:
                raise
            except (
                urllib.error.URLError,
                ssl.SSLError,
                TimeoutError,
                http.client.HTTPException,
                ConnectionError,
                OSError,
            ) as exc:
                last_err = exc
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
            resp = self.request(url, method=method, headers=req_headers, data=data)
            try:
                result = json.loads(resp.body)
                if validate:
                    if not isinstance(result, dict):
                        raise ValueError("API 响应不是 JSON 对象")
                    validate(result)
                return result
            except ValueError:
                if attempt == attempts:
                    raise
                self._sleep_interruptible(min(15.0, 1.5 ** attempt))
