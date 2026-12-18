import errno
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfoNotFoundError

from hub.adapters import build_invocation, normalize_output
from hub.aggregator import aggregate_all
from hub.catalog import merge_unified_catalog, scan_platform_catalog
from hub.cli import main as cli_main
from hub.config import CollectorSpec, load_hub_config
from hub.redact import redact_command, redact_text, redact_value
from hub.runner import run_node_pipeline
from hub.runtime import NodeRunLock, append_jsonl_durable, atomic_write_text, resolve_tz
from hub.vpn_gate import check_vpn_gate
from hub.yaml_lite import loads_yaml_or_json


REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_spec(cid: str, adapter: str, node: str = "win-cn") -> CollectorSpec:
    return CollectorSpec(
        id=cid,
        display_name=cid,
        node=node,
        region="cn" if node == "win-cn" else "intl",
        order=10,
        enabled=True,
        status="active",
        adapter=adapter,
        source_rel_path=f"collectors/cn/{cid}",
        deliverable_rel_path=f"01-采集产物/{cid}",
    )


class TestYamlAndConfig(unittest.TestCase):
    def test_parse_registry_and_node_example(self):
        reg = loads_yaml_or_json(
            (REPO_ROOT / "registry" / "collectors.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(reg["schema_version"], "registry/v1")
        self.assertIn("win-cn", reg["nodes"])
        self.assertIn("mac-intl", reg["nodes"])
        self.assertEqual(len(reg["collectors"]), 10)

        node_ex = loads_yaml_or_json(
            (REPO_ROOT / "registry" / "node.example.yaml").read_text(encoding="utf-8")
        )
        self.assertEqual(node_ex["node_id"], "win-cn")
        self.assertTrue(node_ex["vpn_gate"]["enabled"])

    def test_monorepo_no_fallback_and_layout_consistency(self):
        reg = loads_yaml_or_json(
            (REPO_ROOT / "registry" / "collectors.yaml").read_text(encoding="utf-8")
        )
        layout = loads_yaml_or_json(
            (REPO_ROOT / "registry" / "layout_map.example.yaml").read_text(encoding="utf-8")
        )
        for item in reg["collectors"]:
            self.assertNotIn("fallback_rel_path", item)

        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        cn = cfg.collectors_for_node("win-cn", only_enabled=True)
        self.assertEqual([c.id for c in cn], ["xhs", "wechat", "zhihu"])
        for spec in cn:
            resolved = cfg.resolve_collector_source(spec)
            self.assertIsNotNone(resolved, f"{spec.id} source should resolve inside Monorepo")
            self.assertTrue((resolved / "pyproject.toml").is_file())
            clean_env = {k: v for k, v in os.environ.items() if k != "XHS_LAYOUT"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                inv = build_invocation(cfg, spec, resolved, "sync")
            self.assertEqual(inv.env.get("PYTHONUTF8"), "1")
            self.assertEqual(inv.env.get("PYTHONIOENCODING"), "utf-8")
            if spec.adapter == "xhs":
                self.assertNotIn("XHS_LAYOUT", inv.env)

        # 校验 collectors.yaml 与 layout_map.example.yaml 10 平台路径一致
        layout_platforms = layout["platforms"]
        self.assertEqual(len(layout_platforms), 10)
        for spec in cfg.collectors:
            self.assertIn(spec.id, layout_platforms)
            self.assertEqual(layout_platforms[spec.id]["owner_node"], spec.node)
            self.assertEqual(layout_platforms[spec.id]["base_dir"], spec.deliverable_rel_path)


class TestVpnGate(unittest.TestCase):
    def test_vpn_gate_pass_non_cn(self):
        def fake_fetch(url: str, timeout: float):
            if "ip.sb" in url:
                return 200, json.dumps({"country_code": "JP", "ip": "203.0.113.45"})
            return 204, ""

        res = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            blocked_country_codes=["CN"],
            connectivity_check_urls=["https://www.youtube.com/generate_204"],
            fetch_fn=fake_fetch,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.country_code, "JP")
        self.assertEqual(res.ip_masked, "203.0.*.*")

    def test_vpn_gate_blocks_cn_exit(self):
        def fake_fetch(url: str, timeout: float):
            return 200, json.dumps({"country_code": "CN", "ip": "114.114.114.114"})

        res = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            blocked_country_codes=["CN"],
            fetch_fn=fake_fetch,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code, 11)

    def test_vpn_gate_blocks_unreachable_connectivity(self):
        def fake_fetch(url: str, timeout: float):
            if "ip.sb" in url:
                return 200, json.dumps({"country_code": "US", "ip": "198.51.100.7"})
            raise TimeoutError("timed out")

        res = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            connectivity_check_urls=["https://www.youtube.com/generate_204"],
            fetch_fn=fake_fetch,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.exit_code, 11)


class TestAdaptersAndRedaction(unittest.TestCase):
    def test_wechat_real_contract_and_retry_after_seconds(self):
        spec = _make_spec("wechat", "wechat")
        stdout = json.dumps(
            {
                "status": "ok",
                "code": "OK",
                "message": "synced",
                "metrics": {"new": 3, "total": 23},
                "warnings": [{"code": "WINDOW_GAP_SUSPECTED", "message": "gap"}],
                "next": {"retry_after_seconds": 120},
            }
        )
        norm = normalize_output(spec, "sync", 0, stdout, "")
        self.assertEqual(norm.exit_code, 0)
        self.assertEqual(norm.metrics["fetched_new"], 3)
        self.assertEqual(norm.metrics["total_archived"], 23)
        self.assertIsNotNone(norm.retry_at)
        self.assertIn("WINDOW_GAP_SUSPECTED", norm.action_required or "")

    def test_xhs_real_nested_metrics_and_report_dict_backlog(self):
        xhs_spec = _make_spec("xhs", "xhs")
        # 1) 真实 run daily 结构：stages 为字符串，metrics 嵌套 sync / dispatch
        norm_daily = normalize_output(
            xhs_spec,
            "sync",
            0,
            json.dumps(
                {
                    "exit_code": 0,
                    "code": "OK",
                    "stages": {"sync": "OK", "dispatch": "OK"},
                    "metrics": {
                        "sync": {"pages": 2, "new": 2},
                        "dispatch": {"processed": 1, "succeeded": 1, "failed": 0, "dd_calls": 5},
                        "total_notes": 88,
                    },
                }
            ),
            "",
        )
        self.assertEqual(norm_daily.exit_code, 0)
        self.assertEqual(norm_daily.status, "ok")
        self.assertEqual(norm_daily.metrics["fetched_new"], 2)
        self.assertEqual(norm_daily.metrics["updated"], 1)
        self.assertEqual(norm_daily.metrics["quota_used"], 5)
        self.assertEqual(norm_daily.metrics["total_archived"], 88)

        # 2) 真实 report 结构：backlog 为字典不应抛 TypeError
        norm_report = normalize_output(
            xhs_spec,
            "report",
            0,
            json.dumps(
                {
                    "exit_code": 0,
                    "code": "OK",
                    "metrics": {"backlog": {"video": 2, "image": 3}, "total": 50},
                }
            ),
            "",
        )
        self.assertEqual(norm_report.metrics["pending_queue"], 5)
        self.assertEqual(norm_report.metrics["total_archived"], 50)

    def test_zhihu_lock_busy_and_real_keys(self):
        zhihu_spec = _make_spec("zhihu", "zhihu")
        norm_lock = normalize_output(
            zhihu_spec,
            "sync",
            5,
            json.dumps({"ok": False, "error": "lock busy"}),
            "",
        )
        self.assertEqual(norm_lock.exit_code, 12)
        self.assertEqual(norm_lock.status, "lock_busy")
        self.assertIsNone(norm_lock.action_required)

        norm_status = normalize_output(
            zhihu_spec,
            "report",
            0,
            json.dumps({"ok": True, "known_count": 42, "pending_count": 6, "failed_count": 1}),
            "",
        )
        self.assertEqual(norm_status.metrics["total_archived"], 42)
        self.assertEqual(norm_status.metrics["pending_queue"], 6)
        self.assertEqual(norm_status.metrics["dead_letter"], 1)

    def test_redact_json_and_query_secrets(self):
        home_path = str(Path.home() / "secret_dir")
        raw = (
            f"Authorization: Bearer abcdef123456\n"
            f'payload={{"api_key": "json_secret_999", "token": "tok_abc_888"}}\n'
            f"url=https://example.com/feed?access_secret=query_secret_777&page=1\n"
            f"path={home_path}/file.txt"
        )
        masked = redact_text(raw)
        for secret in ("abcdef123456", "json_secret_999", "tok_abc_888", "query_secret_777"):
            self.assertNotIn(secret, masked)
        self.assertNotIn(str(Path.home()), masked)
        self.assertIn("[REDACTED]", masked)
        self.assertIn("page=1", masked)


