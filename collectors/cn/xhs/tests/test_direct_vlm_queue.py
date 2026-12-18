import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xhs_collector import cli
from xhs_collector.config import DEFAULTS, load_config
from xhs_collector.core.dispatch_service import DispatchService
from xhs_collector.core.queue_service import QueueService
from xhs_collector.platform.cdp import CDPError
from xhs_collector.providers.base import ExtractResult, MultimodalResult, SummaryResult
from xhs_collector.providers.direct_image import DirectImageProvider
from xhs_collector.providers.direct_video import DirectVideoProvider
from xhs_collector.providers.llm_openai import OpenAICompatibleProvider
from xhs_collector.store import db


_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, content_type: str = "image/png"):
        self._stream = io.BytesIO(payload)
        self.headers = {"Content-Type": content_type}

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeCDPClient:
    def __init__(self, state, *, nav_error=None, raise_on_eval=False):
        self.state = state
        self.nav_error = nav_error
        self.raise_on_eval = raise_on_eval
        self.navigated = []

    def command(self, method, params=None):
        if method == "Page.navigate":
            self.navigated.append(params["url"])
            return {"errorText": self.nav_error} if self.nav_error else {}
        if method == "Runtime.evaluate":
            if self.raise_on_eval:
                raise CDPError("eval failed")
            return {"result": {"value": self.state}}
        return {}


class DirectImageProviderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.staging = Path(self.temp.name) / "staging"

    def tearDown(self):
        self.temp.cleanup()

    def test_extracts_desc_and_downloads_whitelisted_images_only(self):
        token = "fixture-secret-token-123456"
        client = _FakeCDPClient({
            "ready": True,
            "desc": f"财务自动化正文内容，包含敏感片段 {token}",
            "urls": [
                "https://sns-webpic-qc.xhscdn.com/pic1",
                "https://evil.example.com/should-skip.png",
                "https://ci.xiaohongshu.com/pic2",
            ],
            "limited": False,
            "unavailable": False,
            "deleted": False,
        })
        requested_urls = []

        def fake_open(request, *, timeout):
            requested_urls.append(request.full_url)
            return _FakeHTTPResponse(_PNG_BYTES, "image/png")

        provider = DirectImageProvider(
            DEFAULTS, client, staging_root=self.staging, opener=fake_open, sleep_fn=lambda _: None,
        )
        result = provider.extract_image({"note_id": "img001", "xsec_token": token})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.staging_dir, "img001")
        self.assertEqual(result.image_paths, ("01.png", "02.png"))
        self.assertTrue(result.requires_vlm)
        self.assertNotIn(token, result.text)
        self.assertEqual(len(requested_urls), 2)
        self.assertTrue((self.staging / "img001" / "01.png").is_file())
        self.assertTrue((self.staging / "img001" / "02.png").is_file())

    def test_rate_limit_unavailable_and_cdp_interruption(self):
        limited = DirectImageProvider(
            DEFAULTS,
            _FakeCDPClient({"ready": True, "limited": True, "unavailable": False, "desc": "", "urls": []}),
            staging_root=self.staging, sleep_fn=lambda _: None,
        ).extract_image({"note_id": "img002", "xsec_token": ""})
        self.assertEqual((limited.status, limited.reason), ("channel_rate_limited", "DIRECT_RATE_LIMITED"))

        deleted = DirectImageProvider(
            DEFAULTS,
            _FakeCDPClient({"ready": True, "limited": False, "unavailable": True, "deleted": True, "desc": "", "urls": []}),
            staging_root=self.staging, sleep_fn=lambda _: None,
        ).extract_image({"note_id": "img003", "xsec_token": ""})
        self.assertEqual((deleted.status, deleted.permanent), ("confirmed_unavailable", True))

        interrupted = DirectImageProvider(
            DEFAULTS,
            _FakeCDPClient({}, raise_on_eval=True),
            staging_root=self.staging, sleep_fn=lambda _: None,
        ).extract_image({"note_id": "img004", "xsec_token": ""})
        self.assertEqual((interrupted.status, interrupted.reason), ("page_transient", "cdp_interrupted"))


