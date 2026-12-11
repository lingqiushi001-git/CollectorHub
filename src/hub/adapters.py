"""采集器适配器层：将 wechat / zhihu / xhs / generic_v2 统一归一化到 collector/v2 与 ops-run/v1。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import CollectorSpec, HubConfig
from .redact import redact_text

EXIT_STATUS_MAP: Dict[int, str] = {
    0: "ok",
    10: "auth_required",
    11: "env_unavailable",
    12: "lock_busy",
    20: "rate_limited",
    30: "blocked",
    40: "partial",
    50: "invalid",
    51: "state_corrupted",
    52: "persist_failed",
    53: "provider_error",
}


@dataclass
class InvocationSpec:
    command: List[str]
    cwd: Path
    env: Dict[str, str]


@dataclass
class NormalizedResult:
    status: str
    exit_code: int
    message: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    retry_at: Optional[str] = None
    action_required: Optional[str] = None
    raw_json: Optional[Dict[str, Any]] = None


def detect_python_executable(source_dir: Path, override: Optional[str] = None) -> str:
    """优先使用配置覆盖或采集器自身独立的 .venv，确保各平台依赖严格隔离。"""
    if override:
        return override
    candidates = [
        source_dir / ".venv" / "Scripts" / "python.exe",
        source_dir / ".venv" / "bin" / "python",
        source_dir / ".venv" / "bin" / "python3",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return sys.executable


def _parse_last_json_object(stdout: str) -> Optional[Dict[str, Any]]:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    return None


def _base_env(source_dir: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    src_dir = source_dir / "src"
    if src_dir.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
        )
    return env


def build_invocation(
    cfg: HubConfig,
    spec: CollectorSpec,
    source_dir: Path,
    action: str,
    *,
    dry_run: bool = False,
) -> InvocationSpec:
    py = detect_python_executable(source_dir, override=spec.python_executable)
    env = _base_env(source_dir)
    deliverable_dir = cfg.resolve_collector_deliverable(spec) if cfg.deliverable_root else None
    profile_home = cfg.state_root / "profiles" / spec.id

    if spec.adapter == "wechat":
        env["WECHAT_COLLECTOR_HOME"] = str(profile_home)
        env["WECHAT_COLLECTOR_PROFILE"] = spec.profile
        if deliverable_dir is not None:
            env["WECHAT_COLLECTOR_DATA_DIR"] = str(deliverable_dir)
        cmd = [py, "-B", "-m", "wechat_collector"]
        if action in ("doctor", "auth"):
            cmd += ["doctor", "--json"]
        elif action == "report":
            cmd += ["report", "--json"]
        else:
            cmd += ["sync", "--json"]
            if dry_run:
                cmd.append("--dry-run")
            cmd += spec.extra_args
        return InvocationSpec(command=cmd, cwd=source_dir, env=env)

    if spec.adapter == "xhs":
        env["XHS_HOME"] = str(profile_home)
        env["XHS_PROFILE"] = spec.profile
        env.setdefault("XHS_LAYOUT", "custom")
        if deliverable_dir is not None:
            env["XHS_OUTPUT_DIR"] = str(deliverable_dir)
        cmd = [py, "-B", "-m", "xhs_collector", "--json"]
        if action == "doctor":
            cmd += ["doctor", "--profile", spec.profile]
        elif action == "auth":
            cmd += ["auth", "status", "--profile", spec.profile]
        elif action == "report":
            cmd += ["report", "--profile", spec.profile]
        else:
            if dry_run:
                cmd += ["doctor", "--profile", spec.profile]
            else:
                cmd += ["run", "daily", "--profile", spec.profile]
                cmd += spec.extra_args
        return InvocationSpec(command=cmd, cwd=source_dir, env=env)

    if spec.adapter == "zhihu":
        zhihu_state = profile_home
        cmd = [
            py,
            "-B",
            "-c",
            "import sys; from zhihu_sync_cli.cli import main; raise SystemExit(main(sys.argv[1:]))",
            "--state-dir",
            str(zhihu_state),
        ]
        if deliverable_dir is not None:
            cmd += ["--output-dir", str(deliverable_dir)]
        if action in ("doctor", "report"):
            cmd += ["status", "--json"]
        elif action == "auth":
            cmd += ["check", "--json"]
        else:
            cmd += ["sync", "--json"]
            if spec.sync_max_items and "--max" not in spec.extra_args:
                cmd += ["--max", str(spec.sync_max_items)]
            if dry_run:
                cmd.append("--dry-run")
            cmd += spec.extra_args
        return InvocationSpec(command=cmd, cwd=source_dir, env=env)

    # generic_v2：供后续 7 个新平台直接遵循 collector/v2 契约
    env["COLLECTOR_STATE_DIR"] = str(profile_home)
    if deliverable_dir is not None:
        env["COLLECTOR_OUTPUT_DIR"] = str(deliverable_dir)
    module_name = f"{spec.id}_collector"
    cmd = [py, "-B", "-m", module_name, action, "--json"]
    if action == "sync" and dry_run:
        cmd.append("--dry-run")
    cmd += spec.extra_args
    return InvocationSpec(command=cmd, cwd=source_dir, env=env)


def normalize_output(
    spec: CollectorSpec,
    action: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> NormalizedResult:
    payload = _parse_last_json_object(stdout)
    if spec.adapter == "wechat":
        return _normalize_wechat(spec, returncode, payload, stderr)
    if spec.adapter == "xhs":
        return _normalize_xhs(spec, returncode, payload, stderr)
    if spec.adapter == "zhihu":
        return _normalize_zhihu(spec, returncode, payload, stderr)
    return _normalize_generic(spec, returncode, payload, stderr)


def _normalize_wechat(
    spec: CollectorSpec, returncode: int, payload: Optional[Dict[str, Any]], stderr: str
) -> NormalizedResult:
    if payload is None:
        return NormalizedResult(
            status=EXIT_STATUS_MAP.get(returncode, "provider_error"),
            exit_code=returncode if returncode in EXIT_STATUS_MAP else 53,
            message=redact_text(stderr.strip())[:240] or "wechat-collector 未返回有效 JSON",
            action_required=f"排查 {spec.display_name} 运行报错包",
        )
    status = str(payload.get("status") or EXIT_STATUS_MAP.get(returncode, "provider_error"))
    raw_metrics = payload.get("metrics") or {}
    metrics = {
        "fetched_new": int(
            raw_metrics.get("new", raw_metrics.get("archived", raw_metrics.get("new_articles", 0)))
            or 0
        ),
        "updated": int(raw_metrics.get("updated", raw_metrics.get("images_refreshed", 0)) or 0),
        "skipped": int(raw_metrics.get("skipped", 0)) if raw_metrics.get("skipped") is not None else 0,
        "failed": int(raw_metrics.get("failed", raw_metrics.get("sources_failed", 0)) or 0),
        "pending_queue": 0,
        "dead_letter": 0,
        "total_archived": int(
            raw_metrics.get(
                "total", raw_metrics.get("total_articles", raw_metrics.get("archived_total", 0))
            )
            or 0
        ),
        "quota_used": None,
    }
    action_required = None
    if returncode == 10 or status == "auth_required":
        action_required = f"请在 {spec.node} 端检查 {spec.display_name} RSS 源授权状态"
    elif returncode not in (0,):
        action_required = f"请检查 {spec.display_name} 返回码 {returncode} ({payload.get('code')})"
    warnings = payload.get("warnings") or []
    if any(isinstance(w, dict) and w.get("code") == "WINDOW_GAP_SUSPECTED" for w in warnings):
        action_required = f"{spec.display_name} 检测到 RSS 窗口断档 (WINDOW_GAP_SUSPECTED)，建议核对"

    next_info = payload.get("next") if isinstance(payload.get("next"), dict) else {}
    retry_at = next_info.get("retry_at")
    if not retry_at and next_info.get("retry_after_seconds") is not None:
        try:
            sec = int(next_info["retry_after_seconds"])
            if sec > 0:
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=sec)).isoformat()
        except (TypeError, ValueError):
            retry_at = None

    return NormalizedResult(
        status=status,
        exit_code=returncode if returncode in EXIT_STATUS_MAP else 53,
        message=str(payload.get("message") or payload.get("code") or status),
        metrics=metrics,
        retry_at=retry_at,
        action_required=action_required,
        raw_json=payload,
    )


def _normalize_xhs(
    spec: CollectorSpec, returncode: int, payload: Optional[Dict[str, Any]], stderr: str
) -> NormalizedResult:
    if payload is None:
        return NormalizedResult(
            status=EXIT_STATUS_MAP.get(returncode, "provider_error"),
            exit_code=returncode if returncode in EXIT_STATUS_MAP else 53,
            message=redact_text(stderr.strip())[:240] or "xhs-collector 未返回有效 JSON",
            action_required=f"排查 {spec.display_name} 运行报错包",
        )
    exit_code = int(payload.get("exit_code", returncode))
    status = EXIT_STATUS_MAP.get(exit_code, "provider_error")
    raw_metrics = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {}
    stages = payload.get("stages") if isinstance(payload.get("stages"), dict) else {}

    sync_m = (
        raw_metrics.get("sync")
        if isinstance(raw_metrics.get("sync"), dict)
        else (stages.get("sync") if isinstance(stages.get("sync"), dict) else {})
    )
    disp_m = (
        raw_metrics.get("dispatch")
        if isinstance(raw_metrics.get("dispatch"), dict)
        else (stages.get("dispatch") if isinstance(stages.get("dispatch"), dict) else {})
    )

    fetched_new = int(
        sync_m.get(
            "new",
            raw_metrics.get("new_notes", sync_m.get("new_notes", sync_m.get("added", 0))),
        )
        or 0
    )
    updated = int(
        disp_m.get("succeeded", disp_m.get("processed", raw_metrics.get("dispatched", 0))) or 0
    )
    failed = int(disp_m.get("failed", raw_metrics.get("failed", 0)) or 0)

    raw_backlog = raw_metrics.get("pending", raw_metrics.get("backlog", 0))
    if isinstance(raw_backlog, dict):
        pending_queue = sum(v for v in raw_backlog.values() if isinstance(v, int))
    else:
        pending_queue = int(raw_backlog or 0)

    total_archived = int(raw_metrics.get("total_notes", raw_metrics.get("total", 0)) or 0)
    quota_used = disp_m.get(
        "dd_calls", disp_m.get("calls_used", raw_metrics.get("dd_calls_today"))
    )

    if exit_code == 0 and fetched_new == 0 and updated == 0:
        status = "no_change"

    action_required = None
    if exit_code == 10:
        action_required = f"请在 {spec.node} 端重新扫码登录 {spec.display_name} (xhs-collector auth login)"
    elif exit_code == 30:
        action_required = f"{spec.display_name} 触发安全闸拦截 ({payload.get('stop_reason')})，需人工核查"
    elif exit_code == 20:
        action_required = f"{spec.display_name} 达到限流/日额度上限，等待 {payload.get('retry_at') or '次日重置'}"
    elif exit_code not in (0, 12):
        action_required = f"请检查 {spec.display_name} 异常 ({payload.get('code')}: {payload.get('stop_reason')})"

    return NormalizedResult(
        status=status,
        exit_code=exit_code if exit_code in EXIT_STATUS_MAP else 53,
        message=str(payload.get("stop_reason") or payload.get("code") or status),
        metrics={
            "fetched_new": fetched_new,
            "updated": updated,
            "skipped": 0,
            "failed": failed,
            "pending_queue": pending_queue,
            "dead_letter": 0,
            "total_archived": total_archived,
            "quota_used": int(quota_used) if isinstance(quota_used, int) else None,
        },
        retry_at=payload.get("retry_at"),
        action_required=action_required,
        raw_json=payload,
    )


def _normalize_zhihu(
    spec: CollectorSpec, returncode: int, payload: Optional[Dict[str, Any]], stderr: str
) -> NormalizedResult:
    if payload is None:
        if "ModuleNotFoundError" in stderr or "No module named" in stderr:
            return NormalizedResult(
                status="env_unavailable",
                exit_code=11,
                message=redact_text(stderr.strip().splitlines()[-1])[:240]
                if stderr.strip()
                else "zhihu 缺少依赖模块",
                action_required=f"请在 {spec.node} 端为 {spec.display_name} 创建 .venv 并安装依赖",
            )
        return NormalizedResult(
            status="provider_error",
            exit_code=53,
            message=redact_text(stderr.strip())[:240] or "zhihu-sync 未返回有效 JSON",
            action_required=f"排查 {spec.display_name} 运行报错包",
        )
    # 映射 zhihu-sync 原始退出码（0/2/3/4/5）到 collector/v2 标准退出码
    if returncode == 0 and payload.get("ok", True):
        fetched_new = int(payload.get("processed", payload.get("written", 0)) or 0)
        norm_exit = 0
        status = "ok" if fetched_new > 0 else "no_change"
    elif returncode == 2:
        norm_exit = 50
        status = "invalid"
    elif returncode == 3:
        norm_exit = 10
        status = "auth_required"
    elif returncode == 4:
        norm_exit = 40
        status = "partial"
    elif returncode == 5:
        norm_exit = 12
        status = "lock_busy"
    else:
        norm_exit = 53
        status = "provider_error"

    failed_favlists = int(payload.get("failed_favlists", 0) or 0)
    write_errors = int(payload.get("write_errors", 0) or 0)
    dead_letter = int(payload.get("failed_count", 0) or 0)
    pending_left = int(
        payload.get("pending_left", payload.get("pending_count", payload.get("pending_total", 0)))
        or 0
    )
    fetched_new = int(payload.get("processed", payload.get("written", 0)) or 0)
    total_archived = int(payload.get("total_known", payload.get("known_count", 0)) or 0)

    action_required = None
    if norm_exit == 12:
        action_required = None
    elif norm_exit == 50:
        action_required = f"请在 {spec.node} 端配置环境变量 ZHIHU_ACCESS_SECRET"
    elif norm_exit == 10:
        action_required = f"请在 {spec.node} 端检查 {spec.display_name} 开放平台密钥或重新执行 zhihu-sync login"
    elif dead_letter > 0:
        action_required = f"{spec.display_name} 存在 {dead_letter} 条死信记录，可执行 zhihu-sync sync --retry-failed 复查"
    elif norm_exit != 0:
        action_required = f"{spec.display_name} 本轮异常 ({payload.get('error') or '存在写入/收藏夹失败'})"

    return NormalizedResult(
        status=status,
        exit_code=norm_exit,
        message=str(payload.get("error") or status),
        metrics={
            "fetched_new": fetched_new,
            "updated": 0,
            "skipped": 0,
            "failed": failed_favlists + write_errors,
            "pending_queue": pending_left,
            "dead_letter": dead_letter,
            "total_archived": total_archived,
            "quota_used": None,
        },
        retry_at=None,
        action_required=action_required,
        raw_json=payload,
    )


def _normalize_generic(
    spec: CollectorSpec, returncode: int, payload: Optional[Dict[str, Any]], stderr: str
) -> NormalizedResult:
    norm_exit = returncode if returncode in EXIT_STATUS_MAP else 53
    if payload is None:
        return NormalizedResult(
            status=EXIT_STATUS_MAP.get(norm_exit, "provider_error"),
            exit_code=norm_exit,
            message=redact_text(stderr.strip())[:240] or f"{spec.id} 未返回有效 JSON",
            action_required=f"排查 {spec.display_name} 运行报错包",
        )
    status = str(payload.get("status") or EXIT_STATUS_MAP.get(norm_exit, "provider_error"))
    metrics = dict(payload.get("metrics") or {})
    return NormalizedResult(
        status=status,
        exit_code=norm_exit,
        message=str(payload.get("message") or status),
        metrics=metrics,
        retry_at=payload.get("retry_at"),
        action_required=payload.get("action_required"),
        raw_json=payload,
    )
