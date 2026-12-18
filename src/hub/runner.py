"""节点编排执行器：串行调度、VPN 门禁、单日幂等锁、节点环境快照与脱敏报错包回传。"""

from __future__ import annotations

import json
import os
import platform as py_platform
import random
import subprocess
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .adapters import (
    NormalizedResult,
    build_invocation,
    detect_python_executable,
    normalize_output,
)
from .catalog import scan_platform_catalog
from .config import CollectorSpec, HubConfig
from .redact import redact_command, redact_text, redact_value
from .runtime import (
    LockBusyError,
    NodeRunLock,
    append_jsonl_durable,
    atomic_write_json,
    now_local,
)
from .vpn_gate import HttpFetchFn, VpnGateResult, check_vpn_gate

SubprocessRunFn = Callable[..., subprocess.CompletedProcess]

_EXIT_SEVERITY: Dict[int, int] = {
    30: 100,
    51: 95,
    52: 90,
    53: 85,
    50: 80,
    10: 75,
    11: 70,
    40: 50,
    20: 40,
    12: 10,
    0: 0,
}


def _pick_higher_severity_exit(current_exit: int, new_exit: int) -> int:
    if _EXIT_SEVERITY.get(new_exit, 85) > _EXIT_SEVERITY.get(current_exit, 0):
        return new_exit
    return current_exit


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    append_jsonl_durable(path, record)


def _load_daily_marker(marker: Path) -> Optional[Dict[str, Any]]:
    if not marker.is_file():
        return None
    try:
        loaded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, dict):
        return None
    if "sync_done" not in loaded:
        return {
            **loaded,
            "sync_done": True,
            "telemetry_written": True,
            "catalog_done": True,
        }
    return loaded


