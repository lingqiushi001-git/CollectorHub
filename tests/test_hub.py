import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from hub.adapters import build_invocation, normalize_output
from hub.aggregator import aggregate_all
from hub.catalog import merge_unified_catalog, scan_platform_catalog
from hub.cli import main as cli_main
from hub.config import CollectorSpec, load_hub_config
from hub.redact import redact_text
from hub.runner import run_node_pipeline
from hub.runtime import NodeRunLock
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
        self.assertEqual([c.id for c in cn], ["wechat", "zhihu", "xhs"])
        for spec in cn:
            resolved = cfg.resolve_collector_source(spec)
            self.assertIsNotNone(resolved, f"{spec.id} source should resolve inside Monorepo")
            self.assertTrue((resolved / "pyproject.toml").is_file())
            inv = build_invocation(cfg, spec, resolved, "sync")
            self.assertEqual(inv.env.get("PYTHONUTF8"), "1")
            self.assertEqual(inv.env.get("PYTHONIOENCODING"), "utf-8")
            if spec.adapter == "xhs":
                self.assertEqual(inv.env.get("XHS_LAYOUT"), "custom")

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
            noon_bj = datetime(2026, 12, 11, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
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
            now = datetime(2026, 12, 11, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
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


if __name__ == "__main__":
    unittest.main()