class TestRunnerCatalogAndAggregator(unittest.TestCase):
    def test_end_to_end_pipeline_idempotency_error_bundle_and_aggregation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            wechat_art = deliverable / "01-采集产物" / "公众号" / "文章类"
            wechat_assets = deliverable / "01-采集产物" / "公众号" / "assets" / "images" / "a1"
            wechat_art.mkdir(parents=True, exist_ok=True)
            wechat_assets.mkdir(parents=True, exist_ok=True)
            (wechat_assets / "1.png").write_bytes(b"png")
            (deliverable / "01-采集产物" / "公众号" / "公众号收藏记录.md").write_text(
                "# 台账\n", encoding="utf-8"
            )
            (wechat_art / "2026-12-07_测试文章.md").write_text(
                "---\n"
                "title: 测试公众号长文\n"
                "author: 测试作者\n"
                "source_url: https://mp.weixin.qq.com/s/test123\n"
                "---\n\n"
                "## 核心总结\n这是一段核心总结。\n\n"
                "![图1](../assets/images/a1/1.png)\n"
                + ("正文内容测试。" * 30),
                encoding="utf-8",
            )

            xhs_vid = deliverable / "01-采集产物" / "小红书" / "视频类" / "点点逐字稿"
            xhs_vid.mkdir(parents=True, exist_ok=True)
            (xhs_vid / "2026-12-07_测试视频.md").write_text(
                "---\n"
                "uid: xhs:note999\n"
                "title: 小红书短视频笔记\n"
                "has_transcript: true\n"
                "---\n\n"
                "## 逐字稿\n大家好这是逐字稿正文。\n",
                encoding="utf-8",
            )

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def fake_run(cmd, **kwargs):
                joined = " ".join(cmd)
                if "wechat_collector" in joined:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {
                                "status": "ok",
                                "code": "OK",
                                "message": "ok",
                                "metrics": {"new": 1, "total": 1},
                            }
                        ),
                        stderr="",
                    )
                if "zhihu_sync_cli" in joined:
                    return subprocess.CompletedProcess(
                        cmd,
                        3,
                        stdout=json.dumps({"ok": False, "error": "token=inline_secret_123"}),
                        stderr=f"ZHIHU_ACCESS_SECRET=my_super_secret_12345 at {Path.home()}/zhihu",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "exit_code": 0,
                            "code": "OK",
                            "stages": {"sync": "OK", "dispatch": "OK"},
                            "metrics": {"sync": {"new": 1}, "dispatch": {"succeeded": 1}},
                        }
                    ),
                    stderr="",
                )

            res1 = run_node_pipeline(cfg, action="sync", skip_jitter=True, subprocess_run=fake_run)
            self.assertEqual(res1["exit_code"], 10)
            zh_run = next(r for r in res1["runs"] if r["platform"] == "zhihu")
            self.assertNotIn("inline_secret_123", zh_run["message"])

            err_files = list(
                (deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "errors").glob("*.json")
            )
            self.assertEqual(len(err_files), 1)
            err_text = err_files[0].read_text(encoding="utf-8")
            self.assertNotIn("my_super_secret_12345", err_text)
            self.assertIn("[REDACTED]", err_text)

            calls = []

            def fake_run_2(cmd, **kwargs):
                calls.append(" ".join(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "processed": 2, "known_count": 2}),
                    stderr="",
                )

            res2 = run_node_pipeline(cfg, action="sync", skip_jitter=True, subprocess_run=fake_run_2)
            self.assertEqual(res2["exit_code"], 0)
            self.assertEqual(len(calls), 1)
            self.assertIn("zhihu_sync_cli", calls[0])

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            agg = aggregate_all(mac_cfg, write_weekly=True)
            self.assertTrue(agg["ok"])
            self.assertEqual(agg["catalog_summary"]["total_items"], 2)

            unified_path = deliverable / "02-运行摘要" / "内容采集" / "catalog" / "unified_catalog.jsonl"
            self.assertNotIn(str(tmp_path), unified_path.read_text(encoding="utf-8"))

            future = datetime.now(timezone.utc) + timedelta(hours=60)
            agg_stale = aggregate_all(mac_cfg, now=future)
            snap = json.loads(
                (deliverable / agg_stale["snapshot_rel_path"]).read_text(encoding="utf-8")
            )
            self.assertTrue(snap["nodes"]["win-cn"]["stale"])

    def test_timezone_daily_lock_and_report_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            # 模拟北京时间 2026-12-11 06:00（对应 UTC 为 2026-12-10 22:00）
            runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "mac-intl"
            runs_dir.mkdir(parents=True, exist_ok=True)
            (runs_dir / "2026-12.jsonl").write_text(
                json.dumps(
                    {
                        "schema_version": "ops-run/v1",
                        "run_id": "r_morning",
                        "node_id": "mac-intl",
                        "platform": "wechat",
                        "region": "cn",
                        "action": "sync",
                        "started_at": "2026-12-10T22:00:00+00:00",
                        "finished_at": "2026-12-10T22:05:00+00:00",
                        "duration_sec": 300.0,
                        "status": "ok",
                        "exit_code": 0,
                        "metrics": {"fetched_new": 7},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            noon_bj = datetime(2026, 12, 11, 12, 0, tzinfo=resolve_tz("Asia/Shanghai"))
            agg = aggregate_all(mac_cfg, now=noon_bj, write_weekly=True)
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["platforms"]["wechat"]["today_new"], 7)
            self.assertIn("2026-12/2026-12-11_采集日报.md", agg["daily_report_rel_path"])
            self.assertEqual(agg["weekly_report_rel_path"], "02-运行摘要/内容采集/reports/weekly/2026-W50_采集周报.md")

    def test_node_lock_busy_and_profile_incremental_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            # 1) 测试并发抢锁返回 12
            lock_file = cfg.state_root / "locks" / "running_win-cn.lock"
            with NodeRunLock(lock_file):
                busy_res = run_node_pipeline(cfg, action="sync")
                self.assertEqual(busy_res["exit_code"], 12)
                self.assertEqual(busy_res["status"], "lock_busy")

            # 2) 先 doctor 再 sync，验证 last_doctor_status 不会被清空；且子进程返回 lock_busy(12) 不写报错包
            def ok_doctor(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "ok"}), stderr="")

            run_node_pipeline(cfg, action="doctor", platforms=["wechat"], skip_jitter=True, subprocess_run=ok_doctor)

            def zhihu_lock(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 5, stdout=json.dumps({"ok": False, "error": "busy"}), stderr="busy")

            res_sync = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["zhihu"],
                skip_jitter=True,
                skip_catalog=True,
                subprocess_run=zhihu_lock,
            )
            self.assertEqual(res_sync["exit_code"], 12)
            self.assertTrue(res_sync["ok"])
            self.assertEqual(res_sync["node_profile"]["collectors"]["wechat"]["last_doctor_status"], "ok")
            errors_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "errors"
            self.assertFalse(errors_dir.exists() and list(errors_dir.glob("*.json")))

    def test_aggregator_dedup_conflict_copy_and_red_health_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            win_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            with self.assertRaises(ValueError):
                aggregate_all(win_cfg)

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "win-cn"
            runs_dir.mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 12, 11, 12, 0, tzinfo=resolve_tz("Asia/Shanghai"))
            # 同一 run_id 重复两次 + 1 条无 action_required 的 red 记录
            rec1 = {
                "schema_version": "ops-run/v1",
                "run_id": "dup_1",
                "node_id": "win-cn",
                "platform": "wechat",
                "region": "cn",
                "action": "sync",
                "started_at": now.isoformat(),
                "finished_at": now.isoformat(),
                "duration_sec": 1.0,
                "status": "ok",
                "exit_code": 0,
                "metrics": {"fetched_new": 4},
            }
            rec_red = {
                "schema_version": "ops-run/v1",
                "run_id": "red_1",
                "node_id": "win-cn",
                "platform": "zhihu",
                "region": "cn",
                "action": "sync",
                "started_at": now.isoformat(),
                "finished_at": now.isoformat(),
                "duration_sec": 1.0,
                "status": "provider_error",
                "exit_code": 53,
                "metrics": {},
            }
            (runs_dir / "2026-12.jsonl").write_text(
                json.dumps(rec1) + "\n" + json.dumps(rec1) + "\n" + json.dumps(rec_red) + "\n",
                encoding="utf-8",
            )
            # OneDrive 冲突副本应被忽略
            (runs_dir / "2026-12-DESKTOP-ABC.jsonl").write_text(
                json.dumps({**rec1, "run_id": "conflict_copy", "metrics": {"fetched_new": 99}}) + "\n",
                encoding="utf-8",
            )

            agg = aggregate_all(mac_cfg, now=now)
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["platforms"]["wechat"]["today_new"], 4)
            self.assertEqual(snap["overall_health"], "red")

    def test_catalog_empty_dir_preserves_existing_shard_and_stable_uid(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            art_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            art_dir.mkdir(parents=True, exist_ok=True)
            # 两篇文章无 frontmatter source_url，但正文首行含同一通用链接
            (art_dir / "a.md").write_text("# 文章A\n欢迎关注 https://mp.weixin.qq.com/common\n", encoding="utf-8")
            (art_dir / "b.md").write_text("# 文章B\n欢迎关注 https://mp.weixin.qq.com/common\n", encoding="utf-8")

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            spec = _make_spec("wechat", "wechat")
            spec.deliverable_rel_path = "01-采集产物/公众号"

            scan_res = scan_platform_catalog(cfg, spec)
            self.assertEqual(scan_res["indexed_items"], 2)
            merged = merge_unified_catalog(cfg)
            self.assertEqual(merged["total_items"], 2)

            # 清空所有 md 模拟目录暂不可见，不应覆写已有分片
            for p in art_dir.glob("*.md"):
                p.unlink()
            empty_scan = scan_platform_catalog(cfg, spec)
            self.assertTrue(empty_scan["preserved_existing"])
            self.assertEqual(merge_unified_catalog(cfg)["total_items"], 2)

    def test_cli_invalid_config_exit_50(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = cli_main(["--node", "win-cn", "aggregate"])
        self.assertEqual(code, 50)
        payload = json.loads(out_buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["exit_code"], 50)
        self.assertEqual(payload["status"], "invalid")


class TestPhase1Fixes(unittest.TestCase):
    def test_p0_01_zhihu_dry_run_downgrades_to_readonly_status(self):
        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        zhihu_spec = next(c for c in cfg.collectors if c.id == "zhihu")
        source_dir = cfg.resolve_collector_source(zhihu_spec)
        self.assertIsNotNone(source_dir)

        inv_dry = build_invocation(cfg, zhihu_spec, source_dir, "sync", dry_run=True)
        self.assertIn("status", inv_dry.command)
        self.assertNotIn("sync", inv_dry.command)
        self.assertNotIn("--dry-run", inv_dry.command)

        inv_real = build_invocation(cfg, zhihu_spec, source_dir, "sync", dry_run=False)
        self.assertIn("sync", inv_real.command)
        self.assertIn("--json", inv_real.command)

    def test_p0_02_invalid_or_empty_json_never_marks_ok_or_daily_lock(self):
        for adapter_id in ("wechat", "xhs", "generic_v2"):
            spec = _make_spec(adapter_id if adapter_id != "generic_v2" else "demo", adapter_id)
            norm = normalize_output(spec, "sync", 0, "", "")
            self.assertEqual(norm.exit_code, 53)
            self.assertEqual(norm.status, "provider_error")

            norm_bad = normalize_output(spec, "sync", 0, "not-json-output", "")
            self.assertEqual(norm_bad.exit_code, 53)
            self.assertEqual(norm_bad.status, "provider_error")

        xhs_spec = _make_spec("xhs", "xhs")
        mismatch = normalize_output(
            xhs_spec,
            "sync",
            53,
            json.dumps({"exit_code": 0, "code": "OK", "metrics": {}}),
            "",
        )
        self.assertEqual(mismatch.exit_code, 53)
        self.assertEqual(mismatch.status, "provider_error")

        generic_spec = _make_spec("youtube", "generic_v2", node="mac-intl")
        bad_status = normalize_output(
            generic_spec,
            "sync",
            0,
            json.dumps({"status": "invented_status", "metrics": {}}),
            "",
        )
        self.assertEqual(bad_status.exit_code, 53)
        self.assertEqual(bad_status.status, "provider_error")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def empty_stdout_run(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            res = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["wechat"],
                skip_catalog=True,
                skip_jitter=True,
                subprocess_run=empty_stdout_run,
            )
            self.assertEqual(res["exit_code"], 53)
            self.assertFalse(res["ok"])
            locks = list((state_dir / "locks").glob("done_win-cn_wechat_*.json"))
            self.assertEqual(locks, [])

    def test_p0_03_redaction_covers_prefixed_keys_split_flags_and_error_bundles(self):
        raw = (
            "Bearer standalone_tok_12345\n"
            '{"zhihu_access_secret": "zh_sec_999", "x_api_token": "x_tok_888"}\n'
            "https://example.com/?custom_session_token=q_tok_777&ok=1"
        )
        masked_text = redact_text(raw)
        for secret in ("standalone_tok_12345", "zh_sec_999", "x_tok_888", "q_tok_777"):
            self.assertNotIn(secret, masked_text)
        self.assertIn("ok=1", masked_text)

        masked_cmd = redact_command(
            ["python", "--token", "split_secret_111", "--api-key=eq_secret_222", "--profile", "default"]
        )
        self.assertEqual(
            masked_cmd,
            ["python", "--token", "[REDACTED]", "--api-key=[REDACTED]", "--profile", "default"],
        )

        nested = redact_value(
            {
                "access_token": "nested_tok_333",
                "nested": {"provider_secret": "nested_sec_444", "safe": "Bearer inline_555"},
            }
        )
        self.assertEqual(nested["access_token"], "[REDACTED]")
        self.assertEqual(nested["nested"]["provider_secret"], "[REDACTED]")
        self.assertNotIn("inline_555", nested["nested"]["safe"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def leaky_fail(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd,
                    53,
                    stdout='{"x_api_token": "leak_stdout_111"}',
                    stderr="Bearer leak_stderr_222",
                )

            res = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["wechat"],
                skip_catalog=True,
                skip_jitter=True,
                subprocess_run=leaky_fail,
            )
            self.assertEqual(res["exit_code"], 53)
            bundles = list(
                (deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "errors").glob("*.json")
            )
            self.assertEqual(len(bundles), 1)
            bundle_text = bundles[0].read_text(encoding="utf-8")
            self.assertNotIn("leak_stdout_111", bundle_text)
            self.assertNotIn("leak_stderr_222", bundle_text)

    def test_p1_01_dry_run_isolated_from_runs_profile_and_aggregator(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def ok_sync(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"status": "ok", "code": "OK", "metrics": {"new": 9}}),
                    stderr="",
                )

            dry_res = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["wechat"],
                dry_run=True,
                skip_catalog=True,
                skip_jitter=True,
                subprocess_run=ok_sync,
            )
            self.assertEqual(dry_res["exit_code"], 0)
            self.assertTrue(dry_res["runs"][0]["dry_run"])
            runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "win-cn"
            self.assertFalse(runs_dir.exists() and list(runs_dir.glob("*.jsonl")))
            profile_path = deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "node_profile.json"
            self.assertFalse(profile_path.exists())

            # 防御性校验：即使历史流水中已混入 dry_run=true 记录，aggregator 也必须忽略
            runs_dir.mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 12, 11, 12, 0, tzinfo=resolve_tz("Asia/Shanghai"))
            month_file = runs_dir / "2026-12.jsonl"
            real_fail = {
                "schema_version": "ops-run/v1",
                "run_id": "real_fail_1",
                "node_id": "win-cn",
                "platform": "wechat",
                "region": "cn",
                "action": "sync",
                "dry_run": False,
                "started_at": now.isoformat(),
                "finished_at": now.isoformat(),
                "duration_sec": 1.0,
                "status": "provider_error",
                "exit_code": 53,
                "metrics": {},
            }
            fake_dry = {
                "schema_version": "ops-run/v1",
                "run_id": "dry_ok_2",
                "node_id": "win-cn",
                "platform": "wechat",
                "region": "cn",
                "action": "sync",
                "dry_run": True,
                "started_at": (now + timedelta(minutes=5)).isoformat(),
                "finished_at": (now + timedelta(minutes=5)).isoformat(),
                "duration_sec": 0.5,
                "status": "ok",
                "exit_code": 0,
                "metrics": {"fetched_new": 50},
            }
            month_file.write_text(
                json.dumps(real_fail) + "\n" + json.dumps(fake_dry) + "\n",
                encoding="utf-8",
            )
            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            agg = aggregate_all(mac_cfg, now=now, write_weekly=True)
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["platforms"]["wechat"]["last_status"], "provider_error")
            self.assertEqual(snap["platforms"]["wechat"]["today_new"], 0)
            self.assertEqual(snap["overall_health"], "red")

    def test_p1_02_missing_explicit_config_and_formal_sync_deliverable_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist.yaml"
            with self.assertRaises(FileNotFoundError):
                load_hub_config(repo_root=REPO_ROOT, node_config_path=missing)

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                code = cli_main(["--config", str(missing), "doctor"])
            self.assertEqual(code, 50)

            cfg_no_root = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                state_root_override=str(Path(tmp) / "state"),
            )
            cfg_no_root.deliverable_root = None
            with self.assertRaises(ValueError):
                run_node_pipeline(cfg_no_root, action="sync", platforms=["wechat"], dry_run=False)

    def test_p1_05_wechat_lock_busy_maps_to_12(self):
        spec = _make_spec("wechat", "wechat")
        busy = normalize_output(
            spec,
            "sync",
            30,
            json.dumps({"status": "blocked", "code": "LOCK_BUSY", "message": "already running"}),
            "",
        )
        self.assertEqual(busy.exit_code, 12)
        self.assertEqual(busy.status, "lock_busy")
        self.assertIsNone(busy.action_required)

        blocked = normalize_output(
            spec,
            "sync",
            30,
            json.dumps({"status": "blocked", "code": "CAPTCHA_GATE", "message": "blocked"}),
            "",
        )
        self.assertEqual(blocked.exit_code, 30)
        self.assertEqual(blocked.status, "blocked")
        self.assertIsNotNone(blocked.action_required)

    def test_p1_06_zhihu_backlog_maps_to_partial_and_skips_daily_lock(self):
        zhihu_spec = _make_spec("zhihu", "zhihu")
        sync_backlog = normalize_output(
            zhihu_spec,
            "sync",
            0,
            json.dumps({"ok": True, "processed": 30, "pending_left": 5, "known_count": 100}),
            "",
        )
        self.assertEqual(sync_backlog.exit_code, 40)
        self.assertEqual(sync_backlog.status, "partial")
        self.assertEqual(sync_backlog.metrics["pending_queue"], 5)

        report_backlog = normalize_output(
            zhihu_spec,
            "report",
            0,
            json.dumps({"ok": True, "known_count": 100, "pending_count": 5}),
            "",
        )
        self.assertEqual(report_backlog.exit_code, 0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def zhihu_partial_run(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "processed": 30, "pending_left": 4, "known_count": 80}),
                    stderr="",
                )

            res = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["zhihu"],
                skip_catalog=True,
                skip_jitter=True,
                subprocess_run=zhihu_partial_run,
            )
            self.assertEqual(res["exit_code"], 40)
            locks = list((state_dir / "locks").glob("done_win-cn_zhihu_*.json"))
            self.assertEqual(locks, [])


