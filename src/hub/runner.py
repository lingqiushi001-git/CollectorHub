"""节点编排执行器：串行调度、VPN 门禁、单日幂等锁、节点环境快照与脱敏报错包回传。"""

from __future__ import annotations

import json
import os
import platform as py_platform
import random
import subprocess
import time
import uuid
from datetime import datetime, timezone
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
from .redact import redact_command, redact_text
from .vpn_gate import HttpFetchFn, VpnGateResult, check_vpn_gate

SubprocessRunFn = Callable[..., subprocess.CompletedProcess]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _git_info(repo_root: Path) -> Dict[str, Optional[str]]:
    def _run_git(args: List[str]) -> Optional[str]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                val = proc.stdout.strip()
                return val or None
        except OSError:
            pass
        return None

    return {
        "git_branch": _run_git(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown",
        "git_commit": _run_git(["rev-parse", "--short", "HEAD"]) or "unknown",
        "git_tag": _run_git(["describe", "--tags", "--exact-match"]),
    }


def _check_dir_writable(path: Optional[Path]) -> bool:
    if path is None or not path.exists():
        return False
    probe = path / f".hub_write_probe_{os.getpid()}.tmp"
    try:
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
) -> Dict[str, Any]:
    """生成并回传本节点环境与版本快照 node_profile.json（供 Mac 端跨机诊断 Windows 状态）。"""
    git = _git_info(cfg.repo_root)
    collectors_info: Dict[str, Any] = {}
    for spec in cfg.collectors_for_node(only_enabled=False):
        source_dir = cfg.resolve_collector_source(spec)
        venv_found = False
        if source_dir is not None:
            py_exec = detect_python_executable(source_dir)
            venv_found = ".venv" in Path(py_exec).parts
        deliv_exists = (
            cfg.resolve_collector_deliverable(spec).exists()
            if cfg.deliverable_root is not None
            else False
        )
        collectors_info[spec.id] = {
            "enabled": spec.enabled,
            "status": spec.status,
            "source_found": source_dir is not None,
            "venv_found": venv_found,
            "deliverable_dir_exists": deliv_exists,
            "last_doctor_status": (doctor_statuses or {}).get(spec.id),
        }

    profile: Dict[str, Any] = {
        "schema_version": "node-profile/v1",
        "node_id": cfg.node_id,
        "updated_at": _utc_now().isoformat(),
        "os_platform": f"{py_platform.system()} {py_platform.release()}",
        "python_version": py_platform.python_version(),
        "git_branch": git["git_branch"],
        "git_commit": git["git_commit"],
        "git_tag": git["git_tag"],
        "deliverable_root_writable": _check_dir_writable(cfg.deliverable_root),
        "vpn_gate_last": vpn_gate_last,
        "collectors": collectors_info,
    }
    if cfg.deliverable_root is not None and cfg.deliverable_root.exists():
        _atomic_write_json(cfg.node_ops_dir() / "node_profile.json", profile)
    return profile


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
    bundle_path = cfg.node_ops_dir() / "errors" / f"{run_id}_{spec.id}.json"
    bundle = {
        "schema_version": "error-bundle/v1",
        "run_id": run_id,
        "node_id": cfg.node_id,
        "platform": spec.id,
        "captured_at": _utc_now().isoformat(),
        "git_commit": git_commit,
        "exit_code": norm.exit_code,
        "status": norm.status,
        "command_redacted": redact_command(cmd),
        "stdout_excerpt_redacted": redact_text(stdout)[-4000:],
        "stderr_redacted": redact_text(stderr)[-8000:],
    }
    _atomic_write_json(bundle_path, bundle)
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
    subprocess_run: Optional[SubprocessRunFn] = None,
    vpn_fetch_fn: Optional[HttpFetchFn] = None,
) -> Dict[str, Any]:
    """在当前节点串行执行管辖的采集器，并写回遥测流水、节点快照与内容目录分片。"""
    runner = subprocess_run or subprocess.run
    now = _utc_now()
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
            record = {
                "schema_version": "ops-run/v1",
                "run_id": run_id,
                "node_id": cfg.node_id,
                "platform": "vpn_gate",
                "region": str(node_meta.get("region") or "intl"),
                "action": "vpn_gate",
                "started_at": now.isoformat(),
                "finished_at": _utc_now().isoformat(),
                "duration_sec": 0.0,
                "status": "env_unavailable",
                "exit_code": 11,
                "message": vpn_result.reason,
                "retry_at": None,
                "action_required": f"请检查 Mac mini 全局 TUN VPN 状态：{vpn_result.reason}",
                "error_bundle_rel_path": None,
                "metrics": {},
            }
            if cfg.deliverable_root is not None:
                _append_jsonl(cfg.node_runs_dir() / f"{month_key}.jsonl", record)
            profile = write_node_profile(cfg, vpn_gate_last=vpn_result.to_dict())
            return {
                "ok": False,
                "exit_code": 11,
                "node_id": cfg.node_id,
                "vpn_gate": vpn_result.to_dict(),
                "runs": [record],
                "catalog": [],
                "node_profile": profile,
            }

    targets = cfg.collectors_for_node(only_enabled=True)
    if platforms:
        wanted = set(platforms)
        targets = [c for c in targets if c.id in wanted]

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
        started_at = _utc_now()
        t0 = time.monotonic()

        # 单日幂等锁：避免 Windows 当天多次开关机重复抓取已成功平台
        marker = _daily_marker_path(cfg, spec.id, today_key)
        if action == "sync" and not dry_run and not force and idempotent_lock and marker.is_file():
            record = {
                "schema_version": "ops-run/v1",
                "run_id": run_id,
                "node_id": cfg.node_id,
                "platform": spec.id,
                "region": spec.region,
                "action": action,
                "started_at": started_at.isoformat(),
                "finished_at": _utc_now().isoformat(),
                "duration_sec": 0.0,
                "status": "skipped",
                "exit_code": 0,
                "message": f"今日 ({today_key}) 已完成同步，单日幂等锁跳过重复执行",
                "retry_at": None,
                "action_required": None,
                "error_bundle_rel_path": None,
                "metrics": {},
            }
            runs.append(record)
            continue

        source_dir = cfg.resolve_collector_source(spec)
        if source_dir is None:
            norm = NormalizedResult(
                status="env_unavailable",
                exit_code=11,
                message=f"未找到采集器源码目录: {spec.source_rel_path}",
                action_required=f"检查 {cfg.node_id} 端仓库路径 {spec.source_rel_path}",
            )
            err_rel = None
        else:
            inv = build_invocation(cfg, spec, source_dir, action, dry_run=dry_run)
            cmd_used = inv.command
            try:
                proc = runner(
                    inv.command,
                    cwd=str(inv.cwd),
                    env=inv.env,
                    capture_output=True,
                    text=True,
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
                stdout_raw = str(exc.stdout or "")
                stderr_raw = str(exc.stderr or "TimeoutExpired")
            except OSError as exc:
                norm = NormalizedResult(
                    status="env_unavailable",
                    exit_code=11,
                    message=f"启动进程失败: {exc}",
                    action_required=f"检查 {spec.display_name} Python 虚拟环境",
                )
                stdout_raw, stderr_raw = "", str(exc)

            err_rel = None
            if norm.exit_code != 0:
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

        duration_sec = round(time.monotonic() - t0, 3)
        record = {
            "schema_version": "ops-run/v1",
            "run_id": run_id,
            "node_id": cfg.node_id,
            "platform": spec.id,
            "region": spec.region,
            "action": action,
            "started_at": started_at.isoformat(),
            "finished_at": _utc_now().isoformat(),
            "duration_sec": duration_sec,
            "status": norm.status,
            "exit_code": norm.exit_code,
            "message": norm.message,
            "retry_at": norm.retry_at,
            "action_required": norm.action_required,
            "error_bundle_rel_path": err_rel,
            "metrics": norm.metrics,
        }
        runs.append(record)
        if action == "doctor":
            doctor_statuses[spec.id] = norm.status

        if cfg.deliverable_root is not None:
            _append_jsonl(cfg.node_runs_dir() / f"{month_key}.jsonl", record)

        if norm.exit_code == 0 and action == "sync" and not dry_run and idempotent_lock:
            _atomic_write_json(marker, {"run_id": run_id, "completed_at": _utc_now().isoformat()})

        if norm.exit_code != 0 and overall_exit == 0:
            overall_exit = norm.exit_code

        # 同步完成后刷新本平台内容资产分片索引（全相对路径）
        if action == "sync" and not dry_run and not skip_catalog and cfg.deliverable_root is not None:
            catalog_reports.append(scan_platform_catalog(cfg, spec))

    profile = write_node_profile(
        cfg,
        doctor_statuses=doctor_statuses if doctor_statuses else None,
        vpn_gate_last=vpn_result.to_dict() if vpn_result else None,
    )
    return {
        "ok": overall_exit == 0,
        "exit_code": overall_exit,
        "node_id": cfg.node_id,
        "vpn_gate": vpn_result.to_dict() if vpn_result else None,
        "runs": runs,
        "catalog": catalog_reports,
        "node_profile": profile,
    }
