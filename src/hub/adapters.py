"""采集器适配器层：将 wechat / zhihu / xhs / generic_v2 统一归一化到 collector/v2 与 ops-run/v1。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


_VALID_STATUSES = set(EXIT_STATUS_MAP.values()) | {"no_change", "skipped"}
_STATUS_EXIT_MAP: Dict[str, int] = {v: k for k, v in EXIT_STATUS_MAP.items()}


def _reconcile_exit_status(norm_exit: int, status: str) -> Tuple[int, str]:
    if norm_exit == 0 and status not in ("ok", "no_change", "skipped"):
        return _STATUS_EXIT_MAP.get(status, 53), status
    if norm_exit != 0 and status in ("ok", "no_change"):
        return norm_exit, EXIT_STATUS_MAP.get(norm_exit, "provider_error")
    return norm_exit, status


def _invalid_envelope_result(
    spec: CollectorSpec,
    returncode: int,
    stderr: str,
    default_msg: str,
) -> NormalizedResult:
    """无有效 JSON 信封或协议字段非法时禁止归一为成功（即使进程返回 0）。"""
    norm_exit = returncode if (returncode in EXIT_STATUS_MAP and returncode != 0) else 53
    return NormalizedResult(
        status=EXIT_STATUS_MAP.get(norm_exit, "provider_error"),
        exit_code=norm_exit,
        message=redact_text(stderr.strip())[:240] or default_msg,
        action_required=f"排查 {spec.display_name} 运行报错包",
    )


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


_SAFE_SYSTEM_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "TMP",
        "TEMP",
        "TMPDIR",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "PYTHONPATH",
        "VIRTUAL_ENV",
    }
)


def _base_env(spec: CollectorSpec, source_dir: Path) -> Dict[str, str]:
    """按平台白名单构造最小子进程环境，防止跨采集器或宿主敏感凭证透传。"""
    env: Dict[str, str] = {
        k: v for k, v in os.environ.items() if k in _SAFE_SYSTEM_ENV_KEYS
    }
    if spec.adapter == "wechat":
        for k, v in os.environ.items():
            if k.startswith("WECHAT_COLLECTOR_"):
                env[k] = v
    elif spec.adapter == "xhs":
        xhs_llm_var = os.environ.get("XHS_LLM_API_KEY_ENV", "").strip()
        xhs_video_var = os.environ.get("XHS_LLM_VIDEO_API_KEY_ENV", "").strip()
        extra_vars = {"OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ZHIPU_API_KEY", "GLM_API_KEY"}
        if xhs_llm_var:
            extra_vars.add(xhs_llm_var)
        if xhs_video_var:
            extra_vars.add(xhs_video_var)
        for k, v in os.environ.items():
            if k.startswith("XHS_") or k in extra_vars:
                env[k] = v
    elif spec.adapter == "zhihu":
        for k, v in os.environ.items():
            if k.startswith("ZHIHU_"):
                env[k] = v
    else:
        prefix = f"{spec.id.upper()}_"
        for k, v in os.environ.items():
            if k.startswith("COLLECTOR_") or k.startswith(prefix):
                env[k] = v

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
    stale_minutes: int = 60,
) -> InvocationSpec:
    py = detect_python_executable(source_dir, override=spec.python_executable)
    env = _base_env(spec, source_dir)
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
        if deliverable_dir is not None:
            env["XHS_OUTPUT_DIR"] = str(deliverable_dir)
        cmd = [py, "-B", "-m", "xhs_collector", "--json"]
        if action == "doctor":
            cmd += ["doctor", "--profile", spec.profile]
        elif action == "auth":
            cmd += ["auth", "status", "--profile", spec.profile]
        elif action == "report":
            cmd += ["report", "--profile", spec.profile]
        elif action == "drain":
            if dry_run:
                cmd += ["queue", "export", "--profile", spec.profile, "--include-failed"]
            else:
                cmd += [
                    "queue",
                    "fallback-api",
                    "--profile",
                    spec.profile,
                    "--stale-minutes",
                    str(max(0, int(stale_minutes))),
                    "--include-failed",
                ]
        else:
            if dry_run:
                cmd += ["doctor", "--profile", spec.profile]
            else:
                cmd += ["run", "daily", "--profile", spec.profile]
                cmd += spec.extra_args
        return InvocationSpec(command=cmd, cwd=source_dir, env=env)

    if spec.adapter == "zhihu":
        zhihu_state = profile_home
        zhihu_config = zhihu_state / "config.json"
        cmd = [
            py,
            "-B",
            "-c",
            "import sys; from zhihu_sync_cli.cli import main; raise SystemExit(main(sys.argv[1:]))",
            "--config",
            str(zhihu_config),
            "--state-dir",
            str(zhihu_state),
        ]
        if deliverable_dir is not None:
            cmd += ["--output-dir", str(deliverable_dir)]
        if action in ("doctor", "report"):
            cmd += ["status", "--json"]
        elif action == "auth":
            cmd += ["check", "--json"]
        elif dry_run:
            # 知乎原生 sync --dry-run 仍会写队列/主记录/检查点，Hub 预演降级为只读 status 查询
            cmd += ["status", "--json"]
        else:
            cmd += ["sync", "--json"]
            if spec.sync_max_items and "--max" not in spec.extra_args:
                cmd += ["--max", str(spec.sync_max_items)]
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
        return _normalize_wechat(spec, returncode, payload, stderr, action=action)
    if spec.adapter == "xhs":
        return _normalize_xhs(spec, returncode, payload, stderr, action=action)
    if spec.adapter == "zhihu":
        return _normalize_zhihu(spec, action, returncode, payload, stderr)
    return _normalize_generic(spec, returncode, payload, stderr)


def _normalize_wechat(
    spec: CollectorSpec,
    returncode: int,
    payload: Optional[Dict[str, Any]],
    stderr: str,
    *,
    action: str = "sync",
) -> NormalizedResult:
    if payload is None:
        return _invalid_envelope_result(spec, returncode, stderr, "wechat-collector 未返回有效 JSON")
    raw_metrics = payload.get("metrics")
    if raw_metrics is not None and not isinstance(raw_metrics, dict):
        return _invalid_envelope_result(spec, returncode, stderr, "wechat-collector metrics 字段类型非法")
    raw_metrics = raw_metrics or {}
    code = str(payload.get("code") or "").strip().upper()
    raw_status = payload.get("status")
    status = str(raw_status) if raw_status is not None else EXIT_STATUS_MAP.get(returncode, "provider_error")
    if status not in _VALID_STATUSES:
        return _invalid_envelope_result(spec, returncode, stderr, f"wechat-collector status 字段非法: {status}")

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
    next_info = payload.get("next") if isinstance(payload.get("next"), dict) else {}
    retry_at = next_info.get("retry_at")
    if not retry_at and next_info.get("retry_after_seconds") is not None:
        try:
            sec = int(next_info["retry_after_seconds"])
            if sec > 0:
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=sec)).isoformat()
        except (TypeError, ValueError):
            retry_at = None

    if code == "LOCK_BUSY" or returncode == 12 or status == "lock_busy":
        return NormalizedResult(
            status="lock_busy",
            exit_code=12,
            message=str(payload.get("message") or code or "lock_busy"),
            metrics=metrics,
            retry_at=retry_at,
            action_required=None,
            raw_json=payload,
        )

    norm_exit = returncode if returncode in EXIT_STATUS_MAP else 53
    norm_exit, status = _reconcile_exit_status(norm_exit, status)

    action_required = None
    if action == "auth" and norm_exit == 0 and raw_metrics.get("sources_enabled") == 0:
        norm_exit = 50
        status = "invalid"
        action_required = f"请在 {spec.node} 端为 {spec.display_name} 添加至少一个启用的订阅源"
    elif norm_exit == 10 or status == "auth_required":
        action_required = f"请在 {spec.node} 端检查 {spec.display_name} RSS 源授权状态"
    elif norm_exit != 0:
        action_required = f"请检查 {spec.display_name} 返回码 {returncode} ({payload.get('code')})"
    warnings = payload.get("warnings") or []
    if any(isinstance(w, dict) and w.get("code") == "WINDOW_GAP_SUSPECTED" for w in warnings):
        gap_hint = f"{spec.display_name} 检测到 RSS 窗口断档 (WINDOW_GAP_SUSPECTED)，建议核对"
        action_required = f"{action_required}；{gap_hint}" if action_required else gap_hint

    return NormalizedResult(
        status=status,
        exit_code=norm_exit,
        message=str(payload.get("message") or payload.get("code") or status),
        metrics=metrics,
        retry_at=retry_at,
        action_required=action_required,
        raw_json=payload,
    )


def _normalize_xhs(
    spec: CollectorSpec,
    returncode: int,
    payload: Optional[Dict[str, Any]],
    stderr: str,
    *,
    action: str = "sync",
) -> NormalizedResult:
    if payload is None:
        return _invalid_envelope_result(spec, returncode, stderr, "xhs-collector 未返回有效 JSON")
    if "exit_code" in payload:
        raw_ec = payload["exit_code"]
        if isinstance(raw_ec, bool) or not isinstance(raw_ec, int):
            return _invalid_envelope_result(spec, returncode, stderr, "xhs-collector exit_code 字段类型非法")
        exit_code = raw_ec
    else:
        exit_code = returncode
    if returncode != 0 and exit_code == 0:
        exit_code = returncode if returncode in EXIT_STATUS_MAP else 53
    norm_exit = exit_code if exit_code in EXIT_STATUS_MAP else 53
    status = EXIT_STATUS_MAP.get(norm_exit, "provider_error")
    raw_metrics = payload.get("metrics")
    if raw_metrics is not None and not isinstance(raw_metrics, dict):
        return _invalid_envelope_result(spec, returncode, stderr, "xhs-collector metrics 字段类型非法")
    raw_metrics = raw_metrics or {}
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
    if action == "drain" and not disp_m:
        updated = int(raw_metrics.get("succeeded", 0) or 0)
    else:
        updated = int(
            disp_m.get("succeeded", disp_m.get("processed", raw_metrics.get("dispatched", 0))) or 0
        )
    failed = int(disp_m.get("failed", raw_metrics.get("failed", 0)) or 0)

    raw_backlog = raw_metrics.get("pending", raw_metrics.get("backlog", 0))
    if isinstance(raw_backlog, dict):
        pending_queue = sum(v for v in raw_backlog.values() if isinstance(v, int))
    else:
        pending_queue = int(raw_backlog or 0)
    summary_queue = raw_metrics.get("summary_queue")
    if pending_queue == 0 and isinstance(summary_queue, dict):
        pending_queue = int(summary_queue.get("pending", 0) or 0) + int(summary_queue.get("failed", 0) or 0)
    queued_now = int(disp_m.get("queued", raw_metrics.get("queued", 0)) or 0)
    if pending_queue == 0 and queued_now > 0:
        pending_queue = queued_now

    quality = (
        raw_metrics.get("quality")
        if isinstance(raw_metrics.get("quality"), dict)
        else (payload.get("quality") if isinstance(payload.get("quality"), dict) else {})
    )
    collection = (
        raw_metrics.get("collection")
        if isinstance(raw_metrics.get("collection"), dict)
        else (payload.get("collection") if isinstance(payload.get("collection"), dict) else {})
    )
    budget = (
        raw_metrics.get("budget")
        if isinstance(raw_metrics.get("budget"), dict)
        else (payload.get("budget") if isinstance(payload.get("budget"), dict) else {})
    )

    total_raw = raw_metrics.get("total_notes")
    if total_raw is None:
        total_raw = raw_metrics.get("total")
    if total_raw is None:
        total_raw = quality.get("done")
    if total_raw is None:
        total_raw = collection.get("active")
    total_archived = int(total_raw or 0)

    quota_used = disp_m.get("dd_calls")
    if quota_used is None:
        quota_used = disp_m.get("calls_used")
    if quota_used is None:
        quota_used = raw_metrics.get("api_calls")
    if quota_used is None:
        quota_used = raw_metrics.get("dd_calls_today")
    if quota_used is None:
        quota_used = budget.get("used_calls")

    if norm_exit == 0 and action in ("sync", "drain") and fetched_new == 0 and updated == 0 and queued_now == 0:
        status = "no_change"

    action_required = None
    if norm_exit == 10:
        action_required = f"请在 {spec.node} 端重新扫码登录 {spec.display_name} (xhs-collector auth login)"
    elif norm_exit == 30:
        action_required = f"{spec.display_name} 触发安全闸拦截 ({payload.get('stop_reason')})，需人工核查"
    elif norm_exit == 20:
        action_required = f"{spec.display_name} 达到限流/日额度上限，等待 {payload.get('retry_at') or '次日重置'}"
    elif norm_exit not in (0, 12):
        action_required = f"请检查 {spec.display_name} 异常 ({payload.get('code')}: {payload.get('stop_reason')})"

    return NormalizedResult(
        status=status,
        exit_code=norm_exit,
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
    spec: CollectorSpec,
    action: str,
    returncode: int,
    payload: Optional[Dict[str, Any]],
    stderr: str,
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
    ok_val = payload.get("ok", True)
    if not isinstance(ok_val, bool):
        return _invalid_envelope_result(spec, returncode, stderr, "zhihu-sync ok 字段类型非法")

    failed_favlists = int(payload.get("failed_favlists", 0) or 0)
    write_errors = int(payload.get("write_errors", 0) or 0)
    dead_lettered = int(payload.get("dead_lettered", 0) or 0)
    dead_letter = int(payload.get("failed_count", 0) or 0)
    pending_left = int(
        payload.get("pending_left", payload.get("pending_count", payload.get("pending_total", 0)))
        or 0
    )
    fetched_new = int(payload.get("processed", payload.get("written", 0)) or 0)
    total_archived = int(payload.get("total_known", payload.get("known_count", 0)) or 0)

    # 映射 zhihu-sync 原始退出码（0/2/3/4/5）到 collector/v2 标准退出码
    if returncode == 0 and ok_val:
        if action == "doctor" and payload.get("secret_configured") is False:
            norm_exit = 50
            status = "invalid"
        elif action == "sync" and (
            failed_favlists > 0 or write_errors > 0 or dead_lettered > 0 or pending_left > 0
        ):
            norm_exit = 40
            status = "partial"
        else:
            norm_exit = 0
            status = "ok" if fetched_new > 0 else "no_change"
    elif returncode == 2:
        norm_exit = 50
        status = "invalid"
    elif returncode == 3:
        err_cat = str(payload.get("error_category") or "").strip().lower()
        api_code = payload.get("api_code")
        http_status = payload.get("http_status")
        if err_cat == "rate_limit" or api_code in (30001, 30002) or http_status == 429:
            norm_exit = 20
            status = "rate_limited"
        elif err_cat == "provider" or (isinstance(http_status, int) and http_status >= 500):
            norm_exit = 53
            status = "provider_error"
        else:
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

    norm_exit, status = _reconcile_exit_status(norm_exit, status)

    action_required = None
    if norm_exit == 12:
        action_required = None
    elif norm_exit == 50:
        action_required = f"请在 {spec.node} 端配置环境变量 ZHIHU_ACCESS_SECRET"
    elif norm_exit == 10:
        action_required = f"请在 {spec.node} 端检查 {spec.display_name} 开放平台密钥或重新执行 zhihu-sync login"
    elif norm_exit == 20:
        action_required = f"{spec.display_name} 触发接口限流或配额上限，请稍后自动重试"
    elif dead_letter > 0:
        action_required = f"{spec.display_name} 存在 {dead_letter} 条死信记录，可执行 zhihu-sync sync --retry-failed 复查"
    elif norm_exit == 40 and pending_left > 0 and failed_favlists == 0 and write_errors == 0:
        action_required = (
            f"{spec.display_name} 本轮已完成 {fetched_new} 条，仍有 {pending_left} 条待办积压，待下轮继续消费"
        )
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
    if payload is None:
        return _invalid_envelope_result(spec, returncode, stderr, f"{spec.id} 未返回有效 JSON")
    raw_metrics = payload.get("metrics")
    if raw_metrics is not None and not isinstance(raw_metrics, dict):
        return _invalid_envelope_result(spec, returncode, stderr, f"{spec.id} metrics 字段类型非法")
    norm_exit = returncode if returncode in EXIT_STATUS_MAP else 53
    payload_exit = payload.get("exit_code")
    if (
        isinstance(payload_exit, int)
        and not isinstance(payload_exit, bool)
        and payload_exit in EXIT_STATUS_MAP
        and payload_exit != 0
        and norm_exit == 0
    ):
        norm_exit = payload_exit
    raw_status = payload.get("status")
    status = str(raw_status) if raw_status is not None else EXIT_STATUS_MAP.get(norm_exit, "provider_error")
    if status not in _VALID_STATUSES:
        return _invalid_envelope_result(spec, returncode, stderr, f"{spec.id} status 字段非法: {status}")
    norm_exit, status = _reconcile_exit_status(norm_exit, status)
    metrics = dict(raw_metrics or {})
    return NormalizedResult(
        status=status,
        exit_code=norm_exit,
        message=str(payload.get("message") or status),
        metrics=metrics,
        retry_at=payload.get("retry_at"),
        action_required=payload.get("action_required"),
        raw_json=payload,
    )
