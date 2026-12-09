"""Bounded, single-hop GETs for public pages, robots files and render resources."""

from __future__ import annotations

import base64
import contextvars
import http.client
import ipaddress
import re
import socket
import ssl
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from ..http_client import HttpResponse

BODY_LIMIT = 2_000_000
REDIRECTS = {301, 302, 303, 307, 308}
RESPONSE_FIELDS = {"content-type", "content-length", "content-encoding", "content-range",
                   "x-robots-tag", "location", "retry-after"}
# Standard Fake-IP virtual pools used by local TUN proxies (Clash/Mihomo/Surge/Sing-box).
FAKE_IP_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("fdfe:dcba:9876::/48"),
    ipaddress.ip_network("fc00::/18"),
)


@dataclass(frozen=True)
class NetworkOptions:
    allow_fake_ip: bool = False
    http_proxy: str = ""
    https_proxy: str = ""


_OPTIONS: contextvars.ContextVar[NetworkOptions] = contextvars.ContextVar(
    "site_spider_simulation_network_options",
    default=NetworkOptions(),
)


def current_options() -> NetworkOptions:
    return _OPTIONS.get()


@contextmanager
def use_options(
    *,
    allow_fake_ip: bool | None = None,
    http_proxy: str | None = None,
    https_proxy: str | None = None,
):
    current = _OPTIONS.get()
    updated = NetworkOptions(
        allow_fake_ip=current.allow_fake_ip if allow_fake_ip is None else bool(allow_fake_ip),
        http_proxy=current.http_proxy if http_proxy is None else http_proxy.strip(),
        https_proxy=current.https_proxy if https_proxy is None else https_proxy.strip(),
    )
    token = _OPTIONS.set(updated)
    try:
        yield updated
    finally:
        _OPTIONS.reset(token)


class FetchError(Exception):
    """The requested evidence could not be collected."""


def _public_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


def _fake_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    return any(address in net for net in FAKE_IP_NETWORKS)


def _allowed_resolved_ip(value: str, *, allow_fake_ip: bool = False) -> bool:
    return _public_ip(value) or (allow_fake_ip and _fake_ip(value))


def public_url(value: str) -> str:
    raw = value.strip()
    if not raw or len(raw) > 8192 or any(ord(ch) < 32 for ch in raw) or "\\" in raw:
        raise ValueError("请输入有效的公开网页地址。")
    if not re.match(r"^[a-z][a-z\d+.-]*:", raw, re.I) or re.match(r"^[\w.-]+:\d+(?:[/?#]|$)", raw):
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        port = parts.port
    except (UnicodeError, ValueError) as exc:
        raise ValueError("网址中的主机名或端口无效。") from exc
    if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        raise ValueError("请输入不含账号密码的 HTTP 或 HTTPS 网页地址。")
    if host == "localhost" or host.endswith((".localhost", ".local")) or "%" in host:
        raise ValueError("爬虫模拟仅支持公开网页地址。")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal and not _public_ip(str(literal)):
        raise ValueError("爬虫模拟仅支持公开网页地址。")
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    safe = "/%:@!$&'()*+,;=-._~"
    return urlunsplit((parts.scheme, authority, quote(parts.path or "/", safe=safe),
                       quote(parts.query, safe=safe + "?"), ""))


@dataclass
class Response(HttpResponse):
    request_headers: dict[str, str]
    truncated: bool
    raw_headers: tuple[tuple[str, str], ...] = ()

    def text(self) -> str:
        if "charset=" not in self.content_type.lower():
            declared = re.search(br"<meta\b[^>]*?charset\s*=\s*[\"']?([\w.-]+)", self.body[:4096], re.I)
            if declared:
                try:
                    return self.body.decode(declared[1].decode("ascii"), errors="replace")
                except LookupError:
                    pass
        return super().text().lstrip("\ufeff")

    def public_headers(self) -> dict[str, str]:
        return {k: v for k, v in self.headers.items() if k in RESPONSE_FIELDS}