def _coerce_subprocess_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _git_info(repo_root: Path) -> Dict[str, Optional[str]]:
    def _run_git(args: List[str]) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                shell=False,  # 显式禁用 shell，防止命令注入
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                return val or None
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    return {
        "git_branch": _run_git(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown",
        "git_commit": _run_git(["rev-parse", "--short", "HEAD"]) or "unknown",
        "git_tag": _run_git(["describe", "--tags", "--exact-match"]),
    }


def _check_dir_writable(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".hub_write_probe_{os.getpid()}_{uuid.uuid4().hex[:6]}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _daily_marker_path(cfg: HubConfig, platform_id: str, date_str: str) -> Path:
    return cfg.state_root / "locks" / f"done_{cfg.node_id}_{platform_id}_{date_str}.json"


def write_node_profile(
    cfg: HubConfig,
    *,
    doctor_statuses: Optional[Dict[str, str]] = None,
    vpn_gate_last: Optional[Dict[str, Any]] = None,
    persist: bool = True,
) -> Dict[str, Any]:
    """生成并回传本节点环境与版本快照 node_profile.json（增量合并既有状态，避免互相覆写）。"""
    git = _git_info(cfg.repo_root)
    profile_path = cfg.node_ops_dir() / "node_profile.json" if cfg.deliverable_root is not None else None
    prev_profile: Dict[str, Any] = {}
    if profile_path is not None and profile_path.is_file():
        try:
            loaded = json.loads(profile_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_profile = loaded
        except (OSError, json.JSONDecodeError):
            prev_profile = {}

    prev_collectors = prev_profile.get("collectors") if isinstance(prev_profile.get("collectors"), dict) else {}
    collectors_info: Dict[str, Any] = {}
    for spec in cfg.collectors_for_node(only_enabled=False):
        source_dir = cfg.resolve_collector_source(spec)
        venv_found = False
        if source_dir is not None:
            py_exec = detect_python_executable(source_dir, override=spec.python_executable)
            venv_found = ".venv" in Path(py_exec).parts
        deliv_exists = (
            cfg.resolve_collector_deliverable(spec).exists()
            if cfg.deliverable_root is not None
            else False
        )
        prev_c = prev_collectors.get(spec.id) if isinstance(prev_collectors.get(spec.id), dict) else {}
        if doctor_statuses is not None and spec.id in doctor_statuses:
            last_doc = doctor_statuses[spec.id]
            last_doc_at = now_local(cfg.timezone).isoformat()
        else:
            last_doc = prev_c.get("last_doctor_status")
            last_doc_at = prev_c.get("last_doctor_at")
        collectors_info[spec.id] = {
            "enabled": spec.enabled,
            "status": spec.status,
            "source_found": source_dir is not None,
            "venv_found": venv_found,
            "deliverable_dir_exists": deliv_exists,
            "last_doctor_status": last_doc,
            "last_doctor_at": last_doc_at,
        }

    node_meta = cfg.nodes_meta.get(cfg.node_id) or {}
    expected_branch = node_meta.get("expected_branch")
    git_branch = git["git_branch"]
    branch_mismatch = bool(
        expected_branch and git_branch not in (None, "", "unknown") and git_branch != expected_branch
    )
    effective_vpn_gate = (
        redact_value(vpn_gate_last) if vpn_gate_last is not None else prev_profile.get("vpn_gate_last")
    )
    ops_writable = (
        _check_dir_writable(cfg.node_ops_dir())
        if (cfg.deliverable_root is not None and cfg.deliverable_root.exists())
        else False
    )

    profile: Dict[str, Any] = {
        "schema_version": "node-profile/v1",
        "node_id": cfg.node_id,
        "updated_at": now_local(cfg.timezone).isoformat(),
        "os_platform": f"{py_platform.system()} {py_platform.release()}",
        "python_version": py_platform.python_version(),
        "git_branch": git_branch,
        "expected_branch": expected_branch,
        "branch_mismatch": branch_mismatch,
        "git_commit": git["git_commit"],
        "git_tag": git["git_tag"],
        "deliverable_root_writable": ops_writable,
        "vpn_gate_last": effective_vpn_gate,
        "collectors": collectors_info,
    }
    if persist and profile_path is not None and cfg.deliverable_root is not None and cfg.deliverable_root.exists():
        atomic_write_json(profile_path, profile)
    return profile


def _cleanup_old_error_bundles(errors_dir: Path, *, max_age_days: int = 30, max_files: int = 100) -> None:
    if not errors_dir.is_dir():
        return
    try:
        files = [p for p in errors_dir.iterdir() if p.is_file() and p.suffix == ".json"]
    except OSError:
        return
    cutoff_ts = time.time() - max_age_days * 86400
    remaining: List[Path] = []
    for f in files:
        try:
            if f.stat().st_mtime < cutoff_ts:
                f.unlink(missing_ok=True)
            else:
                remaining.append(f)
        except OSError:
            continue
    if len(remaining) > max_files:
        remaining.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for stale_file in remaining[max_files:]:
            try:
                stale_file.unlink(missing_ok=True)
            except OSError:
                pass


def _extra_redact_paths(cfg: HubConfig) -> List[str]:
    return [
        str(p)
        for p in (cfg.deliverable_root, cfg.state_root, cfg.repo_root)
        if p is not None
    ]


def _write_error_bundle(
    cfg: HubConfig,
    *,
    run_id: str,
    spec: CollectorSpec,
    git_commit: str,
    cmd: List[str],
    norm: NormalizedResult,
    stdout: str,
    stderr: str,
) -> Optional[str]:
    if cfg.deliverable_root is None:
        return None
    extra_paths = _extra_redact_paths(cfg)
    errors_dir = cfg.node_ops_dir() / "errors"
    bundle_path = errors_dir / f"{run_id}_{spec.id}.json"
    safe_stdout = redact_text(stdout, extra_paths=extra_paths)
    safe_stderr = redact_text(stderr, extra_paths=extra_paths)
    bundle = redact_value(
        {
            "schema_version": "error-bundle/v1",
            "run_id": run_id,
            "node_id": cfg.node_id,
            "platform": spec.id,
            "captured_at": now_local(cfg.timezone).isoformat(),
            "git_commit": git_commit,
            "exit_code": norm.exit_code,
            "status": norm.status,
            "command_redacted": redact_command(cmd, extra_paths=extra_paths),
            "stdout_truncated": len(safe_stdout) > 4000,
            "stderr_truncated": len(safe_stderr) > 8000,
            "stdout_excerpt_redacted": safe_stdout[-4000:],
            "stderr_redacted": safe_stderr[-8000:],
        },
        extra_paths=extra_paths,
    )
    atomic_write_json(bundle_path, bundle)
    _cleanup_old_error_bundles(errors_dir)
    return bundle_path.relative_to(cfg.deliverable_root).as_posix()


def run_node_pipeline(
    cfg: HubConfig,
    *,
    action: str = "sync",
    platforms: Optional[List[str]] = None,
    dry_run: bool = False,
    force: bool = False,
    skip_catalog: bool = False,
    skip_jitter: bool = False,
    stale_minutes: int = 60,
    subprocess_run: Optional[SubprocessRunFn] = None,
    vpn_fetch_fn: Optional[HttpFetchFn] = None,
) -> Dict[str, Any]:
    """在当前节点串行执行管辖的采集器，并写回遥测流水、节点快照与内容目录分片。"""
    lock_path = cfg.state_root / "locks" / f"running_{cfg.node_id}.lock"
    try:
        with NodeRunLock(lock_path):
            return _run_node_pipeline_locked(
                cfg,
                action=action,
                platforms=platforms,
                dry_run=dry_run,
                force=force,
                skip_catalog=skip_catalog,
                skip_jitter=skip_jitter,
                stale_minutes=stale_minutes,
                subprocess_run=subprocess_run,
                vpn_fetch_fn=vpn_fetch_fn,
            )
    except LockBusyError:
        return {
            "ok": True,
            "exit_code": 12,
            "status": "lock_busy",
            "node_id": cfg.node_id,
            "message": "节点已有正在运行的任务，本次跳过",
            "runs": [],
            "catalog": [],
            "node_profile": None,
        }


def _run_node_pipeline_locked(
    cfg: HubConfig,
    *,
    action: str = "sync",
    platforms: Optional[List[str]] = None,
    dry_run: bool = False,
    force: bool = False,
    skip_catalog: bool = False,
    skip_jitter: bool = False,
    stale_minutes: int = 60,
    subprocess_run: Optional[SubprocessRunFn] = None,
    vpn_fetch_fn: Optional[HttpFetchFn] = None,
) -> Dict[str, Any]:
    if action == "sync" and not dry_run and cfg.deliverable_root is None:
        raise ValueError("正式 sync 模式必须配置 deliverable_root / COLLECTOR_DELIVERABLE_ROOT")
    runner = subprocess_run or subprocess.run
    now = now_local(cfg.timezone)
    month_key = now.strftime("%Y-%m")
    today_key = now.strftime("%Y-%m-%d")
    git = _git_info(cfg.repo_root)
    node_meta = cfg.nodes_meta.get(cfg.node_id) or {}

    vpn_result: Optional[VpnGateResult] = None
    vpn_required = bool(node_meta.get("vpn_gate_required", cfg.node_id == "mac-intl"))
    if vpn_required and cfg.vpn_gate.get("enabled", True) and action in ("sync", "auth"):
        vpn_result = check_vpn_gate(
            probe_urls=cfg.vpn_gate.get("probe_urls") or [],
            blocked_country_codes=cfg.vpn_gate.get("blocked_country_codes") or ["CN"],
            connectivity_check_urls=cfg.vpn_gate.get("connectivity_check_urls") or [],
            timeout_sec=float(cfg.vpn_gate.get("timeout_sec", 8)),
            fetch_fn=vpn_fetch_fn,
        )
        if not vpn_result.ok:
            run_id = uuid.uuid4().hex[:12]
            safe_vpn = redact_value(vpn_result.to_dict())
            record = {
                "schema_version": "ops-run/v1",
                "run_id": run_id,
                "node_id": cfg.node_id,
                "platform": "vpn_gate",
                "region": str(node_meta.get("region") or "intl"),
                "action": "vpn_gate",
                "dry_run": bool(dry_run),
                "started_at": now.isoformat(),
                "finished_at": now_local(cfg.timezone).isoformat(),
                "duration_sec": 0.0,
                "status": "env_unavailable",
                "exit_code": 11,
                "message": redact_text(vpn_result.reason),
                "retry_at": None,
                "action_required": redact_text(
                    f"请检查 Mac mini 全局 TUN VPN 状态：{vpn_result.reason}"
                ),
                "error_bundle_rel_path": None,
                "metrics": {},
            }
            if cfg.deliverable_root is not None and not dry_run:
                _append_jsonl(cfg.node_runs_dir() / f"{month_key}.jsonl", record)
            profile = write_node_profile(cfg, vpn_gate_last=safe_vpn, persist=not dry_run)
            return {
                "ok": False,
                "exit_code": 11,
                "node_id": cfg.node_id,
                "vpn_gate": safe_vpn,
                "runs": [record],
                "catalog": [],
                "node_profile": profile,
            }

    targets = cfg.resolve_target_collectors(platforms, only_enabled=True)

    idempotent_lock = bool(node_meta.get("idempotent_daily_lock", False))
    jitter_range = node_meta.get("inter_task_jitter_sec") or [0, 0]

    runs: List[Dict[str, Any]] = []
    catalog_reports: List[Dict[str, Any]] = []
    doctor_statuses: Dict[str, str] = {}
    overall_exit = 0

    for idx, spec in enumerate(targets):
        if idx > 0 and not skip_jitter and not dry_run and action == "sync":
            lo, hi = (int(jitter_range[0]), int(jitter_range[1])) if len(jitter_range) >= 2 else (0, 0)
            if hi > 0:
                time.sleep(random.uniform(lo, hi))

        run_id = uuid.uuid4().hex[:12]
        started_at = now_local(cfg.timezone)
        plat_today_key = started_at.strftime("%Y-%m-%d")
        plat_month_key = started_at.strftime("%Y-%m")
        t0 = time.monotonic()

        # 单日幂等锁：避免 Windows 当天多次开关机重复抓取已成功平台；若遥测或分片索引未闭环则只补建对应阶段
        marker = _daily_marker_path(cfg, spec.id, plat_today_key)
        marker_data = (
            _load_daily_marker(marker)
            if (action == "sync" and not dry_run and not force and idempotent_lock)
            else None
        )
        if marker_data and marker_data.get("sync_done"):
            telemetry_ok = bool(marker_data.get("telemetry_written", True))
            catalog_ok = bool(marker_data.get("catalog_done", True))
            marker_dirty = False
            recovered_stages: List[str] = []

            if not telemetry_ok and cfg.deliverable_root is not None and isinstance(
                marker_data.get("pending_record"), dict
            ):
                target_month = str(marker_data.get("month_key") or plat_month_key)
                try:
                    _append_jsonl(
                        cfg.node_runs_dir() / f"{target_month}.jsonl",
                        marker_data["pending_record"],
                    )
                    telemetry_ok = True
                    marker_data["telemetry_written"] = True
                    marker_data.pop("pending_record", None)
                    marker_dirty = True
                    recovered_stages.append("telemetry")
                except OSError:
                    overall_exit = _pick_higher_severity_exit(overall_exit, 52)

            if not catalog_ok and not skip_catalog and cfg.deliverable_root is not None:
                try:
                    cat_rep = scan_platform_catalog(cfg, spec)
                    catalog_reports.append(cat_rep)
                    if int(cat_rep.get("read_errors", 0) or 0) == 0:
                        catalog_ok = True
                        marker_data["catalog_done"] = True
                        marker_dirty = True
                        recovered_stages.append("catalog")
                    else:
                        overall_exit = _pick_higher_severity_exit(overall_exit, 40)
                except OSError:
                    overall_exit = _pick_higher_severity_exit(overall_exit, 52)

            if marker_dirty:
                try:
                    atomic_write_json(marker, marker_data)
                except OSError:
                    overall_exit = _pick_higher_severity_exit(overall_exit, 52)

            msg = f"今日 ({plat_today_key}) 已完成同步，单日幂等锁跳过重复执行"
            if recovered_stages:
                msg += f"（已补建阶段: {', '.join(recovered_stages)}）"
            record = {
                "schema_version": "ops-run/v1",
                "run_id": run_id,
                "node_id": cfg.node_id,
                "platform": spec.id,
                "region": spec.region,
                "action": action,
                "dry_run": False,
                "started_at": started_at.isoformat(),
                "finished_at": now_local(cfg.timezone).isoformat(),
                "duration_sec": 0.0,
                "status": "skipped",
                "exit_code": 0,
                "message": msg,
                "retry_at": None,
                "action_required": None,
                "error_bundle_rel_path": None,
                "metrics": {},
            }
            runs.append(record)
            continue

        source_dir = cfg.resolve_collector_source(spec)
        if action == "drain" and spec.adapter != "xhs":
            record = {
                "schema_version": "ops-run/v1",
                "run_id": run_id,
                "node_id": cfg.node_id,
                "platform": spec.id,
                "region": spec.region,
                "action": action,
                "dry_run": bool(dry_run),
                "started_at": started_at.isoformat(),
                "finished_at": now_local(cfg.timezone).isoformat(),
                "duration_sec": 0.0,
                "status": "skipped",
                "exit_code": 0,
                "message": f"{spec.display_name} 无异步队列兜底通道，跳过 drain",
                "retry_at": None,
                "action_required": None,
                "error_bundle_rel_path": None,
                "metrics": {},
            }
            runs.append(record)
            continue
        if source_dir is None:
            norm = NormalizedResult(
                status="env_unavailable",
                exit_code=11,
                message=f"未找到采集器源码目录: {spec.source_rel_path}",
                action_required=f"检查 {cfg.node_id} 端仓库路径 {spec.source_rel_path}",
            )
            err_rel = None
        else:
            inv = build_invocation(
                cfg,
                spec,
                source_dir,
                action,
                dry_run=dry_run,
                stale_minutes=stale_minutes,
            )
            cmd_used = inv.command
            try:
                proc = runner(
                    inv.command,
                    cwd=str(inv.cwd),
                    env=inv.env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=spec.timeout_sec,
                    check=False,
                )
                norm = normalize_output(spec, action, proc.returncode, proc.stdout, proc.stderr)
                stdout_raw, stderr_raw = proc.stdout, proc.stderr
            except subprocess.TimeoutExpired as exc:
                norm = NormalizedResult(
                    status="provider_error",
                    exit_code=53,
                    message=f"执行超时 ({spec.timeout_sec}s)",
                    action_required=f"{spec.display_name} 执行超时，建议核查网络或调大 timeout_sec",
                )
                # 兼容 TimeoutExpired.stdout/stderr 为 None、bytes 或 str 三种情况
                stdout_raw = _coerce_subprocess_text(exc.stdout)
                stderr_raw = _coerce_subprocess_text(exc.stderr)
            except OSError as exc:
                norm = NormalizedResult(
                    status="env_unavailable",
                    exit_code=11,
                    message=f"启动进程失败: {exc}",
                    action_required=f"检查 {spec.display_name} Python 虚拟环境",
                )
                stdout_raw, stderr_raw = "", str(exc)

            err_rel = None
            if norm.exit_code not in (0, 12) and not dry_run:
                try:
                    err_rel = _write_error_bundle(
                        cfg,
                        run_id=run_id,
                        spec=spec,
                        git_commit=str(git["git_commit"]),
                        cmd=cmd_used,
                        norm=norm,
                        stdout=stdout_raw,
                        stderr=stderr_raw,
                    )
                except OSError:
                    err_rel = None
                    overall_exit = _pick_higher_severity_exit(overall_exit, 52)

        extra_paths = _extra_redact_paths(cfg)
        duration_sec = round(time.monotonic() - t0, 3)
        safe_message = redact_text(norm.message, extra_paths=extra_paths)
        safe_action = redact_text(norm.action_required, extra_paths=extra_paths) if norm.action_required else None
        safe_retry_at = (
            redact_text(str(norm.retry_at), extra_paths=extra_paths)
            if norm.retry_at is not None
            else None
        )
        safe_metrics = redact_value(norm.metrics, extra_paths=extra_paths)
        record = {
            "schema_version": "ops-run/v1",
            "run_id": run_id,
            "node_id": cfg.node_id,
            "platform": spec.id,
            "region": spec.region,
            "action": action,
            "dry_run": bool(dry_run),
            "started_at": started_at.isoformat(),
            "finished_at": now_local(cfg.timezone).isoformat(),
            "duration_sec": duration_sec,
            "status": norm.status,
            "exit_code": norm.exit_code,
            "message": safe_message,
            "retry_at": safe_retry_at,
            "action_required": safe_action,
            "error_bundle_rel_path": err_rel,
            "metrics": safe_metrics,
        }
        runs.append(record)
        if action == "doctor":
            doctor_statuses[spec.id] = norm.status

        telemetry_written = True
        if cfg.deliverable_root is not None and not dry_run:
            try:
                _append_jsonl(cfg.node_runs_dir() / f"{plat_month_key}.jsonl", record)
            except OSError:
                telemetry_written = False
                overall_exit = _pick_higher_severity_exit(overall_exit, 52)

        overall_exit = _pick_higher_severity_exit(overall_exit, norm.exit_code)

        # 同步（或 drain 成功/有更新）完成后刷新本平台内容资产分片索引（全相对路径）
        should_refresh_catalog = (
            not dry_run
            and not skip_catalog
            and cfg.deliverable_root is not None
            and (
                action == "sync"
                or (
                    action == "drain"
                    and (norm.exit_code == 0 or int(norm.metrics.get("updated", 0) or 0) > 0)
                )
            )
        )
        catalog_done = True if (action != "sync" or dry_run) else False
        if should_refresh_catalog:
            try:
                cat_rep = scan_platform_catalog(cfg, spec)
                catalog_reports.append(cat_rep)
                if int(cat_rep.get("read_errors", 0) or 0) == 0:
                    catalog_done = True
                else:
                    catalog_done = False
                    overall_exit = _pick_higher_severity_exit(overall_exit, 40)
            except OSError:
                catalog_done = False
                overall_exit = _pick_higher_severity_exit(overall_exit, 52)

        if norm.exit_code == 0 and action == "sync" and not dry_run and idempotent_lock:
            marker_payload: Dict[str, Any] = {
                "run_id": run_id,
                "completed_at": now_local(cfg.timezone).isoformat(),
                "month_key": plat_month_key,
                "sync_done": True,
                "telemetry_written": telemetry_written,
                "catalog_done": catalog_done,
            }
            if not telemetry_written:
                marker_payload["pending_record"] = record
            try:
                atomic_write_json(marker, marker_payload)
            except OSError:
                overall_exit = _pick_higher_severity_exit(overall_exit, 52)

    safe_vpn_last = redact_value(vpn_result.to_dict()) if vpn_result else None
    profile = write_node_profile(
        cfg,
        doctor_statuses=doctor_statuses if doctor_statuses else None,
        vpn_gate_last=safe_vpn_last,
        persist=not dry_run,
    )
    return {
        "ok": overall_exit in (0, 12),
        "exit_code": overall_exit,
        "node_id": cfg.node_id,
        "vpn_gate": safe_vpn_last,
        "runs": runs,
        "catalog": catalog_reports,
        "node_profile": profile,
    }
