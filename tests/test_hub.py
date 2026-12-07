import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hub.adapters import build_invocation, normalize_output
from hub.aggregator import aggregate_all
from hub.catalog import merge_unified_catalog, scan_platform_catalog
from hub.config import CollectorSpec, load_hub_config
from hub.redact import redact_text
from hub.runner import run_node_pipeline
from hub.vpn_gate import check_vpn_gate
from hub.yaml_lite import loads_yaml_or_json


REPO_ROOT = Path(__file__).resolve().parent.parent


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

    def test_zero_hardcoded_paths_and_fallback_discovery(self):
        cfg = load_hub_config(repo_root=REPO_ROOT, node_id_override="win-cn")
        cn = cfg.collectors_for_node("win-cn", only_enabled=True)
        self.assertEqual([c.id for c in cn], ["wechat", "zhihu", "xhs"])
        for spec in cn:
            resolved = cfg.resolve_collector_source(spec)
            self.assertIsNotNone(resolved, f"{spec.id} source should resolve via fallback")
            self.assertTrue((resolved / "pyproject.toml").is_file())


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
    def test_wechat_window_gap_warning(self):
        spec = CollectorSpec(
            id="wechat",
            display_name="微信公众号",
            node="win-cn",
            region="cn",
            order=10,
            enabled=True,
            status="active",
            adapter="wechat",
            source_rel_path="collectors/cn/wechat",
            deliverable_rel_path="01-采集产物/公众号",
        )
        stdout = json.dumps(
            {
                "status": "ok",
                "code": "OK",
                "message": "synced",
                "metrics": {"archived": 3, "total_articles": 23},
                "warnings": [{"code": "WINDOW_GAP_SUSPECTED", "message": "gap"}],
            }
        )
        norm = normalize_output(spec, "sync", 0, stdout, "")
        self.assertEqual(norm.exit_code, 0)
        self.assertEqual(norm.metrics["fetched_new"], 3)
        self.assertIn("WINDOW_GAP_SUSPECTED", norm.action_required or "")

    def test_xhs_exit_codes_and_zhihu_mapping(self):
        xhs_spec = CollectorSpec(
            id="xhs",
            display_name="小红书",
            node="win-cn",
            region="cn",
            order=30,
            enabled=True,
            status="active",
            adapter="xhs",
            source_rel_path="collectors/cn/xhs",
            deliverable_rel_path="01-采集产物/小红书",
        )
        norm_rate = normalize_output(
            xhs_spec,
            "sync",
            20,
            json.dumps(
                {
                    "exit_code": 20,
                    "code": "QUOTA_OR_RATELIMIT",
                    "stop_reason": "DAILY_CAP",
                    "retry_at": "2026-12-08T00:00:00+08:00",
                    "metrics": {"dd_calls_today": 36},
                }
            ),
            "",
        )
        self.assertEqual(norm_rate.exit_code, 20)
        self.assertEqual(norm_rate.status, "rate_limited")
        self.assertEqual(norm_rate.metrics["quota_used"], 36)

        zhihu_spec = CollectorSpec(
            id="zhihu",
            display_name="知乎",
            node="win-cn",
            region="cn",
            order=20,
            enabled=True,
            status="active",
            adapter="zhihu",
            source_rel_path="collectors/cn/zhihu",
            deliverable_rel_path="01-采集产物/知乎",
        )
        norm_zh = normalize_output(
            zhihu_spec,
            "sync",
            4,
            json.dumps(
                {
                    "ok": False,
                    "processed": 5,
                    "failed_favlists": 1,
                    "write_errors": 0,
                    "failed_count": 2,
                    "pending_left": 7,
                }
            ),
            "",
        )
        self.assertEqual(norm_zh.exit_code, 40)
        self.assertEqual(norm_zh.status, "partial")
        self.assertEqual(norm_zh.metrics["dead_letter"], 2)
        self.assertEqual(norm_zh.metrics["pending_queue"], 7)

    def test_redact_masks_secrets_and_home(self):
        home_path = str(Path.home() / "secret_dir")
        raw = (
            f"Authorization: Bearer abcdef123456\n"
            f"api_key=sk-test1234567890abcdef\n"
            f"path={home_path}/file.txt"
        )
        masked = redact_text(raw)
        self.assertNotIn("abcdef123456", masked)
        self.assertNotIn("sk-test1234567890abcdef", masked)
        self.assertNotIn(str(Path.home()), masked)
        self.assertIn("[REDACTED]", masked)


