"""Mac mini 全局 TUN 出口探测门禁（VPN Gate）。

无需代理端口配置，直接通过轻量 HTTPS 请求核验：
1. 当前公网出口国家码不在 blocked_country_codes（默认 ["CN"]）中；
2. 至少一个海外连通性目标地址可达。
任一条件不满足即熔断返回 ok=False，避免海外采集任务在断流时裸奔触发风控。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional

HttpFetchFn = Callable[[str, float], tuple[int, str]]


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


def _default_fetch(url: str, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "collector-hub-vpn-gate/0.1"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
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
) -> VpnGateResult:
    fetcher = fetch_fn or _default_fetch
    blocked = {c.upper() for c in blocked_country_codes}

    country_code: Optional[str] = None
    ip_raw: Optional[str] = None
    used_probe: Optional[str] = None
    probe_errors: List[str] = []

    for url in probe_urls:
        try:
            status, body = fetcher(url, timeout_sec)
            if status >= 400:
                probe_errors.append(f"{url}: HTTP {status}")
                continue
            data = json.loads(body)
            cc = data.get("country_code") or data.get("country") or data.get("countryCode")
            ip_raw = data.get("ip") or data.get("query")
            if isinstance(cc, str) and cc.strip():
                country_code = cc.strip().upper()
                used_probe = url
                break
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            probe_errors.append(f"{url}: {exc}")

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
    check_list = list(connectivity_check_urls)
    if not check_list:
        connectivity_ok = True
    else:
        for url in check_list:
            try:
                status, _ = fetcher(url, timeout_sec)
                if 200 <= status < 400:
                    connectivity_ok = True
                    break
                conn_errors.append(f"{url}: HTTP {status}")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                conn_errors.append(f"{url}: {exc}")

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
