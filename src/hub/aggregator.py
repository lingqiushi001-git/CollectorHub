"""Mac mini 汇总器：聚合双端遥测与内容目录分片，输出全局快照与 OneDrive 日报/周报。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .catalog import merge_unified_catalog
from .config import HubConfig


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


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


def _load_all_runs(cfg: HubConfig) -> List[Dict[str, Any]]:
    runs_root = cfg.ops_root / "runs"
    records: List[Dict[str, Any]] = []
    if not runs_root.is_dir():
        return records
    for jsonl in sorted(runs_root.rglob("*.jsonl")):
        for line in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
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
                profiles[node_dir.name] = json.loads(pfile.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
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
) -> Dict[str, Any]:
    if cfg.deliverable_root is None:
        raise ValueError("deliverable_root 尚未配置，无法执行汇总")

    current = now or _utc_now()
    today_prefix = current.strftime("%Y-%m-%d")
    month_key = current.strftime("%Y-%m")
    week_key = current.strftime("%Y-W%W")

    all_runs = _load_all_runs(cfg)
    node_profiles = _load_node_profiles(cfg)
    catalog_summary = merge_unified_catalog(cfg)

    action_items: List[Dict[str, Any]] = []
    nodes_summary: Dict[str, Any] = {}

    # 1. 节点心跳健康评估
    for node_id, meta in cfg.nodes_meta.items():
        profile = node_profiles.get(node_id)
        node_runs = [r for r in all_runs if r.get("node_id") == node_id]
        last_ts = None
        if profile and profile.get("updated_at"):
            last_ts = _parse_iso(profile["updated_at"])
        for r in node_runs:
            ts = _parse_iso(r.get("finished_at") or r.get("started_at"))
            if ts and (last_ts is None or ts > last_ts):
                last_ts = ts

        stale_hours = int(meta.get("heartbeat_stale_hours", 48))
        stale = last_ts is None or (current - last_ts) > timedelta(hours=stale_hours)
        has_enabled = any(c.enabled for c in cfg.collectors_for_node(node_id, only_enabled=False))

        nodes_summary[node_id] = {
            "display_name": meta.get("display_name", node_id),
            "last_heartbeat": last_ts.isoformat() if last_ts else None,
            "stale": stale,
            "git_branch": (profile or {}).get("git_branch"),
            "git_commit": (profile or {}).get("git_commit"),
            "vpn_gate_last": (profile or {}).get("vpn_gate_last"),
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

    # 2. 10 平台聚合状态
    platforms_summary: Dict[str, Any] = {}
    for spec in cfg.collectors:
        plat_runs = [
            r for r in all_runs if r.get("platform") == spec.id and r.get("action") == "sync"
        ]
        plat_runs.sort(key=lambda r: str(r.get("finished_at") or r.get("started_at") or ""))
        latest = plat_runs[-1] if plat_runs else None
        today_new = sum(
            int((r.get("metrics") or {}).get("fetched_new", 0) or 0)
            for r in plat_runs
            if str(r.get("started_at") or "").startswith(today_prefix)
        )
        planned = (not spec.enabled) and spec.status == "planned"
        latest_status = latest.get("status") if latest else None
        health = _health_for_status(latest_status, planned)
        latest_metrics = (latest.get("metrics") or {}) if latest else {}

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
            "action_required": (latest or {}).get("action_required"),
            "error_bundle_rel_path": (latest or {}).get("error_bundle_rel_path"),
        }

        if not planned and latest and latest.get("action_required"):
            action_items.append(
                {
                    "node_id": spec.node,
                    "platform": spec.id,
                    "severity": "red" if health == "red" else "yellow",
                    "reason": str(latest["action_required"]),
                    "error_bundle_rel_path": latest.get("error_bundle_rel_path"),
                }
            )

    overall_health = "green"
    if any(item["severity"] == "red" for item in action_items):
        overall_health = "red"
    elif any(item["severity"] == "yellow" for item in action_items):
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
    _atomic_write_text(snapshot_path, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")

    daily_path = cfg.reports_root / "daily" / month_key / f"{today_prefix}_采集日报.md"
    _atomic_write_text(daily_path, _render_daily_report(snapshot, today_prefix))

    weekly_rel: Optional[str] = None
    if write_weekly:
        weekly_path = cfg.reports_root / "weekly" / f"{week_key}_采集周报.md"
        _atomic_write_text(weekly_path, _render_weekly_report(snapshot, all_runs, current, week_key))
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


def _render_daily_report(snapshot: Dict[str, Any], date_str: str) -> str:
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
        f"- **生成时间 (UTC)**：`{snapshot['generated_at']}`",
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
        "## 2. 10 平台采集状态总览",
        "",
        "| 平台 | 节点 | 状态灯 | 最近结果 | 今日新增 | 待办积压 | 死信 | 资产目录数 |",
        "| :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: |",
    ]
    for pid, pinfo in snapshot["platforms"].items():
        lines.append(
            f"| {pinfo['display_name']} (`{pid}`) | `{pinfo['node_id']}` | "
            f"{_light_icon(pinfo['health'])} `{pinfo['health']}` | "
            f"`{pinfo['last_status'] or '-'}` | {pinfo['today_new']} | "
            f"{pinfo['pending_queue']} | {pinfo['dead_letter']} | {pinfo['catalog_items']} |"
        )

    lines += [
        "",
        "## 3. 双节点心跳与版本",
        "",
        "| 节点 | 最近心跳 (UTC) | 分支 / Commit | 状态 |",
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
        if r.get("action") != "sync":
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
    for pid, pinfo in snapshot["platforms"].items():
        lines.append(
            f"| {pinfo['display_name']} (`{pid}`) | {weekly_new.get(pid, 0)} | "
            f"{weekly_failures.get(pid, 0)} | {pinfo['catalog_items']} |"
        )
    return "\n".join(lines) + "\n"