class TestPhase2Fixes(unittest.TestCase):
    def test_p1_08_partial_read_error_manifest_and_missing_shards_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            art_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "a.md").write_text("---\ntitle: 文章A\n---\n正文A\n", encoding="utf-8")
            (art_dir / "b.md").write_text("---\ntitle: 文章B\n---\n正文B\n", encoding="utf-8")

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            spec = _make_spec("wechat", "wechat")
            spec.deliverable_rel_path = "01-采集产物/公众号"

            res_ok = scan_platform_catalog(cfg, spec)
            self.assertTrue(res_ok["complete"])
            self.assertEqual(res_ok["indexed_items"], 2)
            manifest_path = deliverable / res_ok["manifest_rel_path"]
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["item_count"], 2)
            self.assertTrue(manifest["complete"])

            orig_build = __import__("hub.catalog", fromlist=["build_catalog_item"]).build_catalog_item

            def partial_fail(s, md_path, root):
                if md_path.name == "b.md":
                    raise OSError("onedrive placeholder unreadable")
                return orig_build(s, md_path, root)

            with mock.patch("hub.catalog.build_catalog_item", side_effect=partial_fail):
                res_partial = scan_platform_catalog(cfg, spec)
            self.assertTrue(res_partial["preserved_existing"])
            self.assertFalse(res_partial["complete"])
            self.assertEqual(res_partial["read_errors"], 1)

            # 即使存在冲突副本分片与坏行，merge 仅读取合法分片并统计坏行
            shards_dir = deliverable / "02-运行摘要" / "内容采集" / "catalog" / "shards" / "win-cn"
            (shards_dir / "wechat-DESKTOP-ABC.jsonl").write_text(
                json.dumps({"uid": "wechat:conflict", "platform": "wechat", "collected_at": "2026-12-13T00:00:00+00:00"}) + "\n",
                encoding="utf-8",
            )
            with (shards_dir / "wechat.jsonl").open("a", encoding="utf-8") as fh:
                fh.write("{corrupt-json-line\n")

            merged = merge_unified_catalog(cfg)
            self.assertEqual(merged["total_items"], 2)
            self.assertEqual(merged["corrupt_lines"], 1)
            self.assertFalse(merged["preserved_existing"])

            # 分片目录暂时不可见时保留既有 unified_catalog.jsonl
            import shutil

            shutil.rmtree(shards_dir.parent)
            merged_missing = merge_unified_catalog(cfg)
            self.assertTrue(merged_missing["preserved_existing"])
            self.assertEqual(merged_missing["total_items"], 2)

    def test_p1_09_fsync_io_error_propagates_and_durable_jsonl_recovers_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            target = tmp_path / "state.json"
            target.write_text('{"ok": true}\n', encoding="utf-8")

            with mock.patch("hub.runtime.os.fsync", side_effect=OSError(errno.EIO, "disk io error")):
                with self.assertRaises(OSError):
                    atomic_write_text(target, '{"ok": false}\n')

            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}\n')
            leftover_tmps = list(tmp_path.glob(".*.tmp"))
            self.assertEqual(leftover_tmps, [])

            # 模拟中断留下无换行的半截尾行，append_jsonl_durable 应自动换行保护新记录
            log_path = tmp_path / "2026-12.jsonl"
            log_path.write_text('{"run_id": "partial_crash"', encoding="utf-8")
            append_jsonl_durable(log_path, {"run_id": "recovered_1", "status": "ok"})
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[1])["run_id"], "recovered_1")

    def test_p1_10_staged_completion_recovers_catalog_without_rerunning_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            art_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / "a.md").write_text("---\ntitle: 测试文章\n---\n正文\n", encoding="utf-8")

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            calls = []

            def ok_wechat(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"status": "ok", "code": "OK", "metrics": {"new": 1, "total": 1}}),
                    stderr="",
                )

            with mock.patch("hub.runner.scan_platform_catalog", side_effect=OSError("catalog io failed")):
                res1 = run_node_pipeline(
                    cfg,
                    action="sync",
                    platforms=["wechat"],
                    skip_jitter=True,
                    subprocess_run=ok_wechat,
                )
            self.assertEqual(len(calls), 1)
            self.assertEqual(res1["exit_code"], 52)
            self.assertFalse(res1["ok"])

            markers = list((state_dir / "locks").glob("done_win-cn_wechat_*.json"))
            self.assertEqual(len(markers), 1)
            m1 = json.loads(markers[0].read_text(encoding="utf-8"))
            self.assertTrue(m1["sync_done"])
            self.assertTrue(m1["telemetry_written"])
            self.assertFalse(m1["catalog_done"])

            # 次轮重试：不应再次调用 wechat 子进程，但必须补建 catalog 分片并把 catalog_done 更新为 True
            res2 = run_node_pipeline(
                cfg,
                action="sync",
                platforms=["wechat"],
                skip_jitter=True,
                subprocess_run=ok_wechat,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(res2["exit_code"], 0)
            self.assertEqual(len(res2["catalog"]), 1)
            self.assertEqual(res2["catalog"][0]["indexed_items"], 1)
            m2 = json.loads(markers[0].read_text(encoding="utf-8"))
            self.assertTrue(m2["catalog_done"])

    def test_p1_12_and_p1_13_vpn_health_stale_platform_tz_sort_and_clock_skew(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            now = datetime(2026, 12, 13, 12, 0, tzinfo=resolve_tz("Asia/Shanghai"))

            # 1) win-cn 三个平台历史成功，但 mac-intl 出现 VPN 门禁熔断 -> 全局应为 red
            win_runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "win-cn"
            win_runs_dir.mkdir(parents=True, exist_ok=True)
            win_records = [
                {
                    "schema_version": "ops-run/v1",
                    "run_id": "w1",
                    "node_id": "win-cn",
                    "platform": "wechat",
                    "region": "cn",
                    "action": "sync",
                    "started_at": "2026-12-13T09:00:00+08:00",
                    "finished_at": "2026-12-13T09:05:00+08:00",
                    "duration_sec": 5.0,
                    "status": "ok",
                    "exit_code": 0,
                    "metrics": {"fetched_new": 2},
                },
                # 同一批跨时区对比：11:00+08:00 (03:00Z) 晚于 09:00+08:00 (01:00Z)，即使文本比较在 +00:00 与 +08:00 混用时可能颠倒
                {
                    "schema_version": "ops-run/v1",
                    "run_id": "z_early_str_late_inst",
                    "node_id": "win-cn",
                    "platform": "zhihu",
                    "region": "cn",
                    "action": "sync",
                    "started_at": "2026-12-13T02:00:00+00:00",
                    "finished_at": "2026-12-13T02:05:00+00:00",
                    "duration_sec": 5.0,
                    "status": "ok",
                    "exit_code": 0,
                    "metrics": {"fetched_new": 1},
                },
                {
                    "schema_version": "ops-run/v1",
                    "run_id": "z_earlier_inst_bigger_str",
                    "node_id": "win-cn",
                    "platform": "zhihu",
                    "region": "cn",
                    "action": "sync",
                    "started_at": "2026-12-13T09:00:00+08:00",
                    "finished_at": "2026-12-13T09:05:00+08:00",
                    "duration_sec": 5.0,
                    "status": "provider_error",
                    "exit_code": 53,
                    "metrics": {},
                },
                # 小红书停摆 72 小时，即使节点心跳较新，单平台也应降为 yellow
                {
                    "schema_version": "ops-run/v1",
                    "run_id": "x_stale",
                    "node_id": "win-cn",
                    "platform": "xhs",
                    "region": "cn",
                    "action": "sync",
                    "started_at": "2026-12-10T08:00:00+08:00",
                    "finished_at": "2026-12-10T08:05:00+08:00",
                    "duration_sec": 5.0,
                    "status": "ok",
                    "exit_code": 0,
                    "metrics": {"fetched_new": 1},
                },
            ]
            (win_runs_dir / "2026-12.jsonl").write_text(
                "\n".join(json.dumps(r) for r in win_records) + "\n",
                encoding="utf-8",
            )

            mac_runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "mac-intl"
            mac_runs_dir.mkdir(parents=True, exist_ok=True)
            vpn_fail_rec = {
                "schema_version": "ops-run/v1",
                "run_id": "vpn_1",
                "node_id": "mac-intl",
                "platform": "vpn_gate",
                "region": "intl",
                "action": "vpn_gate",
                "started_at": "2026-12-13T06:00:00+08:00",
                "finished_at": "2026-12-13T06:00:02+08:00",
                "duration_sec": 2.0,
                "status": "env_unavailable",
                "exit_code": 11,
                "message": "出口 IP 位于 CN",
                "action_required": "请检查 Mac mini 全局 TUN VPN 状态：出口 IP 位于 CN",
                "metrics": {},
            }
            (mac_runs_dir / "2026-12.jsonl").write_text(
                json.dumps(vpn_fail_rec) + "\n",
                encoding="utf-8",
            )
            # 模拟 mac-intl 节点时间戳超前 (+3h)
            mac_node_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "mac-intl"
            mac_node_dir.mkdir(parents=True, exist_ok=True)
            (mac_node_dir / "node_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": "node-profile/v1",
                        "node_id": "mac-intl",
                        "updated_at": (now + timedelta(hours=3)).isoformat(),
                        "vpn_gate_last": {"ok": False, "reason": "出口 IP 位于 CN"},
                    }
                ),
                encoding="utf-8",
            )

            agg = aggregate_all(mac_cfg, now=now)
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["overall_health"], "red")
            # zhihu 真正较晚的记录是 02:05+00:00 (10:05+08:00, status=ok)，不应被 09:05+08:00 覆盖
            self.assertEqual(snap["platforms"]["zhihu"]["last_status"], "ok")
            # xhs 超过 48h 未同步应为 yellow
            self.assertEqual(snap["platforms"]["xhs"]["health"], "yellow")
            # mac-intl 应标记 clock_skew 且 action_required_items 含 vpn_gate 与 clock_skew
            self.assertTrue(snap["nodes"]["mac-intl"]["clock_skew"])
            item_plats = {i["platform"] for i in snap["action_required_items"]}
            self.assertIn("vpn_gate", item_plats)
            self.assertIn("clock_skew", item_plats)