def _body(response: http.client.HTTPResponse, limit: int) -> tuple[bytes, bool]:
    data = response.read(limit + 1)
    partial = len(data) > limit
    encoding = response.getheader("Content-Encoding", "").lower().strip()
    if encoding in ("gzip", "deflate"):
        bits = 16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS
        try:
            data = zlib.decompressobj(bits).decompress(data, limit + 1)
        except zlib.error:
            if encoding != "deflate":
                raise
            data = zlib.decompressobj(-zlib.MAX_WBITS).decompress(data, limit + 1)
    return data[:limit], partial or len(data) > limit


def _proxy_for(scheme: str, opts: NetworkOptions) -> str:
    if scheme == "https":
        return opts.https_proxy or opts.http_proxy
    return opts.http_proxy


def _proxy_connection(
    normalized: str,
    parts,
    host: str,
    port: int,
    proxy_url: str,
    sent: dict[str, str],
    timeout: float,
) -> tuple[http.client.HTTPConnection, str, dict[str, str]]:
    proxy = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
    if proxy.scheme not in ("http", "https") or not proxy.hostname:
        raise FetchError("代理地址格式无效，仅支持 HTTP/HTTPS 代理。")
    proxy_port = proxy.port or (443 if proxy.scheme == "https" else 80)
    auth: dict[str, str] = {}
    if proxy.username is not None:
        raw = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode("utf-8")
        auth["Proxy-Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(
            proxy.hostname,
            proxy_port,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        conn.set_tunnel(host, port, headers=auth or None)
        target = parts.path + ("?" + parts.query if parts.query else "")
        return conn, target, sent
    conn = http.client.HTTPConnection(proxy.hostname, proxy_port, timeout=timeout)
    return conn, normalized, {**sent, **auth}


def get(url: str, headers: dict[str, str], timeout: float, limit: int = BODY_LIMIT) -> Response:
    return request(url, headers, timeout, limit)


def request(url: str, headers: dict[str, str], timeout: float, limit: int,
            *, method: str = "GET", body: bytes | None = None) -> Response:
    normalized = public_url(url)
    parts = urlsplit(normalized)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    opts = _OPTIONS.get()
    sent = {**headers, "Host": parts.netloc, "Connection": "close"}
    proxy_url = _proxy_for(parts.scheme, opts)
    conn: http.client.HTTPConnection | None = None
    try:
        if proxy_url:
            conn, target, req_headers = _proxy_connection(normalized, parts, host, port, proxy_url, sent, timeout)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            try:
                ipaddress.ip_address(host)
                is_literal = True
            except ValueError:
                is_literal = False
            allow_fake = opts.allow_fake_ip and not is_literal
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not addresses or any(not _allowed_resolved_ip(record[4][0], allow_fake_ip=allow_fake) for record in addresses):
                raise FetchError("目标主机未解析到公开网络地址。")
            # Dial a validated address; TLS and the Host header still use the original host.
            for index, (_, _, _, _, endpoint) in enumerate(addresses):
                try:
                    conn.sock = socket.create_connection((endpoint[0], port), timeout)
                    break
                except OSError:
                    if index == len(addresses) - 1:
                        raise
            if parts.scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
            target = parts.path + ("?" + parts.query if parts.query else "")
            req_headers = sent
        conn.request(method, target, headers=req_headers, body=body)
        with conn.getresponse() as response:
            raw_fields = tuple((k.lower(), v) for k, v in response.getheaders())
            fields = dict(raw_fields)
            data, truncated = _body(response, limit)
            return Response(
                url,
                response.status,
                fields.get("content-type", ""),
                data,
                fields,
                sent,
                truncated,
                raw_fields,
            )
    except (OSError, http.client.HTTPException, zlib.error) as exc:
        raise FetchError(f"未能读取网页响应（{exc}）。") from exc
    finally:
        if conn is not None:
            conn.close()
