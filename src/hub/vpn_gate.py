"""Mac mini 全局 TUN 出口探测门禁（VPN Gate）。

无需代理端口配置，直接通过轻量 HTTPS 请求核验：
1. 当前公网出口国家码不在 blocked_country_codes（默认 ["CN"]）中；
2. 至少一个海外连通性目标地址可达。
任一条件不满足即熔断返回 ok=False，避免海外采集任务在断流时裸奔触发风控。
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

HttpFetchFn = Callable[[str, float], tuple[int, str]]

_ISO2_RE = re.compile(r"^[A-Z]{2}$")
_CN_ALIASES = {"CHINA", "PEOPLE'S REPUBLIC OF CHINA", "PRC", "CN", "中国"}


def _normalize_country_code(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    val = raw.strip().upper()
    if not val:
        return None
    if val in _CN_ALIASES:
        return "CN"
    if _ISO2_RE.match(val):
        return val
    return None


@dataclass
class VpnGateResult:
    ok: bool
    exit_code: int
    country_code: Optional[str]
    ip_masked: Optional[str]
    probe_url: Optional[str]
    connectivity_ok: bool
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _is_disallowed_ip(ip_obj: ipaddress._BaseAddress) -> bool:
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _validate_https_url(url: str, *, resolve_dns: bool = False) -> Optional[str]:
    if not isinstance(url, str) or not url.strip():
        return "URL 为空"
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError as exc:
        return f"URL 解析失败: {exc}"
    if parts.scheme.lower() != "https" or not parts.hostname:
        return f"仅允许 https:// 协议且必须包含主机名: {parts.scheme or 'empty'}"
    host = parts.hostname.strip().rstrip(".")
    if host.lower() == "localhost" or host.lower().endswith(".local"):
        return f"禁止访问本地主机: {host}"
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None and _is_disallowed_ip(ip_literal):
        return f"禁止访问私网/回环 IP: {host}"
    if resolve_dns and ip_literal is None:
        try:
            infos = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            return f"DNS 解析失败: {exc}"
        for info in infos:
            addr_raw = info[4][0].split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(addr_raw)
            except ValueError:
                continue
            if _is_disallowed_ip(resolved_ip):
                return f"目标域名解析到受限地址: {addr_raw}"
    return None


def _default_fetch(url: str, timeout: float) -> tuple[int, str]:
    err = _validate_https_url(url, resolve_dns=True)
    if err:
        raise ValueError(err)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "collector-hub-vpn-gate/0.1"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read(16384).decode("utf-8", errors="replace")
        return int(getattr(resp, "status", 200)), body


def _mask_ip(ip: Optional[str]) -> Optional[str]:
    if not ip:
        return None
    if "." in ip:
        parts = ip.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.*.*"
    if ":" in ip:
        parts = ip.split(":")
        return ":".join(parts[:3]) + ":*"
    return "[MASKED]"


def check_vpn_gate(
    *,
    probe_urls: Iterable[str],
    blocked_country_codes: Iterable[str] = ("CN",),
    connectivity_check_urls: Iterable[str] = ("https://www.youtube.com/generate_204",),
    timeout_sec: float = 8.0,
    fetch_fn: Optional[HttpFetchFn] = None,
    max_retries: int = 1,
) -> VpnGateResult:
    fetcher = fetch_fn or _default_fetch
    blocked = {
        (_normalize_country_code(c) or c.strip().upper())
        for c in blocked_country_codes
        if isinstance(c, str) and c.strip()
    }
    retries = max(0, int(max_retries))

    country_code: Optional[str] = None
    ip_raw: Optional[str] = None
    used_probe: Optional[str] = None
    probe_errors: List[str] = []

    if isinstance(probe_urls, str):
        probe_list = [probe_urls]
    else:
        probe_list = list(probe_urls)
    if isinstance(connectivity_check_urls, str):
        conn_raw_list = [connectivity_check_urls]
    else:
        conn_raw_list = list(connectivity_check_urls)

    for url in probe_list:
        if not isinstance(url, str) or not url.strip():
            continue
        url_err = _validate_https_url(url, resolve_dns=False)
        if url_err:
            probe_errors.append(f"{url}: {url_err}")
            continue
        for attempt in range(retries + 1):
            try:
                status, body = fetcher(url, timeout_sec)
                if status >= 500 and attempt < retries:
                    probe_errors.append(f"{url}: HTTP {status}")
                    continue
                if status >= 400:
                    probe_errors.append(f"{url}: HTTP {status}")
                    break
                data = json.loads(body)
                if not isinstance(data, dict):
                    probe_errors.append(f"{url}: 响应 JSON 非对象")
                    break
                cc_raw = data.get("country_code") or data.get("country") or data.get("countryCode")
                cc_norm = _normalize_country_code(cc_raw)
                raw_ip_val = data.get("ip") or data.get("query")
                ip_raw = str(raw_ip_val) if raw_ip_val is not None else None
                if cc_norm:
                    country_code = cc_norm
                    used_probe = url
                    break
                probe_errors.append(f"{url}: 国家码字段无效 ({cc_raw!r})")
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError, TypeError) as exc:
                probe_errors.append(f"{url}: {exc}")
                if attempt >= retries:
                    break
        if country_code:
            break

    if not country_code:
        return VpnGateResult(
            ok=False,
            exit_code=11,
            country_code=None,
            ip_masked=None,
            probe_url=used_probe,
            connectivity_ok=False,
            reason=f"出口 IP 探测失败: {'; '.join(probe_errors) or '无可用探测地址'}",
        )

    if country_code in blocked:
        return VpnGateResult(
            ok=False,
            exit_code=11,
            country_code=country_code,
            ip_masked=_mask_ip(ip_raw),
            probe_url=used_probe,
            connectivity_ok=False,
            reason=f"当前出口国家码为 {country_code}（位于阻断列表 {sorted(blocked)}），疑似全局 TUN 未生效",
        )

    connectivity_ok = False
    conn_errors: List[str] = []
    check_list = [u for u in conn_raw_list if isinstance(u, str) and u.strip()]
    if not check_list:
        return VpnGateResult(
            ok=False,
            exit_code=11,
            country_code=country_code,
            ip_masked=_mask_ip(ip_raw),
            probe_url=used_probe,
            connectivity_ok=False,
            reason="未配置海外连通性校验地址 (connectivity_check_urls 为空)",
        )

    for url in check_list:
        url_err = _validate_https_url(url, resolve_dns=False)
        if url_err:
            conn_errors.append(f"{url}: {url_err}")
            continue
        for attempt in range(retries + 1):
            try:
                status, _ = fetcher(url, timeout_sec)
                if 200 <= status < 400:
                    connectivity_ok = True
                    break
                conn_errors.append(f"{url}: HTTP {status}")
                if status < 500 or attempt >= retries:
                    break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError) as exc:
                conn_errors.append(f"{url}: {exc}")
                if attempt >= retries:
                    break
        if connectivity_ok:
            break

    if not connectivity_ok:
        return VpnGateResult(
            ok=False,
            exit_code=11,
            country_code=country_code,
            ip_masked=_mask_ip(ip_raw),
            probe_url=used_probe,
            connectivity_ok=False,
            reason=f"出口国家为 {country_code}，但海外目标连通性校验失败: {'; '.join(conn_errors)}",
        )

    return VpnGateResult(
        ok=True,
        exit_code=0,
        country_code=country_code,
        ip_masked=_mask_ip(ip_raw),
        probe_url=used_probe,
        connectivity_ok=True,
        reason=f"全局 TUN 出口校验通过 ({country_code})",
    )