class TestPhase3Fixes(unittest.TestCase):
    def test_p1_11_aggregate_and_catalog_locks_plus_non_contention_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            agg_lock = state_dir / "locks" / "aggregate.lock"
            with NodeRunLock(agg_lock):
                busy = aggregate_all(mac_cfg)
                self.assertEqual(busy["exit_code"], 12)
                self.assertEqual(busy["status"], "lock_busy")

                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    code = cli_main(
                        [
                            "--node",
                            "mac-intl",
                            "--deliverable-root",
                            str(deliverable),
                            "--state-root",
                            str(state_dir),
                            "aggregate",
                        ]
                    )
                self.assertEqual(code, 12)

            win_lock = state_dir / "locks" / "running_win-cn.lock"
            with NodeRunLock(win_lock):
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    code = cli_main(
                        [
                            "--node",
                            "win-cn",
                            "--deliverable-root",
                            str(deliverable),
                            "--state-root",
                            str(state_dir),
                            "catalog",
                        ]
                    )
                self.assertEqual(code, 12)

            io_lock = state_dir / "locks" / "io_err.lock"
            if sys.platform.startswith("win"):
                import msvcrt

                patch_ctx = mock.patch.object(
                    msvcrt, "locking", side_effect=OSError(errno.EIO, "io failure")
                )
            else:
                patch_ctx = mock.patch("fcntl.flock", side_effect=OSError(errno.EIO, "io failure"))
            with patch_ctx:
                with self.assertRaises(OSError) as ctx:
                    with NodeRunLock(io_lock):
                        pass
                self.assertEqual(ctx.exception.errno, errno.EIO)

    def test_p1_14_vpn_gate_country_normalization_empty_connectivity_and_retry(self):
        def china_name_fetch(url: str, timeout: float):
            return 200, json.dumps({"country_code": "China", "ip": "114.114.114.114"})

        res_cn = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            blocked_country_codes=["CN"],
            connectivity_check_urls=["https://www.youtube.com/generate_204"],
            fetch_fn=china_name_fetch,
        )
        self.assertFalse(res_cn.ok)
        self.assertEqual(res_cn.country_code, "CN")

        def invalid_cc_and_list_fetch(url: str, timeout: float):
            if "list" in url:
                return 200, "[]"
            return 200, json.dumps({"country_code": "UNKNOWN_WORLD"})

        res_bad = check_vpn_gate(
            probe_urls=["https://list.example/geo", "https://bad.example/geo"],
            connectivity_check_urls=["https://www.youtube.com/generate_204"],
            fetch_fn=invalid_cc_and_list_fetch,
            max_retries=0,
        )
        self.assertFalse(res_bad.ok)
        self.assertEqual(res_bad.exit_code, 11)

        def ok_geo_fetch(url: str, timeout: float):
            return 200, json.dumps({"country_code": "JP", "ip": "203.0.113.10"})

        res_empty_conn = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            connectivity_check_urls=[],
            fetch_fn=ok_geo_fetch,
        )
        self.assertFalse(res_empty_conn.ok)
        self.assertEqual(res_empty_conn.exit_code, 11)

        attempts = {"probe": 0, "conn": 0}

        def flaky_fetch(url: str, timeout: float):
            if "ip.sb" in url:
                attempts["probe"] += 1
                if attempts["probe"] == 1:
                    raise TimeoutError("transient")
                return 200, json.dumps({"country_code": "US", "ip": "198.51.100.8"})
            attempts["conn"] += 1
            if attempts["conn"] == 1:
                return 503, ""
            return 204, ""

        res_retry = check_vpn_gate(
            probe_urls=["https://api.ip.sb/geoip"],
            connectivity_check_urls=["https://www.youtube.com/generate_204"],
            fetch_fn=flaky_fetch,
            max_retries=1,
        )
        self.assertTrue(res_retry.ok)
        self.assertEqual(res_retry.exit_code, 0)

    def test_p1_15_timeout_str_bytes_none_and_git_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            for out_val, err_val in (
                (None, None),
                (b"bytes out", b"bytes err"),
                ("str timeout out", "str timeout err"),
            ):
                def timeout_run(cmd, **kwargs):
                    if cmd and cmd[0] == "git":
                        raise subprocess.TimeoutExpired(cmd, 5)
                    raise subprocess.TimeoutExpired(cmd, 10, output=out_val, stderr=err_val)

                with mock.patch("hub.runner.subprocess.run", side_effect=timeout_run):
                    res = run_node_pipeline(
                        cfg,
                        action="doctor",
                        platforms=["wechat"],
                        skip_jitter=True,
                        subprocess_run=timeout_run,
                    )
                self.assertEqual(res["exit_code"], 53)
                self.assertEqual(res["node_profile"]["git_branch"], "unknown")
                self.assertEqual(res["node_profile"]["git_commit"], "unknown")