class MultimodalOpenAITest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.img = Path(self.temp.name) / "01.png"
        self.img.write_bytes(_PNG_BYTES)
        self.config = deepcopy(DEFAULTS)
        self.config["llm"].update(base_url="https://api.example.invalid/v1", model="deepseek-v4.1-flash")
        self.key = "fixture-key-" + "9" * 16
        self.opener = Mock()

    def tearDown(self):
        self.temp.cleanup()

    def test_multimodal_payload_parses_fenced_json_and_redacts_key(self):
        content = (
            "```json\n"
            + json.dumps({
                "raw_text": "这是完整的图文整合原文内容，包含表格数据与流程说明，长度超过三十个字符。" + self.key,
                "summary": "一句不超过四十字的核心概括。\n- 要点一：流程明确\n- 要点二：数据完整",
            }, ensure_ascii=False)
            + "\n```"
        )
        self.opener.return_value = io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
        with patch("xhs_collector.platform.secrets.get_secret", return_value=self.key):
            result = OpenAICompatibleProvider(self.config, opener=self.opener).extract_and_summarize(
                "原始正文", [self.img], title="测试图文", author="测试作者",
            )
        self.assertEqual(result.status, "ok")
        self.assertNotIn(self.key, result.raw_text)
        self.assertIn("一句不超过四十字", result.summary)
        payload = json.loads(self.opener.call_args.args[0].data)
        user_content = payload["messages"][1]["content"]
        self.assertIsInstance(user_content, list)
        self.assertEqual(user_content[0]["type"], "text")
        self.assertEqual(user_content[1]["type"], "image_url")
        self.assertTrue(user_content[1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_queue_mode_requires_explicit_fallback_flag(self):
        self.config["capabilities"]["summary"] = "queue"
        provider = OpenAICompatibleProvider(self.config, opener=self.opener)
        self.assertEqual(provider.summarize("本地原文").status, "disabled")
        self.assertEqual(provider.extract_and_summarize("本地原文", [self.img]).status, "disabled")
        self.opener.assert_not_called()

        response = {"choices": [{"message": {"content": "概括\n- 要点一"}}]}
        self.opener.return_value = io.BytesIO(json.dumps(response).encode())
        with patch("xhs_collector.platform.secrets.get_secret", return_value=self.key):
            res = provider.summarize("本地原文", allow_queue_fallback=True)
        self.assertEqual(res.status, "ok")

    def test_video_multimodal_uses_dedicated_video_endpoint_and_sends_video_url(self):
        video_file = Path(self.temp.name) / "video.mp4"
        video_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 64)
        self.config["capabilities"]["summary"] = "queue"
        self.config["llm"].update(
            video_base_url="https://open.bigmodel.cn/api/paas/v4",
            video_model="GLM-5.3-Flash",
            video_api_key_env="ZHIPU_API_KEY",
        )
        video_key = "zhipu-fixture-" + "8" * 16
        content = json.dumps({
            "raw_text": "视频逐字稿完整内容超过八十个字符：" + "财务共享中心自动化对账与报销合规审查实操演示步骤说明。" * 4,
            "summary": "视频演示了财务自动化对账与报销审核。\n- 自动抓取单据\n- 规则引擎复核",
        }, ensure_ascii=False)
        self.opener.return_value = io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())
        with patch("xhs_collector.platform.secrets.get_secret", return_value=video_key) as secret:
            res = OpenAICompatibleProvider(self.config, opener=self.opener).extract_and_summarize_video(
                "视频简介", video_file, title="财务视频", author="作者", allow_queue_fallback=True,
            )
        secret.assert_called_once_with("ZHIPU_API_KEY", target="ZHIPU_API_KEY")
        self.assertEqual((res.status, res.model), ("ok", "GLM-5.3-Flash"))
        req = self.opener.call_args.args[0]
        self.assertEqual(req.full_url, "https://open.bigmodel.cn/api/paas/v4/chat/completions")
        payload = json.loads(req.data)
        self.assertEqual(payload["messages"][1]["content"][1]["type"], "video_url")
        self.assertTrue(payload["messages"][1]["content"][1]["video_url"]["url"].startswith("data:video/mp4;base64,"))


class DirectVideoProviderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.staging = Path(self.temp.name) / "staging"

    def tearDown(self):
        self.temp.cleanup()

    def test_extracts_desc_and_downloads_whitelisted_mp4(self):
        token = "vtok-" + "999"
        client = _FakeCDPClient({
            "ready": True,
            "desc": f"视频讲解简介 {token}",
            "urls": [
                "https://evil.example.com/bad.mp4",
                "https://sns-video-bd.xhscdn.com/stream/sample.mp4",
            ],
            "limited": False,
            "unavailable": False,
            "deleted": False,
        })
        requested = []

        def fake_open(request, *, timeout):
            requested.append(request.full_url)
            return _FakeHTTPResponse(b"\x00\x00\x00\x18ftypmp42" + b"A" * 128, "video/mp4")

        provider = DirectVideoProvider(
            DEFAULTS, client, staging_root=self.staging, opener=fake_open, sleep_fn=lambda _: None,
        )
        res = provider.extract_video({"note_id": "vid001", "xsec_token": token})
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.staging_dir, "vid001")
        self.assertEqual(res.video_path, "video.mp4")
        self.assertNotIn(token, res.text)
        self.assertEqual(requested, ["https://sns-video-bd.xhscdn.com/stream/sample.mp4"])
        self.assertTrue((self.staging / "vid001" / "video.mp4").is_file())


class QueueRelayEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.home = root / "private"
        self.output = root / "output"
        self.output.mkdir()
        self.env = {
            "XHS_HOME": str(self.home),
            "XHS_OUTPUT_DIR": str(self.output),
            "XHS_CAPABILITIES_IMAGE_EXTRACT": "direct_vlm",
            "XHS_CAPABILITIES_SUMMARY": "queue",
        }
        self.config = load_config(SimpleNamespace(), self.env)
        with db.database(self.config.paths.db) as conn:
            db.bind_account(conn, "default", "a" * 24)
            tok1, tok2 = "tok" + "1", "tok" + "2"
            with conn:
                db.merge_notes(
                    conn, "default",
                    [
                        {
                            "note_id": "img-note-1", "note_type": "image", "title": "财务对账流程图",
                            "collected_at": "2026-12-16", "author": "测试作者", "xsec_token": tok1,
                        },
                        {
                            "note_id": "img-note-2", "note_type": "image", "title": "税务合规清单",
                            "collected_at": "2026-12-16", "author": "测试作者", "xsec_token": tok2,
                        },
                    ],
                    "incremental", "2026-12-16T01:30:00+00:00",
                )

    def tearDown(self):
        self.temp.cleanup()

    def _invoke(self, *args, summary_provider=None, direct_image_factory=None):
        stdout = io.StringIO()
        with patch.dict(os.environ, self.env, clear=False), redirect_stdout(stdout):
            code = cli.main(
                ["--json", *args],
                summary_provider=summary_provider,
                direct_image_factory=direct_image_factory or DirectImageProvider,
            )
        return code, json.loads(stdout.getvalue())

    def test_direct_image_dispatch_enqueues_without_dd_quota_and_workbuddy_apply_cleans_staging(self):
        staging_dir_1 = self.config.paths.staging / "img-note-1"
        staging_dir_1.mkdir(parents=True, exist_ok=True)
        (staging_dir_1 / "01.png").write_bytes(_PNG_BYTES)
        staging_dir_2 = self.config.paths.staging / "img-note-2"
        staging_dir_2.mkdir(parents=True, exist_ok=True)
        (staging_dir_2 / "01.png").write_bytes(_PNG_BYTES)

        class FakeDirectImage:
            def __init__(self):
                self.calls = 0

            def extract_image(self, note):
                self.calls += 1
                return ExtractResult(
                    "ok", text="正文简介", staging_dir=note["note_id"],
                    image_paths=("01.png",), requires_vlm=True, sent=True,
                )

        fake_direct = FakeDirectImage()
        base_time = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)
        with db.database(self.config.paths.db) as conn:
            service = DispatchService(
                self.config, conn,
                direct_image_factory=lambda: fake_direct,
                sleep_fn=lambda _: None,
                now_fn=lambda: base_time,
            )
            metrics = {}
            service.run("run001", metrics)
            self.assertEqual(metrics["dd_calls"], 0)
            self.assertEqual(metrics["direct_image_calls"], 2)
            self.assertEqual(metrics["queued"], 2)
            self.assertEqual(metrics["succeeded"], 2)
            # Re-running dispatch while items are pending in queue must not re-fetch images.
            metrics2 = {}
            service.run("run002", metrics2)
            self.assertEqual(metrics2["processed"], 0)
            self.assertEqual(fake_direct.calls, 2)

        # 1. queue export returns staged image paths without leaking xsec_token
        code, exported = self._invoke("queue", "export")
        self.assertEqual(code, 0)
        self.assertEqual(exported["metrics"]["count"], 2)
        first_task = exported["metrics"]["tasks"][0]
        self.assertEqual(first_task["note_id"], "img-note-1")
        self.assertEqual(len(first_task["image_paths"]), 1)
        self.assertNotIn("tok-secret-1", json.dumps(exported, ensure_ascii=False))

        # 2. queue apply rejects <think> output and preserves staging for fallback
        bad_payload = Path(self.temp.name) / "bad.json"
        bad_payload.write_text(json.dumps({
            "items": [{
                "note_id": "img-note-1",
                "raw_text": "正文融合内容超过三十个字，用于测试质量门禁拦截思考过程。",
                "summary": "<think>让我先想想</think>概括内容",
                "ai_model": "deepseek-v4.1-flash",
            }],
        }, ensure_ascii=False), encoding="utf-8")
        code, bad_res = self._invoke("queue", "apply", "--input", str(bad_payload))
        self.assertEqual(code, 40)
        self.assertEqual(bad_res["metrics"]["failed"], 1)
        self.assertEqual(bad_res["metrics"]["reasons"]["QUALITY_GATE_FAILED"], 1)
        self.assertTrue(staging_dir_1.is_dir())

        # 3. queue apply succeeds for valid item, publishes draft & ledgers, cleans staging
        good_payload = Path(self.temp.name) / "good.json"
        good_payload.write_text(json.dumps({
            "items": [{
                "note_id": "img-note-1",
                "raw_text": "这是一篇关于财务对账流程图的完整原文提炼，包含对账核销、差异排查与自动入账三个完整环节。",
                "summary": "财务自动对账需建立核销与差异排查闭环。\n- 要点一：明确核销规则\n- 要点二：异常自动入工单",
                "ai_model": "deepseek-v4.1-flash",
                "summary_source": "workbuddy",
            }],
        }, ensure_ascii=False), encoding="utf-8")
        code, good_res = self._invoke("queue", "apply", "--input", str(good_payload))
        self.assertEqual(code, 0)
        self.assertEqual(good_res["metrics"]["succeeded"], 1)
        self.assertFalse(staging_dir_1.exists())
        self.assertTrue((self.output / "ledger.md").is_file())
        self.assertTrue((self.output / "ledger.xlsx").is_file())

        # 4. queue fallback-api skips fresh items (0 API calls) and processes stale items
        fake_llm = Mock()
        fake_llm.extract_and_summarize.return_value = MultimodalResult(
            "ok",
            raw_text="税务合规清单完整原文内容，涵盖进项发票核验、研发费用加计扣除及风险自查指标。",
            summary="企业税务合规需重点抓发票与研发加计扣除。\n- 核验进项发票三流一致\n- 定期复核高风险指标",
            model="deepseek-v4.1-flash",
            sent=True,
        )
        with db.database(self.config.paths.db) as conn:
            # 10 minutes later: not stale for 60-minute window -> 0 API calls
            fresh_metrics = {}
            QueueService(
                self.config, conn, summary_provider=fake_llm,
                now_fn=lambda: base_time + timedelta(minutes=10),
            ).fallback_api(fresh_metrics, stale_minutes=60)
            self.assertEqual(fresh_metrics["processed"], 0)
            self.assertEqual(fresh_metrics["api_calls"], 0)
            fake_llm.extract_and_summarize.assert_not_called()

            # 90 minutes later: img-note-2 is stale -> fallback API completes it
            stale_metrics = {}
            QueueService(
                self.config, conn, summary_provider=fake_llm,
                now_fn=lambda: base_time + timedelta(minutes=90),
            ).fallback_api(stale_metrics, stale_minutes=60)
            self.assertEqual(stale_metrics["processed"], 1)
            self.assertEqual(stale_metrics["succeeded"], 1)
            self.assertEqual(stale_metrics["api_calls"], 1)
            record = db.content_record(conn, "default", "img-note-2")
            self.assertEqual(record["quality_status"], "done")
            self.assertEqual(record["summary_source"], "api_fallback")
        self.assertFalse(staging_dir_2.exists())

        # 5. report exposes summary_queue counts
        code, rep = self._invoke("report")
        self.assertEqual(code, 0)
        self.assertEqual(rep["metrics"]["summary_queue"]["done"], 2)
        self.assertEqual(rep["metrics"]["summary_queue"]["pending"], 0)

    def test_direct_video_queue_export_apply_and_fallback_cleans_mp4(self):
        env = {
            **self.env,
            "XHS_CAPABILITIES_VIDEO_TRANSCRIPT": "direct_vlm",
        }
        config = load_config(SimpleNamespace(), env)
        with db.database(config.paths.db) as conn:
            with conn:
                db.merge_notes(
                    conn, "default",
                    [
                        {
                            "note_id": "vid-note-1", "note_type": "video", "title": "财务AI视频演示一",
                            "collected_at": "2026-12-16", "author": "测试作者", "xsec_token": "vt1",
                        },
                        {
                            "note_id": "vid-note-2", "note_type": "video", "title": "财务AI视频演示二",
                            "collected_at": "2026-12-16", "author": "测试作者", "xsec_token": "vt2",
                        },
                    ],
                    "incremental", "2026-12-16T01:30:00+00:00",
                )

        for nid in ("vid-note-1", "vid-note-2"):
            sdir = config.paths.staging / nid
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"Z" * 128)

        class FakeDirectVideo:
            def extract_video(self, note):
                return ExtractResult(
                    "ok", text="视频简介", staging_dir=note["note_id"],
                    video_path="video.mp4", requires_vlm=True, sent=True,
                )

        base_time = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)
        with db.database(config.paths.db) as conn:
            service = DispatchService(
                config, conn,
                direct_video_factory=lambda: FakeDirectVideo(),
                sleep_fn=lambda _: None,
                now_fn=lambda: base_time,
            )
            metrics = {}
            service.run("run-vid-1", metrics, only_ids={"vid-note-1", "vid-note-2"})
            self.assertEqual(metrics["dd_calls"], 0)
            self.assertEqual(metrics["direct_video_calls"], 2)
            self.assertEqual(metrics["queued"], 2)

            exported = QueueService(config, conn, now_fn=lambda: base_time).export_tasks()
            vid_tasks = {item["note_id"]: item for item in exported["tasks"] if item["note_type"] == "video"}
            self.assertEqual(len(vid_tasks), 2)
            self.assertTrue(vid_tasks["vid-note-1"]["video_path"].endswith("video.mp4"))
            self.assertEqual(vid_tasks["vid-note-1"]["recommended_model"], "GLM-5.3-Flash")

            # WorkBuddy applies vid-note-1 -> mp4 cleaned immediately
            apply_metrics = {}
            QueueService(config, conn, now_fn=lambda: base_time + timedelta(minutes=20)).apply_results(
                [{
                    "note_id": "vid-note-1",
                    "raw_text": "这是一段完整的财务自动化视频逐字稿与画面步骤提取：" + "首先核对发票三流一致，其次自动比对银行流水并生成凭证。" * 4,
                    "summary": "财务视频展示了发票核验与流水自动入账流程。\n- 自动三流核验\n- 银行流水匹配",
                    "ai_model": "GLM-5.3-Flash",
                    "summary_source": "workbuddy",
                }],
                apply_metrics,
            )
            self.assertEqual(apply_metrics["succeeded"], 1)
            self.assertFalse((config.paths.staging / "vid-note-1").exists())

            # Stale fallback-api handles vid-note-2 via extract_and_summarize_video -> mp4 cleaned
            fake_llm = Mock()
            fake_llm.extract_and_summarize_video.return_value = MultimodalResult(
                "ok",
                raw_text="这是一段通过 GLM 多模态兜底提取的完整视频逐字稿：" + "系统自动识别表格字段并完成总账与明细账核对。" * 4,
                summary="GLM 兜底成功提炼财务对账演示要点。\n- 识别表格字段\n- 总账明细账自动核对",
                model="GLM-5.3-Flash",
                sent=True,
            )
            fb_metrics = {}
            QueueService(
                config, conn, summary_provider=fake_llm,
                now_fn=lambda: base_time + timedelta(minutes=90),
            ).fallback_api(fb_metrics, stale_minutes=60)
            self.assertEqual(fb_metrics["succeeded"], 1)
            self.assertEqual(fb_metrics["api_calls"], 1)
            rec = db.content_record(conn, "default", "vid-note-2")
            self.assertEqual(rec["quality_status"], "done")
            self.assertEqual(rec["summary_source"], "api_fallback")
            self.assertFalse((config.paths.staging / "vid-note-2").exists())

    def test_v031_js_guards_video_ranking_lease_retry_cap_and_oversized_skip(self):
        from xhs_collector.providers.direct_image import _extract_script
        from xhs_collector.providers.direct_video import _extract_video_script

        img_js = _extract_script("note123")
        vid_js = _extract_video_script("note123")
        self.assertIn("location.pathname.includes('/explore/' + noteId)", img_js)
        self.assertIn("location.pathname.includes('/explore/' + noteId)", vid_js)
        self.assertIn("document.readyState === 'loading'", img_js)
        self.assertNotIn("|已失效/", img_js)
        self.assertNotIn("|违规/", vid_js)

        # 1. 视频优先选择 h264 480p-720p，超 60MB 返回 needs_review(VIDEO_TOO_LARGE)
        client = _FakeCDPClient({
            "ready": True,
            "desc": "视频简介",
            "urls": [
                "https://sns-video-bd.xhscdn.com/1080p.mp4",
                "https://sns-video-bd.xhscdn.com/720p.mp4",
            ],
            "streams": [
                {"url": "https://sns-video-bd.xhscdn.com/1080p.mp4", "codec": "h264", "width": 1080, "height": 1920, "size": 25000000},
                {"url": "https://sns-video-bd.xhscdn.com/720p.mp4", "codec": "h264", "width": 720, "height": 1280, "size": 9000000},
            ],
            "limited": False,
            "unavailable": False,
            "deleted": False,
        })
        requested = []

        def pick_720p(req, *, timeout):
            requested.append(req.full_url)
            return _FakeHTTPResponse(b"\x00\x00\x00\x18ftypmp42" + b"A" * 64, "video/mp4")

        vid_prov = DirectVideoProvider(
            DEFAULTS, client, staging_root=self.config.paths.staging, opener=pick_720p, sleep_fn=lambda _: None,
        )
        ok_vid = vid_prov.extract_video({"note_id": "vid720p", "xsec_token": ""})
        self.assertEqual(ok_vid.status, "ok")
        self.assertEqual(requested, ["https://sns-video-bd.xhscdn.com/720p.mp4"])

        oversized_prov = DirectVideoProvider(
            DEFAULTS,
            _FakeCDPClient({
                "ready": True,
                "desc": "大视频",
                "urls": ["https://sns-video-bd.xhscdn.com/huge.mp4"],
                "limited": False,
                "unavailable": False,
                "deleted": False,
            }),
            staging_root=self.config.paths.staging,
            opener=lambda req, *, timeout: _FakeHTTPResponse(b"X" * 128, "video/mp4"),
            sleep_fn=lambda _: None,
            max_video_bytes=64,
        )
        too_big = oversized_prov.extract_video({"note_id": "vidhuge", "xsec_token": ""})
        self.assertEqual((too_big.status, too_big.reason), ("needs_review", "VIDEO_TOO_LARGE"))
        self.assertFalse((self.config.paths.staging / "vidhuge").exists())

        # 2. OpenAI 多模态前置体积校验与 0 字节报错
        empty_vid = Path(self.temp.name) / "empty.mp4"
        empty_vid.write_bytes(b"")
        llm_cfg = deepcopy(DEFAULTS)
        llm_cfg["capabilities"]["summary"] = "openai_compat"
        llm_cfg["llm"].update(base_url="https://api.example.invalid/v1", model="GLM-5.3-Flash")
        with patch("xhs_collector.platform.secrets.get_secret", return_value="k" * 20):
            empty_res = OpenAICompatibleProvider(llm_cfg).extract_and_summarize_video("简介", empty_vid)
        self.assertEqual(empty_res.reason, "MULTIMODAL_INPUT_EMPTY")

        # 3. 队列租约、已完成跳过、缺失媒体禁止降级与 3 次失败封顶
        base_time = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with db.database(self.config.paths.db) as conn:
            with conn:
                db.merge_notes(
                    conn, "default",
                    [{
                        "note_id": "img-lease-1", "note_type": "image", "title": "租约测试",
                        "collected_at": "2026-12-18", "author": "作者", "xsec_token": "t",
                    }],
                    "incremental", "2026-12-18T01:30:00+00:00",
                )
                sdir = self.config.paths.staging / "img-lease-1"
                sdir.mkdir(parents=True, exist_ok=True)
                (sdir / "01.png").write_bytes(_PNG_BYTES)
                db.enqueue_summary_task(
                    conn, "default", "img-lease-1", "image",
                    raw_text="简介", raw_source="direct_vlm",
                    staging_dir="img-lease-1", image_paths=["01.png"],
                    now=base_time.isoformat(timespec="seconds"),
                )
            qs = QueueService(self.config, conn, now_fn=lambda: base_time)
            claimed = qs.export_tasks(claim=True)
            self.assertEqual(claimed["count"], 1)
            self.assertEqual(claimed["tasks"][0]["status"], "processing")

            # 未过租约期，fallback_api 不抢跑
            fb_m1 = {}
            QueueService(
                self.config, conn, summary_provider=Mock(),
                now_fn=lambda: base_time + timedelta(minutes=10),
            ).fallback_api(fb_m1, stale_minutes=60)
            self.assertEqual(fb_m1["processed"], 0)

            # apply 完成后，重复提交坏数据不得把 done 回退为 failed
            qs.apply_results(
                [{
                    "note_id": "img-lease-1",
                    "raw_text": "这是一篇关于财务对账流程图的完整原文提炼，包含对账核销、差异排查与自动入账三个完整环节。",
                    "summary": "财务自动对账需建立核销与差异排查闭环。\n- 要点一：明确核销规则\n- 要点二：异常自动入工单",
                }],
                {},
            )
            dup_m = {}
            qs.apply_results([{"note_id": "img-lease-1", "summary": ""}], dup_m)
            self.assertEqual(dup_m["skipped"], 1)
            self.assertEqual(db.summary_queue_item(conn, "default", "img-lease-1")["status"], "done")

            # 缺失暂存图片时，fallback_api 报 STAGING_MEDIA_MISSING 且失败 3 次后退出自动重试
            with conn:
                db.merge_notes(
                    conn, "default",
                    [{
                        "note_id": "img-miss-1", "note_type": "image", "title": "缺图测试",
                        "collected_at": "2026-12-18", "author": "作者", "xsec_token": "t",
                    }],
                    "incremental", "2026-12-18T01:30:00+00:00",
                )
                db.enqueue_summary_task(
                    conn, "default", "img-miss-1", "image",
                    raw_text="仅简介", raw_source="direct_vlm",
                    staging_dir="img-miss-1", image_paths=["01.png"],
                    now=base_time.isoformat(timespec="seconds"),
                )
            for step in range(3):
                m_miss = {}
                with self.assertRaises(Exception):
                    QueueService(
                        self.config, conn, summary_provider=Mock(),
                        now_fn=lambda: base_time + timedelta(minutes=90 + step),
                    ).fallback_api(m_miss, stale_minutes=60, include_failed=True, max_attempts=3)
                self.assertEqual(m_miss["reasons"]["STAGING_MEDIA_MISSING"], 1)
            self.assertEqual(db.content_record(conn, "default", "img-miss-1")["quality_status"], "needs_review")
            self.assertEqual(QueueService(self.config, conn).export_tasks(include_failed=True)["count"], 0)
