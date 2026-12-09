"""Bounded, single-hop GETs for public pages, robots files and render resources."""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import zlib
from dataclasses import dataclass
from urllib.parse import quote, urlsplit, urlunsplit

from ..http_client import HttpResponse

BODY_LIMIT = 2_000_000
REDIRECTS = {301, 302, 303, 307, 308}
RESPONSE_FIELDS = {"content-type", "content-length", "content-encoding", "content-range",
                   "x-robots-tag", "location", "retry-after"}


class FetchError(Exception):
    """The requested evidence could not be collected."""


def _public_ip(value: str) -> bool:
    address = ipaddress.ip_address(value)
    if getattr(address, "ipv4_mapped", None):
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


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


def get(url: str, headers: dict[str, str], timeout: float, limit: int = BODY_LIMIT) -> Response:
    parts = urlsplit(public_url(url))
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    sent = {**headers, "Host": parts.netloc, "Connection": "close"}
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not addresses or any(not _public_ip(record[4][0]) for record in addresses):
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
        conn.request("GET", target, headers=sent)
        with conn.getresponse() as response:
            fields = {k.lower(): v for k, v in response.getheaders()}
            data, truncated = _body(response, limit)
            return Response(url, response.status, fields.get("content-type", ""), data, fields, sent, truncated)
    except (OSError, http.client.HTTPException, zlib.error) as exc:
        raise FetchError(f"未能读取网页响应（{exc}）。") from exc
    finally:
        conn.close()