class TestPhase4RemainingP1(unittest.TestCase):
    def test_p1_03_path_containment_and_state_deliverable_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )

            bad_src = _make_spec("wechat", "wechat")
            bad_src.source_rel_path = "../outside_repo"
            with self.assertRaises(ValueError):
                cfg.resolve_collector_source(bad_src)

            bad_deliv = _make_spec("wechat", "wechat")
            bad_deliv.deliverable_rel_path = "../outside_deliverable"
            with self.assertRaises(ValueError):
                cfg.resolve_collector_deliverable(bad_deliv)

            with self.assertRaises(ValueError):
                load_hub_config(
                    repo_root=REPO_ROOT,
                    node_id_override="../evil",
                    deliverable_root_override=str(deliverable),
                    state_root_override=str(tmp_path / "state"),
                )

            with self.assertRaises(ValueError):
                load_hub_config(
                    repo_root=REPO_ROOT,
                    node_id_override="win-cn",
                    deliverable_root_override=str(deliverable),
                    state_root_override=str(deliverable / "private_state"),
                )

    def test_p1_04_env_allowlist_isolates_platform_credentials(self):
        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        wechat_spec = next(c for c in cfg.collectors if c.id == "wechat")
        zhihu_spec = next(c for c in cfg.collectors if c.id == "zhihu")
        wechat_dir = cfg.resolve_collector_source(wechat_spec)
        zhihu_dir = cfg.resolve_collector_source(zhihu_spec)
        self.assertIsNotNone(wechat_dir)
        self.assertIsNotNone(zhihu_dir)

        injected = {
            "WECHAT_COLLECTOR_FEEDS": "{}",
            "ZHIHU_ACCESS_SECRET": "zh_sec_only",
            "AWS_SECRET_ACCESS_KEY": "aws_unrelated_secret",
        }
        with mock.patch.dict(os.environ, injected, clear=False):
            inv_wc = build_invocation(cfg, wechat_spec, wechat_dir, "doctor")
            inv_zh = build_invocation(cfg, zhihu_spec, zhihu_dir, "doctor")

        self.assertIn("WECHAT_COLLECTOR_FEEDS", inv_wc.env)
        self.assertNotIn("ZHIHU_ACCESS_SECRET", inv_wc.env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", inv_wc.env)

        self.assertIn("ZHIHU_ACCESS_SECRET", inv_zh.env)
        self.assertNotIn("WECHAT_COLLECTOR_FEEDS", inv_zh.env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", inv_zh.env)

    def test_p1_07_root_schema_oneof_and_invalid_run_record_filtered(self):
        schema = json.loads(
            (REPO_ROOT / "contracts" / "telemetry_ops.schema.json").read_text(encoding="utf-8")
        )
        self.assertIn("oneOf", schema)
        refs = {entry.get("$ref") for entry in schema["oneOf"]}
        self.assertEqual(
            refs,
            {
                "#/$defs/run_record",
                "#/$defs/node_profile",
                "#/$defs/error_bundle",
                "#/$defs/latest_status",
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            runs_dir = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "win-cn"
            runs_dir.mkdir(parents=True, exist_ok=True)
            now = datetime(2026, 12, 13, 12, 0, tzinfo=resolve_tz("Asia/Shanghai"))
            valid_rec = {
                "schema_version": "ops-run/v1",
                "run_id": "ok_1",
                "node_id": "win-cn",
                "platform": "wechat",
                "region": "cn",
                "action": "sync",
                "started_at": now.isoformat(),
                "finished_at": now.isoformat(),
                "duration_sec": 1.0,
                "status": "ok",
                "exit_code": 0,
                "metrics": {"fetched_new": 3},
            }
            bad_schema_rec = {
                **valid_rec,
                "run_id": "bad_1",
                "schema_version": "ops-run/v999",
                "metrics": {"fetched_new": 999},
            }
            bad_status_rec = {
                **valid_rec,
                "run_id": "bad_2",
                "status": "bogus_status",
                "metrics": {"fetched_new": 888},
            }
            (runs_dir / "2026-12.jsonl").write_text(
                "\n".join(json.dumps(r) for r in (valid_rec, bad_schema_rec, bad_status_rec)) + "\n",
                encoding="utf-8",
            )
            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )
            agg = aggregate_all(mac_cfg, now=now)
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["platforms"]["wechat"]["today_new"], 3)

    def test_p1_18_ci_workflow_and_macos_script_syntax(self):
        ci_file = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(ci_file.is_file())
        if not sys.platform.startswith("win"):
            proc = subprocess.run(
                ["bash", "-n", str(REPO_ROOT / "deploy" / "macos" / "install_launchd.sh")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_p1_19_zhihu_isolated_config_and_init_overwrite_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                state_root_override=str(tmp_path / "state"),
            )
            zhihu_spec = next(c for c in cfg.collectors if c.id == "zhihu")
            zhihu_dir = cfg.resolve_collector_source(zhihu_spec)
            self.assertIsNotNone(zhihu_dir)

            inv = build_invocation(cfg, zhihu_spec, zhihu_dir, "doctor")
            expected_cfg = str(cfg.state_root / "profiles" / "zhihu" / "config.json")
            self.assertIn("--config", inv.command)
            idx = inv.command.index("--config")
            self.assertEqual(inv.command[idx + 1], expected_cfg)

            zhihu_src = str(zhihu_dir / "src")
            added = False
            if zhihu_src not in sys.path:
                sys.path.insert(0, zhihu_src)
                added = True
            try:
                from zhihu_sync_cli.cli import main as zhihu_main

                conf_path = tmp_path / "zhihu_conf.json"
                out_dir = tmp_path / "out"
                st_dir = tmp_path / "st"

                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    rc1 = zhihu_main(
                        ["--config", str(conf_path), "init", "--output-dir", str(out_dir), "--state-dir", str(st_dir), "--json"]
                    )
                self.assertEqual(rc1, 0)
                self.assertTrue(conf_path.is_file())

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = zhihu_main(
                        ["--config", str(conf_path), "init", "--output-dir", str(out_dir), "--state-dir", str(st_dir), "--json"]
                    )
                self.assertEqual(rc2, 2)

                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = zhihu_main(
                        ["--config", str(conf_path), "init", "--force", "--output-dir", str(out_dir), "--state-dir", str(st_dir), "--json"]
                    )
                self.assertEqual(rc3, 0)
            finally:
                if added and zhihu_src in sys.path:
                    sys.path.remove(zhihu_src)


class TestPhase5P2Optimizations(unittest.TestCase):
    def test_p2_01_yaml_rejects_duplicate_keys_and_bad_indentation(self):
        with self.assertRaises(ValueError):
            loads_yaml_or_json("node_id: win-cn\nnode_id: mac-intl\n")
        with self.assertRaises(ValueError):
            loads_yaml_or_json("a: 1\n  b: 2\nc: 3\n")
        # 确认真实注册表与模板仍严格通过解析
        for rel in ("collectors.yaml", "node.example.yaml", "layout_map.example.yaml"):
            parsed = loads_yaml_or_json((REPO_ROOT / "registry" / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(parsed, dict)

    def test_p2_03_explicit_frontmatter_and_nonempty_section_checks(self):
        from hub.catalog import build_catalog_item

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            art_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            art_dir.mkdir(parents=True, exist_ok=True)
            spec = _make_spec("wechat", "wechat")
            spec.deliverable_rel_path = "01-采集产物/公众号"

            long_summary_only = art_dir / "summary_only.md"
            long_summary_only.write_text(
                "---\ntitle: 长摘要\nfull_text: false\n---\n\n## 核心总结\n\n## 正文\n" + ("摘要文字。" * 40),
                encoding="utf-8",
            )
            item1 = build_catalog_item(spec, long_summary_only, deliverable)
            self.assertFalse(item1["completeness"]["has_fulltext"])
            self.assertFalse(item1["completeness"]["has_summary"])

            with_summary = art_dir / "with_summary.md"
            with_summary.write_text(
                "---\ntitle: 含真实总结\n---\n\n## 核心总结\n这里是实际总结正文。\n",
                encoding="utf-8",
            )
            item2 = build_catalog_item(spec, with_summary, deliverable)
            self.assertTrue(item2["completeness"]["has_summary"])

    def test_p2_04_xhs_report_service_real_fields_mapping(self):
        xhs_spec = _make_spec("xhs", "xhs")
        norm = normalize_output(
            xhs_spec,
            "report",
            0,
            json.dumps(
                {
                    "exit_code": 0,
                    "code": "OK",
                    "metrics": {
                        "collection": {"active": 12},
                        "quality": {"done": 9, "pending": 3},
                        "backlog": {"video": 2, "image": 1},
                        "budget": {"used_calls": 7},
                    },
                }
            ),
            "",
        )
        self.assertEqual(norm.metrics["total_archived"], 9)
        self.assertEqual(norm.metrics["quota_used"], 7)
        self.assertEqual(norm.metrics["pending_queue"], 3)

    def test_p2_05_doctor_timestamp_and_error_bundle_truncation_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            def doc_run(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "ok"}), stderr="")

            res_doc = run_node_pipeline(
                cfg, action="doctor", platforms=["wechat"], skip_jitter=True, subprocess_run=doc_run
            )
            self.assertTrue(res_doc["node_profile"]["collectors"]["wechat"]["last_doctor_at"])

            def big_fail(cmd, **kwargs):
                return subprocess.CompletedProcess(
                    cmd, 53, stdout="A" * 5000, stderr="B" * 9000
                )

            run_node_pipeline(
                cfg,
                action="sync",
                platforms=["wechat"],
                skip_catalog=True,
                skip_jitter=True,
                subprocess_run=big_fail,
            )
            bundles = list(
                (deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "errors").glob("*.json")
            )
            self.assertEqual(len(bundles), 1)
            bundle = json.loads(bundles[0].read_text(encoding="utf-8"))
            self.assertTrue(bundle["stdout_truncated"])
            self.assertTrue(bundle["stderr_truncated"])

    def test_p2_07_invalid_platform_rejected_with_exit_50(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            deliverable.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )
            with self.assertRaises(ValueError):
                run_node_pipeline(cfg, action="doctor", platforms=["nonexistent_platform"])

            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                code = cli_main(
                    [
                        "--node",
                        "win-cn",
                        "--deliverable-root",
                        str(deliverable),
                        "--state-root",
                        str(tmp_path / "state"),
                        "catalog",
                        "--platform",
                        "nonexistent_platform",
                    ]
                )
            self.assertEqual(code, 50)


class TestPhase6WindowsHardening(unittest.TestCase):
    def test_p1_01_xhs_layout_not_forced_and_explicit_env_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(tmp_path / "90-自动运行"),
                state_root_override=str(tmp_path / "state"),
            )
            xhs_spec = next(c for c in cfg.collectors if c.id == "xhs")
            xhs_dir = cfg.resolve_collector_source(xhs_spec)
            self.assertIsNotNone(xhs_dir)

            base_env = {k: v for k, v in os.environ.items() if k != "XHS_LAYOUT"}
            with mock.patch.dict(os.environ, base_env, clear=True):
                inv = build_invocation(cfg, xhs_spec, xhs_dir, "doctor")
                self.assertNotIn("XHS_LAYOUT", inv.env)

            with mock.patch.dict(os.environ, {**base_env, "XHS_LAYOUT": "custom"}, clear=True):
                inv_custom = build_invocation(cfg, xhs_spec, xhs_dir, "doctor")
                self.assertEqual(inv_custom.env.get("XHS_LAYOUT"), "custom")

    def test_p1_02_utf8_bom_utf16_rejection_and_c0_control_char_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bom_cfg = tmp_path / "node_bom.yaml"
            bom_cfg.write_bytes(b"\xef\xbb\xbfnode_id: \"mac-intl\"\ntimezone: \"Asia/Shanghai\"\n")
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_config_path=bom_cfg,
                state_root_override=str(tmp_path / "state"),
            )
            self.assertEqual(cfg.node_id, "mac-intl")

            utf16_cfg = tmp_path / "node_utf16.yaml"
            utf16_cfg.write_bytes('node_id: "win-cn"\n'.encode("utf-16"))
            with self.assertRaises(ValueError):
                load_hub_config(
                    repo_root=REPO_ROOT,
                    node_config_path=utf16_cfg,
                    state_root_override=str(tmp_path / "state"),
                )

            bad_ctrl_cfg = tmp_path / "node_ctrl.yaml"
            bad_ctrl_cfg.write_text(
                'node_id: "win-cn"\ndeliverable_root: "C:\\backup\\file"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_hub_config(
                    repo_root=REPO_ROOT,
                    node_config_path=bad_ctrl_cfg,
                    state_root_override=str(tmp_path / "state"),
                )

    def test_p1_08_catalog_skips_symlink_dir_and_isolates_escaping_symlink_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            outside = tmp_path / "outside-secret"
            outside.mkdir(parents=True, exist_ok=True)
            (outside / "leak.md").write_text("# Secret Leak\n", encoding="utf-8")

            wechat_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            wechat_dir.mkdir(parents=True, exist_ok=True)
            (wechat_dir / "normal.md").write_text("# Normal Article\n", encoding="utf-8")

            try:
                (wechat_dir / "linked_dir").symlink_to(outside, target_is_directory=True)
                (wechat_dir / "escape.md").symlink_to(outside / "leak.md")
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"当前环境不支持创建符号链接: {exc}")

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )
            spec = next(c for c in cfg.collectors if c.id == "wechat")
            res = scan_platform_catalog(cfg, spec)
            self.assertEqual(res["indexed_items"], 1)
            self.assertEqual(res["read_errors"], 1)
            self.assertFalse(res["complete"])

    def test_p2_01_atomic_write_text_uses_lf_matching_manifest_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            wechat_dir = deliverable / "01-采集产物" / "公众号" / "文章类"
            wechat_dir.mkdir(parents=True, exist_ok=True)
            (wechat_dir / "a.md").write_text("# Title A\n", encoding="utf-8")
            (wechat_dir / "b.md").write_text("# Title B\n", encoding="utf-8")

            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )
            spec = next(c for c in cfg.collectors if c.id == "wechat")
            res = scan_platform_catalog(cfg, spec)
            self.assertEqual(res["indexed_items"], 2)

            shard_bytes = (deliverable / res["shard_rel_path"]).read_bytes()
            self.assertNotIn(b"\r\n", shard_bytes)
            manifest = json.loads((deliverable / res["manifest_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(shard_bytes).hexdigest(), manifest["sha256"])

    def test_p2_02_redact_windows_case_and_escaped_backslash_and_no_basic_false_positive(self):
        self.assertEqual(redact_text("Basic authentication failed"), "Basic authentication failed")
        auth_masked = redact_text("Authorization: Basic dXNlcjpwYXNz")
        self.assertNotIn("dXNlcjpwYXNz", auth_masked)
        self.assertIn("[REDACTED]", auth_masked)
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\Apollo\AppData\Local"}):
            sample = r"failed at c:\users\apollo\appdata\local\xhs and C:\\Users\\APOLLO\\AppData\\Local\\cache"
            masked = redact_text(sample)
            self.assertNotIn("apollo", masked.lower())
            self.assertIn("~", masked)

    def test_p2_03_vpn_gate_normalizes_blocked_country_names(self):
        def cn_fetch(url: str, timeout: float):
            if "ip.sb" in url:
                return 200, json.dumps({"country_code": "CN", "ip": "114.114.114.114"})
            return 204, ""

        for blocked_entry in ("China", "中国"):
            res = check_vpn_gate(
                probe_urls=["https://api.ip.sb/geoip"],
                blocked_country_codes=[blocked_entry],
                connectivity_check_urls=["https://www.youtube.com/generate_204"],
                fetch_fn=cn_fetch,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.exit_code, 11)

    def test_p2_10_aggregator_handles_corrupted_profile_bytes_without_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            win_ops = deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn"
            win_ops.mkdir(parents=True, exist_ok=True)
            (win_ops / "node_profile.json").write_bytes(b"\xff\xfeinvalid-json")

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )
            agg = aggregate_all(mac_cfg, now=datetime(2026, 12, 13, 12, 0, tzinfo=resolve_tz("Asia/Shanghai")))
            self.assertTrue(agg["ok"])

    def test_p1_10_xhs_missing_tzdata_maps_to_exit_11(self):
        xhs_src = str(REPO_ROOT / "collectors" / "cn" / "xhs" / "src")
        added = False
        if xhs_src not in sys.path:
            sys.path.insert(0, xhs_src)
            added = True
        try:
            from types import SimpleNamespace
            from xhs_collector import config as xhs_config
            from xhs_collector.contract import Code, CollectorError

            with tempfile.TemporaryDirectory() as tmp:
                args = SimpleNamespace(
                    profile="default",
                    config=None,
                    output_dir=str(Path(tmp) / "out"),
                    timezone="Asia/Shanghai",
                    layout=None,
                    video_dir=None,
                    image_dir=None,
                    ledger_md=None,
                    ledger_xlsx=None,
                    browser_channel=None,
                    browser_executable=None,
                    headless=None,
                    mode=None,
                    safety_min_ratio=None,
                    max_pages=None,
                )
                env = {"XHS_HOME": str(Path(tmp) / "home")}

                with mock.patch.object(
                    xhs_config, "ZoneInfo", side_effect=ZoneInfoNotFoundError("no tzdata")
                ):
                    with self.assertRaises(CollectorError) as ctx_missing:
                        xhs_config.load_config(args, env=env)
                    self.assertEqual(int(ctx_missing.exception.code), int(Code.BROWSER_UNAVAILABLE))

                def only_utc_valid(name: str):
                    if name == "UTC":
                        return timezone.utc
                    raise ZoneInfoNotFoundError(name)

                args_bad_tz = SimpleNamespace(**{**vars(args), "timezone": "Invalid/Timezone"})
                with mock.patch.object(xhs_config, "ZoneInfo", side_effect=only_utc_valid):
                    with self.assertRaises(CollectorError) as ctx_bad:
                        xhs_config.load_config(args_bad_tz, env=env)
                    self.assertEqual(int(ctx_bad.exception.code), int(Code.CONFIG_INVALID))
        finally:
            if added and xhs_src in sys.path:
                sys.path.remove(xhs_src)

    def test_p1_06_windows_ps1_bom_and_powershell51_guards(self):
        for rel in ("deploy/windows/register_task.ps1", "deploy/windows/run_win_cn.ps1"):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), f"{rel} 必须保留 UTF-8 BOM 以兼容 PowerShell 5.1")
            raw.decode("utf-8-sig")

        ps_text = (REPO_ROOT / "deploy" / "windows" / "register_task.ps1").read_text(encoding="utf-8-sig")
        self.assertNotIn('sys.executable)" 2>$null | Select-Object -First 1', ps_text)
        self.assertIn("$RealExit = $LASTEXITCODE", ps_text)
        self.assertIn("IsNullOrWhiteSpace($RealPath)", ps_text)
        self.assertIn("TrimEnd('\\', '/')", ps_text)
        self.assertIn("Get-Command $PythonExe -All -CommandType Application", ps_text)

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("shell: powershell", ci_text)
        self.assertIn("Test-ValidPythonExe", ci_text)

        if sys.platform.startswith("win") and shutil.which("powershell"):
            script = (
                "$ErrorActionPreference='Stop';"
                "$t=$null;$e=$null;"
                "$p=(Resolve-Path 'deploy/windows/register_task.ps1').ProviderPath;"
                "$ast=[System.Management.Automation.Language.Parser]::ParseFile($p,[ref]$t,[ref]$e);"
                "if($e.Count -gt 0){throw 'AST parse failed'};"
                "$fn=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Test-ValidPythonExe'},$true);"
                "Invoke-Expression $fn.Extent.Text;"
                "$ok=Test-ValidPythonExe -Candidate $env:COLLECTOR_TEST_PYTHON;"
                "if(-not $ok){throw 'valid python rejected'};"
                "$bad=Test-ValidPythonExe -Candidate 'C:\\Users\\ci\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe';"
                "if($bad){throw 'WindowsApps stub not rejected'}"
            )
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                env={**os.environ, "COLLECTOR_TEST_PYTHON": sys.executable},
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_v030_xhs_queue_metrics_normalization(self):
        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        xhs = next(c for c in cfg.collectors if c.id == "xhs")
        # 1. dispatch enqueued items should not be downgraded to no_change and should populate pending_queue
        dispatch_payload = {
            "exit_code": 0,
            "code": "OK",
            "metrics": {
                "sync": {"new": 0},
                "dispatch": {"processed": 2, "succeeded": 0, "failed": 0, "queued": 2, "dd_calls": 0},
            },
        }
        res1 = normalize_output(xhs, "sync", 0, json.dumps(dispatch_payload), "")
        self.assertEqual(res1.status, "ok")
        self.assertEqual(res1.metrics["pending_queue"], 2)
        self.assertEqual(res1.metrics["quota_used"], 0)

        # 2. report with summary_queue reflects pending+failed when backlog is 0
        report_payload = {
            "exit_code": 0,
            "code": "OK",
            "metrics": {
                "backlog": {"video": 0, "image": 0},
                "summary_queue": {"pending": 3, "failed": 1, "done": 5},
                "quality": {"done": 5},
            },
        }
        res2 = normalize_output(xhs, "report", 0, json.dumps(report_payload), "")
        self.assertEqual(res2.metrics["pending_queue"], 4)

        # 3. xhs env allowlist passes ZHIPU_API_KEY / GLM_API_KEY for video fallback
        resolved = cfg.resolve_collector_source(xhs)
        with mock.patch.dict(os.environ, {"ZHIPU_API_KEY": "zhipu-test", "GLM_API_KEY": "glm-test"}, clear=True):
            inv = build_invocation(cfg, xhs, resolved, "sync")
        self.assertEqual(inv.env.get("ZHIPU_API_KEY"), "zhipu-test")
        self.assertEqual(inv.env.get("GLM_API_KEY"), "glm-test")


