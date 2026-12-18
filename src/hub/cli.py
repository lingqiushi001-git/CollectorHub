"""collector-hub 统一 CLI 入口。"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .aggregator import aggregate_all
from .catalog import scan_platform_catalog
from .config import load_hub_config
from .redact import redact_text
from .runner import run_node_pipeline
from .runtime import LockBusyError, NodeRunLock
from .vpn_gate import check_vpn_gate


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="collector-hub",
        description="双节点跨网域内容采集统一调度、遥测与资产目录编排器",
    )
    parser.add_argument("--version", action="version", version=f"collector-hub {__version__}")
    parser.add_argument("--config", help="本机节点配置文件路径（默认查找 registry/node.local.yaml）")
    parser.add_argument("--node", choices=["win-cn", "mac-intl"], help="覆盖当前节点角色")
    parser.add_argument("--deliverable-root", help="覆盖 OneDrive 交付与遥测根目录（90-自动运行）")
    parser.add_argument("--state-root", help="覆盖本机私有运行态根目录")

    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="只读体检本节点管辖的采集器并回传 node_profile.json")
    p_doc.add_argument("--platform", action="append", help="仅检查指定平台，可重复传入")

    p_run = sub.add_parser("run", help="串行运行本节点管辖的采集器")
    p_run.add_argument("--action", choices=["sync", "auth", "report", "drain"], default="sync")
    p_run.add_argument("--platform", action="append", help="仅运行指定平台，可重复传入")
    p_run.add_argument("--dry-run", action="store_true", help="预演模式，不写交付物与幂等锁")
    p_run.add_argument("--force", action="store_true", help="忽略单日幂等锁强制执行")
    p_run.add_argument("--skip-catalog", action="store_true", help="跳过内容资产分片索引刷新")
    p_run.add_argument("--skip-jitter", action="store_true", help="跳过任务间随机休眠")
    p_run.add_argument("--stale-minutes", type=int, default=60, help="drain 动作超时期限（分钟）")

    p_cat = sub.add_parser("catalog", help="仅重新扫描本节点交付物并刷新内容资产分片索引")
    p_cat.add_argument("--platform", action="append", help="仅扫描指定平台")

    p_agg = sub.add_parser("aggregate", help="汇总双端遥测与分片目录，输出快照与日报/周报")
    p_agg.add_argument("--weekly", action="store_true", help="同时生成本周周报")
    p_agg.add_argument(
        "--allow-non-aggregator",
        action="store_true",
        help="应急参数：允许在非 mac-intl 节点上执行汇总写入",
    )

    sub.add_parser("vpn-check", help="仅执行全局 TUN 出口 IP 与外网连通性校验")

    sub.add_parser(
        "init-shared-config",
        help="将非敏感 layout_map.yaml 与 schema_version.md 同步到 03-脚本配置/内容采集/",
    )
    return parser


def _dispatch(args: argparse.Namespace) -> int:
    cfg = load_hub_config(
        node_config_path=Path(args.config) if args.config else None,
        node_id_override=args.node,
        deliverable_root_override=args.deliverable_root,
        state_root_override=args.state_root,
    )

    if args.command == "vpn-check":
        res = check_vpn_gate(
            probe_urls=cfg.vpn_gate.get("probe_urls") or [],
            blocked_country_codes=cfg.vpn_gate.get("blocked_country_codes") or ["CN"],
            connectivity_check_urls=cfg.vpn_gate.get("connectivity_check_urls") or [],
            timeout_sec=float(cfg.vpn_gate.get("timeout_sec", 8)),
        )
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return res.exit_code

    if args.command == "doctor":
        out = run_node_pipeline(
            cfg,
            action="doctor",
            platforms=args.platform,
            skip_catalog=True,
            skip_jitter=True,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return int(out["exit_code"])

    if args.command == "run":
        out = run_node_pipeline(
            cfg,
            action=args.action,
            platforms=args.platform,
            dry_run=args.dry_run,
            force=args.force,
            skip_catalog=args.skip_catalog,
            skip_jitter=args.skip_jitter,
            stale_minutes=args.stale_minutes,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return int(out["exit_code"])

    if args.command == "catalog":
        targets = cfg.resolve_target_collectors(args.platform, only_enabled=True)
        lock_path = cfg.state_root / "locks" / f"running_{cfg.node_id}.lock"
        try:
            with NodeRunLock(lock_path):
                results = [scan_platform_catalog(cfg, spec) for spec in targets]
        except LockBusyError:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "exit_code": 12,
                        "status": "lock_busy",
                        "node_id": cfg.node_id,
                        "message": "节点已有正在运行的任务，本次跳过分片扫描",
                        "shards": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 12
        print(json.dumps({"ok": True, "node_id": cfg.node_id, "shards": results}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "aggregate":
        out = aggregate_all(
            cfg,
            write_weekly=args.weekly,
            allow_non_aggregator=args.allow_non_aggregator,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return int(out.get("exit_code", 0))

    if args.command == "init-shared-config":
        target_dir = cfg.shared_config_root
        target_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cfg.repo_root / "registry" / "layout_map.example.yaml", target_dir / "layout_map.yaml")
        shutil.copy2(cfg.repo_root / "contracts" / "schema_version.md", target_dir / "schema_version.md")
        print(
            json.dumps(
                {
                    "ok": True,
                    "files": [
                        "03-脚本配置/内容采集/layout_map.yaml",
                        "03-脚本配置/内容采集/schema_version.md",
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 1


def _emit_cli_error(exit_code: int, status: str, exc: Exception) -> int:
    msg = redact_text(str(exc) or exc.__class__.__name__)
    payload = {
        "ok": False,
        "exit_code": exit_code,
        "status": status,
        "message": msg,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    print(f"[collector-hub:{status}] {msg}", file=sys.stderr)
    return exit_code


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (ValueError, FileNotFoundError) as exc:
        return _emit_cli_error(50, "invalid", exc)
    except (PermissionError, OSError) as exc:
        return _emit_cli_error(52, "persist_failed", exc)
    except Exception as exc:
        return _emit_cli_error(53, "provider_error", exc)


if __name__ == "__main__":
    raise SystemExit(main())
