"""Mac mini 汇总器：聚合双端遥测与内容目录分片，输出全局快照与 OneDrive 日报/周报。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .catalog import merge_unified_catalog
from .config import HubConfig
from .runtime import (
    LockBusyError,
    NodeRunLock,
    atomic_write_text,
    iso_week_key,
    now_local,
    to_local,
)

_VALID_RUN_FILE_RE = re.compile(r"^\d{4}-\d{2}\.jsonl$")
_MAX_FUTURE_SKEW = timedelta(minutes=10)
_VALID_RUN_ACTIONS = frozenset({"doctor", "auth", "sync", "report", "drain", "vpn_gate"})
_VALID_RUN_STATUSES = frozenset(
    {
        "ok",
        "no_change",
        "auth_required",
        "env_unavailable",
        "lock_busy",
        "rate_limited",
        "blocked",
        "partial",
        "invalid",
        "state_corrupted",
        "persist_failed",
        "provider_error",
        "skipped",
    }
)


def _is_valid_run_record(obj: Dict[str, Any]) -> bool:
    if obj.get("schema_version") != "ops-run/v1":
        return False
    for key in ("run_id", "node_id", "platform"):
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            return False
    if obj.get("action") not in _VALID_RUN_ACTIONS:
        return False
    if obj.get("status") not in _VALID_RUN_STATUSES:
        return False
    exit_code = obj.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return False
    if not isinstance(obj.get("metrics"), dict):
        return False
    return True


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _run_timestamp(record: Dict[str, Any]) -> datetime:
    dt = _parse_iso(record.get("finished_at") or record.get("started_at"))
    return dt if dt is not None else datetime.min.replace(tzinfo=timezone.utc)


def _load_all_runs(cfg: HubConfig, current: datetime) -> List[Dict[str, Any]]:
    runs_root = cfg.ops_root / "runs"
    records: List[Dict[str, Any]] = []
    if not runs_root.is_dir():
        return records
    cur_month = current.strftime("%Y-%m")
    prev_month_dt = current.replace(day=1) - timedelta(days=1)
    allowed_names = {f"{cur_month}.jsonl", f"{prev_month_dt.strftime('%Y-%m')}.jsonl"}

    seen_run_ids = set()
    for node_dir in sorted(runs_root.iterdir()):
        if not node_dir.is_dir():
            continue
        for jsonl in sorted(node_dir.iterdir()):
            if not jsonl.is_file():
                continue
            if not _VALID_RUN_FILE_RE.match(jsonl.name) or jsonl.name not in allowed_names:
                continue
            try:
                content = jsonl.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in content.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                    if not isinstance(obj, dict) or not _is_valid_run_record(obj):
                        continue
                    rid = obj.get("run_id")
                    if rid:
                        rid_key = (str(obj.get("node_id") or node_dir.name), str(rid))
                        if rid_key in seen_run_ids:
                            continue
                        seen_run_ids.add(rid_key)
                    records.append(obj)
                except json.JSONDecodeError:
                    continue
    return records


def _load_node_profiles(cfg: HubConfig) -> Dict[str, Dict[str, Any]]:
    nodes_root = cfg.ops_root / "nodes"
    profiles: Dict[str, Dict[str, Any]] = {}
    if not nodes_root.is_dir():
        return profiles
    for node_dir in sorted(nodes_root.iterdir()):
        pfile = node_dir / "node_profile.json"
        if pfile.is_file():
            try:
                profiles[node_dir.name] = json.loads(pfile.read_text(encoding="utf-8", errors="replace"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
    return profiles


def _health_for_status(status: Optional[str], planned: bool) -> str:
    if planned:
        return "planned"
    if status in ("ok", "no_change", "skipped"):
        return "green"
    if status in ("partial", "rate_limited", "lock_busy", None):
        return "yellow"
    return "red"


def aggregate_all(
    cfg: HubConfig,
    *,
    now: Optional[datetime] = None,
    write_weekly: bool = False,
    allow_non_aggregator: bool = False,
) -> Dict[str, Any]:
    if cfg.deliverable_root is None:
        raise ValueError("deliverable_root 尚未配置，无法执行汇总")
    if cfg.node_id != "mac-intl" and not allow_non_aggregator:
        raise ValueError("仅允许 mac-intl 节点执行汇总写入，若需应急执行请传入 --allow-non-aggregator")

    lock_path = cfg.state_root / "locks" / "aggregate.lock"
    try:
        with NodeRunLock(lock_path):
            return _aggregate_all_locked(cfg, now=now, write_weekly=write_weekly)
    except LockBusyError:
        return {
            "ok": True,
            "exit_code": 12,
            "status": "lock_busy",
            "message": "已有汇总任务正在运行，本次跳过",
        }


def _aggregate_all_locked(
    cfg: HubConfig,
    *,
    now: Optional[datetime] = None,
    write_weekly: bool = False,
) -> Dict[str, Any]:

    current = to_local(now, cfg.timezone) if now else now_local(cfg.timezone)
    today_prefix = current.strftime("%Y-%m-%d")
    month_key = current.strftime("%Y-%m")
    week_key = iso_week_key(current)

    all_runs = _load_all_runs(cfg, current)
    node_profiles = _load_node_profiles(cfg)
    catalog_summary = merge_unified_catalog(cfg)

    action_items: List[Dict[str, Any]] = []
    nodes_summary: Dict[str, Any] = {}

    # 1. 节点心跳、时钟漂移与 VPN 门禁评估
    for node_id, meta in cfg.nodes_meta.items():
        profile = node_profiles.get(node_id)
        node_runs = [r for r in all_runs if r.get("node_id") == node_id and not r.get("dry_run")]
        last_ts = None
        clock_skew = False
        future_limit = current + _MAX_FUTURE_SKEW

        profile_ts = _parse_iso(profile.get("updated_at")) if (profile and profile.get("updated_at")) else None
        if profile_ts is not None:
            if profile_ts > future_limit:
                clock_skew = True
            else:
                last_ts = profile_ts

        for r in node_runs:
            ts = _parse_iso(r.get("finished_at") or r.get("started_at"))
            if ts is None:
                continue
            if ts > future_limit:
                clock_skew = True
                continue
            if last_ts is None or ts > last_ts:
                last_ts = ts

        stale_hours = int(meta.get("heartbeat_stale_hours", 48))
        stale = last_ts is None or (current - last_ts) > timedelta(hours=stale_hours)
        has_enabled = any(c.enabled for c in cfg.collectors_for_node(node_id, only_enabled=False))

        vpn_runs = [r for r in node_runs if r.get("platform") == "vpn_gate"]
        vpn_runs.sort(key=_run_timestamp)
        latest_vpn_run = vpn_runs[-1] if vpn_runs else None
        vpn_profile = (profile or {}).get("vpn_gate_last")
        vpn_failed = False
        vpn_reason: Optional[str] = None
        if isinstance(vpn_profile, dict) and vpn_profile.get("ok") is False:
            vpn_failed = True
            vpn_reason = str(vpn_profile.get("reason") or "")
        elif latest_vpn_run is not None and int(latest_vpn_run.get("exit_code", 0) or 0) != 0:
            latest_vpn_ts = _run_timestamp(latest_vpn_run)
            resolved_by_profile = (
                isinstance(vpn_profile, dict)
                and vpn_profile.get("ok") is True
                and profile_ts is not None
                and profile_ts <= future_limit
                and profile_ts >= latest_vpn_ts
            )
            if not resolved_by_profile:
                vpn_failed = True
                vpn_reason = str(
                    latest_vpn_run.get("action_required")
                    or latest_vpn_run.get("message")
                    or ""
                )

        nodes_summary[node_id] = {
            "display_name": meta.get("display_name", node_id),
            "last_heartbeat": to_local(last_ts, cfg.timezone).isoformat() if last_ts else None,
            "stale": stale,
            "clock_skew": clock_skew,
            "git_branch": (profile or {}).get("git_branch"),
            "git_commit": (profile or {}).get("git_commit"),
            "branch_mismatch": bool((profile or {}).get("branch_mismatch", False)),
            "vpn_gate_last": vpn_profile,
        }
        if has_enabled and stale:
            action_items.append(
                {
                    "node_id": node_id,
                    "platform": "node_heartbeat",
                    "severity": "yellow",
                    "reason": f"{meta.get('display_name', node_id)} 超过 {stale_hours} 小时未回传心跳",
                    "error_bundle_rel_path": None,
                }
            )
        if clock_skew:
            action_items.append(
                {
                    "node_id": node_id,
                    "platform": "clock_skew",
                    "severity": "yellow",
                    "reason": f"{meta.get('display_name', node_id)} 检测到异常未来时间戳（时钟超前）",
                    "error_bundle_rel_path": None,
                }
            )
        if vpn_failed:
            action_items.append(
                {
                    "node_id": node_id,
                    "platform": "vpn_gate",
                    "severity": "red",
                    "reason": vpn_reason or f"{meta.get('display_name', node_id)} VPN 门禁熔断",
                    "error_bundle_rel_path": None,
                }
            )
        if profile and profile.get("branch_mismatch"):
            action_items.append(
                {
                    "node_id": node_id,
                    "platform": "branch_guard",
                    "severity": "yellow",
                    "reason": (
                        f"{meta.get('display_name', node_id)} 当前分支 `{profile.get('git_branch')}` "
                        f"与期望分支 `{profile.get('expected_branch')}` 不一致"
                    ),
                    "error_bundle_rel_path": None,
                }
            )

    for sw in catalog_summary.get("shard_warnings") or []:
        if isinstance(sw, dict):
            action_items.append(
                {
                    "node_id": str(sw.get("node_id") or cfg.node_id),
                    "platform": str(sw.get("platform") or "catalog"),
                    "severity": "yellow",
                    "reason": str(sw.get("message") or sw.get("code") or "分片索引完整性校验警告"),
                    "error_bundle_rel_path": None,
                }
            )

    # 2. 10 平台聚合状态
    platforms_summary: Dict[str, Any] = {}
    for spec in cfg.collectors:
        plat_runs = [
            r
            for r in all_runs
            if r.get("platform") == spec.id
            and r.get("action") in ("sync", "drain")
            and not r.get("dry_run")
        ]
        plat_runs.sort(key=_run_timestamp)
        substantive_runs = [
            r for r in plat_runs if r.get("status") not in ("lock_busy", "skipped")
        ]
        latest = substantive_runs[-1] if substantive_runs else (plat_runs[-1] if plat_runs else None)
        today_new = 0
        for r in plat_runs:
            ts = _parse_iso(r.get("started_at"))
            if ts and to_local(ts, cfg.timezone).strftime("%Y-%m-%d") == today_prefix:
                if r.get("action") == "sync":
                    today_new += int((r.get("metrics") or {}).get("fetched_new", 0) or 0)

        planned = (not spec.enabled) and spec.status == "planned"
        latest_status = latest.get("status") if latest else None
        health = _health_for_status(latest_status, planned)
        latest_metrics = (latest.get("metrics") or {}) if latest else {}

        stale_platform_reason: Optional[str] = None
        if not planned and latest is not None and health == "green":
            node_stale_hours = int((cfg.nodes_meta.get(spec.node) or {}).get("heartbeat_stale_hours", 48))
            latest_ts = _parse_iso(latest.get("finished_at") or latest.get("started_at"))
            if latest_ts is not None and (current - latest_ts) > timedelta(hours=node_stale_hours):
                health = "yellow"
                stale_platform_reason = (
                    f"{spec.display_name} 超过 {node_stale_hours} 小时未完成有效同步"
                )

        platforms_summary[spec.id] = {
            "display_name": spec.display_name,
            "node_id": spec.node,
            "region": spec.region,
            "enabled": spec.enabled,
            "health": health,
            "last_status": latest_status,
            "last_run_at": (latest or {}).get("finished_at"),
            "today_new": today_new,
            "pending_queue": int(latest_metrics.get("pending_queue", 0) or 0),
            "dead_letter": int(latest_metrics.get("dead_letter", 0) or 0),
            "catalog_items": int(catalog_summary["by_platform"].get(spec.id, 0)),
            "action_required": (latest or {}).get("action_required") or stale_platform_reason,
            "error_bundle_rel_path": (latest or {}).get("error_bundle_rel_path"),
        }

        if not planned and latest:
            reason = latest.get("action_required") or stale_platform_reason
            if health == "red" and not reason:
                reason = f"{spec.display_name} 最近一次同步失败（status={latest_status or 'unknown'}），请检查报错包"
            if reason:
                action_items.append(
                    {
                        "node_id": spec.node,
                        "platform": spec.id,
                        "severity": "red" if health == "red" else "yellow",
                        "reason": str(reason),
                        "error_bundle_rel_path": latest.get("error_bundle_rel_path"),
                    }
                )

    overall_health = "green"
    non_planned_healths = [p["health"] for p in platforms_summary.values() if p["health"] != "planned"]
    if any(item["severity"] == "red" for item in action_items) or "red" in non_planned_healths:
        overall_health = "red"
    elif any(item["severity"] == "yellow" for item in action_items) or "yellow" in non_planned_healths:
        overall_health = "yellow"

    snapshot = {
        "schema_version": "latest-status/v1",
        "generated_at": current.isoformat(),
        "overall_health": overall_health,
        "nodes": nodes_summary,
        "platforms": platforms_summary,
        "action_required_items": action_items,
        "catalog_summary": {
            "total_items": catalog_summary["total_items"],
            "by_platform": catalog_summary["by_platform"],
            "by_media_type": catalog_summary["by_media_type"],
            "with_transcript": catalog_summary["with_transcript"],
            "with_summary": catalog_summary["with_summary"],
        },
    }
    snapshot_path = cfg.ops_root / "snapshot" / "latest_status.json"
    atomic_write_text(snapshot_path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")

    daily_path = cfg.reports_root / "daily" / month_key / f"{today_prefix}_采集日报.md"
    atomic_write_text(daily_path, _render_daily_report(snapshot, today_prefix, cfg.timezone))

    weekly_rel: Optional[str] = None
    if write_weekly:
        weekly_path = cfg.reports_root / "weekly" / f"{week_key}_采集周报.md"
        atomic_write_text(weekly_path, _render_weekly_report(snapshot, all_runs, current, week_key))
        weekly_rel = weekly_path.relative_to(cfg.deliverable_root).as_posix()

    return {
        "ok": True,
        "overall_health": overall_health,
        "snapshot_rel_path": snapshot_path.relative_to(cfg.deliverable_root).as_posix(),
        "daily_report_rel_path": daily_path.relative_to(cfg.deliverable_root).as_posix(),
        "weekly_report_rel_path": weekly_rel,
        "catalog_summary": catalog_summary,
        "action_required_count": len(action_items),
    }


def _light_icon(health: str) -> str:
    return {"green": "🟢", "yellow": "🟡", "red": "🔴", "planned": "⚪"}.get(health, "⚪")


def _render_daily_report(snapshot: Dict[str, Any], date_str: str, tz_name: str = "Asia/Shanghai") -> str:
    lines = [
        "---",
        f"title: 内容采集汇总日报 ({date_str})",
        "domain: 自动化内容采集与运维观测",
        "source_bot: collector-hub",
        "type: 采集日报",
        "status: 待验收",
        f"date: {date_str}",
        "---",
        "",
        f"# 内容采集汇总日报（{date_str}）",
        "",
        f"- **全局健康状态**：{_light_icon(snapshot['overall_health'])} `{snapshot['overall_health']}`",
        f"- **内容资产总库**：累计 `{snapshot['catalog_summary']['total_items']}` 篇（含逐字稿 `{snapshot['catalog_summary']['with_transcript']}` 篇，含文字总结 `{snapshot['catalog_summary']['with_summary']}` 篇）",
        f"- **生成时间 ({tz_name})**：`{snapshot['generated_at']}`",
        "",
        "## 1. 今日需人工介入清单",
        "",
    ]
    actions = snapshot.get("action_required_items") or []
    if not actions:
        lines.append("🟢 今日无需人工介入，所有已启用采集任务均正常。")
    else:
        for item in actions:
            icon = "🔴" if item["severity"] == "red" else "🟡"
            err_hint = (
                f"（脱敏排障包：`{item['error_bundle_rel_path']}`）"
                if item.get("error_bundle_rel_path")
                else ""
            )
            lines.append(
                f"- {icon} **[{item['node_id']} / {item['platform']}]** {item['reason']}{err_hint}"
            )

    lines += [
        "",
        "## 2. 已启用平台采集状态总览",
        "",
        "| 平台 | 节点 | 状态灯 | 最近结果 | 今日新增 | 待办积压 | 死信 | 资产目录数 |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    planned_count = 0
    for pid, pinfo in snapshot["platforms"].items():
        if pinfo["health"] == "planned":
            planned_count += 1
            continue
        lines.append(
            f"| {pinfo['display_name']} (`{pid}`) | `{pinfo['node_id']}` | "
            f"{_light_icon(pinfo['health'])} `{pinfo['health']}` | "
            f"`{pinfo['last_status'] or '-'}` | {pinfo['today_new']} | "
            f"{pinfo['pending_queue']} | {pinfo['dead_letter']} | {pinfo['catalog_items']} |"
        )
    if planned_count > 0:
        lines.append("")
        lines.append(f"> 注：另有 {planned_count} 个规划中平台尚未启用，已默认折叠。")

    lines += [
        "",
        "## 3. 双节点心跳与版本",
        "",
        "| 节点 | 最近心跳 | 分支 / Commit | 状态 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for nid, ninfo in snapshot["nodes"].items():
        hb = ninfo.get("last_heartbeat") or "尚无回传"
        ver = f"`{ninfo.get('git_branch') or '-'}` @ `{ninfo.get('git_commit') or '-'}`"
        st = "🟡 超时/未回报" if ninfo.get("stale") else "🟢 正常"
        lines.append(f"| {ninfo['display_name']} (`{nid}`) | `{hb}` | {ver} | {st} |")

    return "\n".join(lines) + "\n"


def _render_weekly_report(
    snapshot: Dict[str, Any],
    all_runs: List[Dict[str, Any]],
    current: datetime,
    week_key: str,
) -> str:
    cutoff = current - timedelta(days=7)
    weekly_new: Dict[str, int] = {}
    weekly_failures: Dict[str, int] = {}
    for r in all_runs:
        if r.get("action") != "sync" or r.get("dry_run"):
            continue
        ts = _parse_iso(r.get("started_at"))
        if ts and ts >= cutoff:
            plat = str(r.get("platform") or "unknown")
            weekly_new[plat] = weekly_new.get(plat, 0) + int(
                (r.get("metrics") or {}).get("fetched_new", 0) or 0
            )
            if int(r.get("exit_code", 0) or 0) != 0:
                weekly_failures[plat] = weekly_failures.get(plat, 0) + 1

    date_str = current.strftime("%Y-%m-%d")
    lines = [
        "---",
        f"title: 内容采集周报 ({week_key})",
        "domain: 自动化内容采集与运维观测",
        "source_bot: collector-hub",
        "type: 采集周报",
        "status: 待验收",
        f"date: {date_str}",
        "---",
        "",
        f"# 内容采集周报（{week_key}）",
        "",
        f"- **近 7 天总新增**：`{sum(weekly_new.values())}` 篇",
        f"- **资产总库存量**：`{snapshot['catalog_summary']['total_items']}` 篇",
        "",
        "| 平台 | 近 7 天新增 | 近 7 天异常次数 | 当前资产库总量 |",
        "| :--- | ---: | ---: | ---: |",
    ]
    weekly_planned = 0
    for pid, pinfo in snapshot["platforms"].items():
        if pinfo["health"] == "planned":
            weekly_planned += 1
            continue
        lines.append(
            f"| {pinfo['display_name']} (`{pid}`) | {weekly_new.get(pid, 0)} | "
            f"{weekly_failures.get(pid, 0)} | {pinfo['catalog_items']} |"
        )
    if weekly_planned > 0:
        lines.append("")
        lines.append(f"> 注：另有 {weekly_planned} 个规划中平台尚未启用，已默认折叠。")
    return "\n".join(lines) + "\n"