class TestV041AuditFixes(unittest.TestCase):
    def test_versions_consistent_across_root_and_plugins(self):
        import hub
        import tomllib

        root_toml = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(hub.__version__, root_toml["project"]["version"])
        self.assertEqual(hub.__version__, "0.4.1")

        for cid in ("wechat", "zhihu", "xhs"):
            cdir = REPO_ROOT / "collectors" / "cn" / cid
            ctoml = tomllib.loads((cdir / "pyproject.toml").read_text(encoding="utf-8"))
            cplugin = json.loads((cdir / "plugin.json").read_text(encoding="utf-8"))
            self.assertEqual(cplugin["version"], ctoml["project"]["version"], f"{cid} plugin.json 版本需与 pyproject.toml 一致")

    def test_redaction_quoted_tokens_nested_lists_and_extra_paths(self):
        sample = (
            'api_key="raw_secret_abc" {\'access_secret\': \'raw_secret_xyz\'} '
            'Authorization: Token ghp_1234567890abcdef '
            'D:\\OneDrive\\90-自动运行\\01-采集产物\\xhs'
        )
        masked = redact_text(sample, extra_paths=[r"D:\OneDrive\90-自动运行"])
        self.assertNotIn("raw_secret_abc", masked)
        self.assertNotIn("raw_secret_xyz", masked)
        self.assertNotIn("ghp_1234567890abcdef", masked)
        self.assertNotIn("OneDrive", masked)
        self.assertEqual(redact_text("Basic authentication failed"), "Basic authentication failed")

        nested = redact_value({"tokens": ["tok_a", "tok_b"], "cookies": [{"sid": "raw_cookie"}]})
        self.assertEqual(nested["tokens"], ["[REDACTED]", "[REDACTED]"])
        self.assertEqual(nested["cookies"], [{"sid": "[REDACTED]"}])

    def test_vpn_gate_blocks_non_https_and_private_ips(self):
        called = []

        def fake_fetch(url: str, timeout: float):
            called.append(url)
            return 200, json.dumps({"country_code": "US", "ip": "1.2.3.4"})

        for bad_url in ("file:///etc/passwd", "http://api.ip.sb/geoip", "https://127.0.0.1/geoip", "https://169.254.169.254/latest"):
            res = check_vpn_gate(
                probe_urls=[bad_url],
                connectivity_check_urls=["https://www.youtube.com/generate_204"],
                fetch_fn=fake_fetch,
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.exit_code, 11)
        self.assertEqual(called, [])

    def test_catalog_wechat_angle_brackets_and_manifest_integrity_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            wechat_art = deliverable / "01-采集产物" / "公众号" / "文章类"
            wechat_assets = deliverable / "01-采集产物" / "公众号" / "assets" / "images" / "w1"
            wechat_art.mkdir(parents=True, exist_ok=True)
            wechat_assets.mkdir(parents=True, exist_ok=True)
            (wechat_assets / "1.png").write_bytes(b"png")
            (wechat_art / "2026-12-18_微信图文.md").write_text(
                "# 微信图文测试\n\n"
                "![远程图](<https://mmbiz.qpic.cn/mmbiz_png/abc/0?wx_fmt=png>)\n"
                "![本地图](<../assets/images/w1/1.png>)\n"
                + ("正文内容" * 40),
                encoding="utf-8",
            )
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "state"),
            )
            wechat = next(c for c in cfg.collectors if c.id == "wechat")
            scan_platform_catalog(cfg, wechat)
            merged_ok = merge_unified_catalog(cfg)
            self.assertEqual(merged_ok["total_items"], 1)
            unified_item = json.loads(
                (deliverable / merged_ok["unified_rel_path"]).read_text(encoding="utf-8").splitlines()[0]
            )
            self.assertEqual(unified_item["assets"]["media"], ["01-采集产物/公众号/assets/images/w1/1.png"])
            self.assertEqual(unified_item["assets"]["cover"], "01-采集产物/公众号/assets/images/w1/1.png")

            # 模拟 OneDrive 半同步截断分片（sha256 与条数不符），应回退保留历史 unified_catalog 条目并发出告警
            shard_path = deliverable / "02-运行摘要" / "内容采集" / "catalog" / "shards" / "win-cn" / "wechat.jsonl"
            shard_path.write_text("", encoding="utf-8")
            merged_torn = merge_unified_catalog(cfg)
            self.assertEqual(merged_torn["total_items"], 1)
            self.assertTrue(merged_torn["shard_warnings"])

    def test_adapters_reconcile_exit_and_zhihu_error_categories_and_xhs_drain(self):
        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        wechat = next(c for c in cfg.collectors if c.id == "wechat")
        zhihu = next(c for c in cfg.collectors if c.id == "zhihu")
        xhs = next(c for c in cfg.collectors if c.id == "xhs")
        generic = _make_spec("youtube", "generic_v2")

        # exit_code=0 与失败 status 不允许共存
        res_bad_zero = normalize_output(generic, "sync", 0, json.dumps({"status": "auth_required", "exit_code": 0}), "")
        self.assertEqual(res_bad_zero.exit_code, 10)
        res_wechat_zero = normalize_output(wechat, "sync", 0, json.dumps({"status": "blocked", "code": "BLOCKED"}), "")
        self.assertEqual(res_wechat_zero.exit_code, 30)

        # wechat auth 无订阅源禁止假绿；zhihu doctor 未配密钥禁止假绿
        res_wechat_auth = normalize_output(wechat, "auth", 0, json.dumps({"status": "ok", "metrics": {"sources_enabled": 0}}), "")
        self.assertEqual(res_wechat_auth.exit_code, 50)
        res_zh_doc = normalize_output(zhihu, "doctor", 0, json.dumps({"ok": True, "secret_configured": False}), "")
        self.assertEqual(res_zh_doc.exit_code, 50)

        # zhihu rc=3 按 error_category 区分 20 / 53 / 10
        res_zh_rl = normalize_output(zhihu, "sync", 3, json.dumps({"ok": False, "error": "rate", "error_category": "rate_limit", "api_code": 30001}), "")
        self.assertEqual((res_zh_rl.exit_code, res_zh_rl.status), (20, "rate_limited"))
        res_zh_prov = normalize_output(zhihu, "sync", 3, json.dumps({"ok": False, "error": "503", "error_category": "provider", "http_status": 503}), "")
        self.assertEqual((res_zh_prov.exit_code, res_zh_prov.status), (53, "provider_error"))

        # xhs drain 构造与指标映射
        inv = build_invocation(cfg, xhs, cfg.resolve_collector_source(xhs), "drain", stale_minutes=45)
        self.assertIn("fallback-api", inv.command)
        self.assertIn("--include-failed", inv.command)
        self.assertIn("45", inv.command)
        res_drain = normalize_output(
            xhs,
            "drain",
            0,
            json.dumps({"exit_code": 0, "code": "OK", "metrics": {"processed": 2, "succeeded": 2, "failed": 0, "api_calls": 2}}),
            "",
        )
        self.assertEqual((res_drain.status, res_drain.metrics["updated"], res_drain.metrics["quota_used"]), ("ok", 2, 2))

    def test_drain_pipeline_and_aggregator_lock_busy_guard_and_fold_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            xhs_dir = deliverable / "01-采集产物" / "小红书" / "图文类"
            xhs_dir.mkdir(parents=True, exist_ok=True)
            cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="win-cn",
                deliverable_root_override=str(deliverable),
                state_root_override=str(state_dir),
            )

            # 先写一个 sync 的当日幂等锁，验证 drain 不会被当日 sync 锁阻塞且能刷新 catalog
            def fake_drain(cmd, **kwargs):
                (xhs_dir / "2026-12-18_兜底成稿.md").write_text("---\nuid: xhs:drain1\ntitle: 兜底成稿\n---\n正文\n", encoding="utf-8")
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"exit_code": 0, "code": "OK", "metrics": {"processed": 1, "succeeded": 1, "failed": 0, "api_calls": 1}}),
                    stderr="",
                )

            drain_res = run_node_pipeline(cfg, action="drain", platforms=["xhs"], skip_jitter=True, subprocess_run=fake_drain)
            self.assertEqual(drain_res["exit_code"], 0)
            self.assertEqual(len(drain_res["catalog"]), 1)
            self.assertEqual(drain_res["catalog"][0]["indexed_items"], 1)

            # 同一天再写一条红灯失败后跟一条 lock_busy，aggregator 必须保持红灯而不被 lock_busy 洗白
            runs_file = deliverable / "02-运行摘要" / "内容采集" / "ops" / "runs" / "win-cn" / "2026-12.jsonl"
            runs_file.parent.mkdir(parents=True, exist_ok=True)
            with runs_file.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "schema_version": "ops-run/v1",
                            "run_id": "r_red",
                            "node_id": "win-cn",
                            "platform": "wechat",
                            "region": "cn",
                            "action": "sync",
                            "dry_run": False,
                            "started_at": "2026-12-18T01:30:00+00:00",
                            "finished_at": "2026-12-18T01:31:00+00:00",
                            "duration_sec": 1.0,
                            "status": "auth_required",
                            "exit_code": 10,
                            "message": "auth expired",
                            "action_required": "请重登微信",
                            "error_bundle_rel_path": None,
                            "metrics": {},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "schema_version": "ops-run/v1",
                            "run_id": "r_busy",
                            "node_id": "win-cn",
                            "platform": "wechat",
                            "region": "cn",
                            "action": "sync",
                            "dry_run": False,
                            "started_at": "2026-12-18T01:35:00+00:00",
                            "finished_at": "2026-12-18T01:35:01+00:00",
                            "duration_sec": 0.1,
                            "status": "lock_busy",
                            "exit_code": 12,
                            "message": "busy",
                            "action_required": None,
                            "error_bundle_rel_path": None,
                            "metrics": {},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

            mac_cfg = load_hub_config(
                repo_root=REPO_ROOT,
                node_id_override="mac-intl",
                deliverable_root_override=str(deliverable),
                state_root_override=str(tmp_path / "mac_state"),
            )
            agg = aggregate_all(
                mac_cfg,
                write_weekly=True,
                now=datetime(2026, 12, 18, 12, 0, tzinfo=resolve_tz("Asia/Shanghai")),
            )
            snap = json.loads((deliverable / agg["snapshot_rel_path"]).read_text(encoding="utf-8"))
            self.assertEqual(snap["platforms"]["wechat"]["health"], "red")
            daily_md = (deliverable / agg["daily_report_rel_path"]).read_text(encoding="utf-8")
            self.assertIn("已启用平台采集状态总览", daily_md)
            self.assertIn("7 个规划中平台尚未启用，已默认折叠", daily_md)
            self.assertNotIn("`youtube`", daily_md)

    def test_deploy_scripts_drain_integration_and_syntax(self):
        run_ps1 = (REPO_ROOT / "deploy" / "windows" / "run_win_cn.ps1").read_text(encoding="utf-8-sig")
        self.assertIn('"--action", "drain"', run_ps1)
        self.assertIn("win-cn_${SafeActionTag}_${Today}.log", run_ps1)
        self.assertNotIn("-m\", \"xhs_collector\"", run_ps1)

        reg_ps1 = (REPO_ROOT / "deploy" / "windows" / "register_task.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[switch]$Uninstall", reg_ps1)
        self.assertIn("Unregister-ScheduledTask", reg_ps1)

        proc = subprocess.run(
            [
                "bash",
                "-n",
                str(REPO_ROOT / "deploy" / "macos" / "install_launchd.sh"),
                str(REPO_ROOT / "deploy" / "macos" / "run_mac_intl.sh"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