class TestRunnerCatalogAndAggregator(unittest.TestCase):
    def test_end_to_end_pipeline_idempotency_error_bundle_and_aggregation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            deliverable = tmp_path / "90-自动运行"
            state_dir = tmp_path / "state"
            deliverable.mkdir(parents=True, exist_ok=True)

            # 创建测试交付物（含台账跳过文件 + 正文 + 逐字稿 + 本地图片）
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

            # 模拟 subprocess：wechat 成功，zhihu 失败触发脱敏报错包，xhs 成功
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
                                "metrics": {"archived": 1, "total_articles": 1},
                            }
                        ),
                        stderr="",
                    )
                if "zhihu_sync_cli" in joined:
                    return subprocess.CompletedProcess(
                        cmd,
                        3,
                        stdout=json.dumps({"ok": False, "error": "token invalid"}),
                        stderr=f"ZHIHU_ACCESS_SECRET=my_super_secret_12345 at {Path.home()}/zhihu",
                    )
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "exit_code": 0,
                            "code": "OK",
                            "stages": {"sync": {"new_notes": 1}, "dispatch": {"processed": 1}},
                            "metrics": {"total_notes": 1},
                        }
                    ),
                    stderr="",
                )

            res1 = run_node_pipeline(
                cfg,
                action="sync",
                skip_jitter=True,
                subprocess_run=fake_run,
            )
            self.assertEqual(res1["exit_code"], 10)
            self.assertTrue((deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "node_profile.json").is_file())

            # 验证脱敏报错包
            err_files = list((deliverable / "02-运行摘要" / "内容采集" / "ops" / "nodes" / "win-cn" / "errors").glob("*.json"))
            self.assertEqual(len(err_files), 1)
            err_text = err_files[0].read_text(encoding="utf-8")
            self.assertNotIn("my_super_secret_12345", err_text)
            self.assertNotIn(str(Path.home()), err_text)
            self.assertIn("[REDACTED]", err_text)

            # 再次运行验证单日幂等锁：wechat 与 xhs 被跳过，zhihu 因上次失败继续重试
            calls = []

            def fake_run_2(cmd, **kwargs):
                calls.append(" ".join(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "processed": 2, "total_known": 2}),
                    stderr="",
                )

            res2 = run_node_pipeline(
                cfg,
                action="sync",
                skip_jitter=True,
                subprocess_run=fake_run_2,
            )
            self.assertEqual(res2["exit_code"], 0)
            self.assertEqual(len(calls), 1)
            self.assertIn("zhihu_sync_cli", calls[0])
            statuses_2 = {r["platform"]: r["status"] for r in res2["runs"]}
            self.assertEqual(statuses_2["wechat"], "skipped")
            self.assertEqual(statuses_2["xhs"], "skipped")
            self.assertEqual(statuses_2["zhihu"], "ok")

            # 验证 Mac mini 汇总与未来个人工作台统一内容目录（绝对路径零泄露）
            agg = aggregate_all(cfg, write_weekly=True)
            self.assertTrue(agg["ok"])
            self.assertEqual(agg["catalog_summary"]["total_items"], 2)
            self.assertEqual(agg["catalog_summary"]["with_transcript"], 1)
            self.assertEqual(agg["catalog_summary"]["with_summary"], 1)

            unified_path = deliverable / "02-运行摘要" / "内容采集" / "catalog" / "unified_catalog.jsonl"
            unified_text = unified_path.read_text(encoding="utf-8")
            self.assertNotIn(str(tmp_path), unified_text)
            items = [json.loads(line) for line in unified_text.splitlines() if line.strip()]
            self.assertEqual(len(items), 2)
            wechat_item = next(i for i in items if i["platform"] == "wechat")
            self.assertEqual(
                wechat_item["assets"]["media"],
                ["01-采集产物/公众号/assets/images/a1/1.png"],
            )

            daily_md = deliverable / agg["daily_report_rel_path"]
            weekly_md = deliverable / agg["weekly_report_rel_path"]
            self.assertTrue(daily_md.is_file())
            self.assertTrue(weekly_md.is_file())
            self.assertIn("status: 待验收", daily_md.read_text(encoding="utf-8"))
            self.assertIn("status: 待验收", weekly_md.read_text(encoding="utf-8"))

            # 验证 48h 心跳超时告警
            future = datetime.now(timezone.utc) + timedelta(hours=60)
            agg_stale = aggregate_all(cfg, now=future)
            snap = json.loads(
                (deliverable / agg_stale["snapshot_rel_path"]).read_text(encoding="utf-8")
            )
            self.assertTrue(snap["nodes"]["win-cn"]["stale"])
            self.assertTrue(
                any(
                    item["platform"] == "node_heartbeat" and item["node_id"] == "win-cn"
                    for item in snap["action_required_items"]
                )
            )


if __name__ == "__main__":
    unittest.main()
