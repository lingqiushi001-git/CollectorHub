"""Read Xiaohongshu video note details and download MP4 stream via the existing browser session."""

import http.client
import json
import os
import socket
import ssl
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from ..core.quality_gate import NOTE_ID, SITE, without_private_value
from ..platform.cdp import CDPError
from ..platform.favorites import _ORIGINS
from ..platform.secrets import redact
from .base import ExtractResult

_ALLOWED_VIDEO_SUFFIXES = ("xhscdn.com", "xiaohongshu.com", "rednote.com")
_MAX_VIDEO_BYTES = 120 * 1024 * 1024
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open(request, *, timeout):
    return build_opener(_NoRedirect(), HTTPSHandler(context=ssl.create_default_context())).open(
        request, timeout=timeout,
    )


def _normalize_media_url(url: str) -> str:
    cleaned = (url or "").strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[len("http://"):]
    return cleaned


def _allowed_video_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = _normalize_media_url(url)
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_VIDEO_SUFFIXES)


def _extract_video_script(note_id: str) -> str:
    allowed = json.dumps(sorted(_ORIGINS))
    target_id = json.dumps(note_id)
    return f"""(() => {{
  if (!{allowed}.includes(location.origin)) return null;
  const noteId = {target_id};
  const bodyText = (document.body && document.body.innerText || '').slice(0, 4000);
  const limited = /操作频繁|请求频繁|验证码|安全验证|请先登录|扫码登录|访问受限/.test(bodyText)
    && !document.querySelector('video, #detail-desc, .note-text');
  const deleted = /笔记已被删除|该笔记已删除|内容已删除|已失效/.test(bodyText);
  const unavailable = deleted || /当前笔记暂时无法浏览|笔记不存在|内容不可见|违规/.test(bodyText);

  let desc = '';
  const urls = [];
  const seen = new Set();
  const pushUrl = (value) => {{
    if (typeof value !== 'string') return;
    const trimmed = value.trim();
    if (!trimmed || trimmed.startsWith('blob:') || seen.has(trimmed)) return;
    seen.add(trimmed);
    urls.push(trimmed);
  }};

  const state = window.__INITIAL_STATE__;
  const detailMap = state && state.note && state.note.noteDetailMap;
  const entry = detailMap && (detailMap[noteId] || detailMap[noteId.toLowerCase()]);
  const noteObj = entry && (entry.note || entry);
  if (noteObj && typeof noteObj === 'object') {{
    if (typeof noteObj.desc === 'string') desc = noteObj.desc.trim();
    const video = noteObj.video;
    const stream = video && video.media && video.media.stream;
    if (stream && typeof stream === 'object') {{
      for (const codec of ['h264', 'h265', 'av1']) {{
        const list = Array.isArray(stream[codec]) ? stream[codec] : [];
        for (const item of list) {{
          if (!item || typeof item !== 'object') continue;
          pushUrl(item.masterUrl || '');
          if (Array.isArray(item.backupUrls)) {{
            for (const backup of item.backupUrls) pushUrl(backup);
          }}
        }}
      }}
    }}
    const consumer = video && video.consumer;
    if (consumer && typeof consumer.originVideoKey === 'string' && consumer.originVideoKey) {{
      pushUrl('https://sns-video-bd.xhscdn.com/' + consumer.originVideoKey.replace(/^\\/+/, ''));
    }}
  }}

  if (!desc) {{
    const descNode = document.querySelector('#detail-desc, .note-content .desc, .note-text');
    if (descNode && descNode.innerText) desc = descNode.innerText.trim();
  }}
  if (!urls.length) {{
    for (const node of document.querySelectorAll('video, video source')) {{
      const src = node.currentSrc || node.getAttribute('src') || '';
      pushUrl(src);
    }}
  }}

  const ready = Boolean(urls.length || unavailable || limited);
  return {{
    ready,
    desc,
    urls,
    limited,
    unavailable,
    deleted,
  }};
}})()"""


class DirectVideoProvider:
    def __init__(self, config, client, origin=SITE, *, staging_root, opener=None,
                 sleep_fn=time.sleep, timeout=60, max_poll=15, max_video_bytes=_MAX_VIDEO_BYTES):
        self.config = config
        self.client = client
        self.origin = origin if origin in _ORIGINS else SITE
        self.staging_root = Path(staging_root)
        self.open = _open if opener is None else opener
        self.sleep = sleep_fn
        self.timeout = timeout
        self.max_poll = max_poll
        self.max_video_bytes = max_video_bytes

    def _evaluate(self, expression: str):
        result = self.client.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        })
        if result.get("exceptionDetails"):
            raise CDPError("direct video evaluation failed")
        return result.get("result", {}).get("value")

    def _note_page_url(self, note_id: str, token: str) -> str:
        base = f"{self.origin}/explore/{note_id}"
        if token:
            query = urlencode({"xsec_token": token, "xsec_source": "pc_collect"})
            return f"{base}?{query}"
        return base

    def _staging_dir(self, note_id: str) -> Path:
        if not NOTE_ID.fullmatch(note_id or ""):
            raise ValueError("invalid note ID")
        self.staging_root.mkdir(parents=True, exist_ok=True)
        base = self.staging_root.resolve()
        target = self.staging_root / note_id
        if target.is_symlink():
            raise ValueError("unsafe staging directory")
        target.mkdir(parents=True, exist_ok=True)
        resolved = target.resolve()
        if not resolved.is_relative_to(base) or resolved == base:
            raise ValueError("staging directory outside root")
        return resolved

    def _download_video(self, note_id: str, urls: list) -> str:
        candidates = []
        seen = set()
        for raw in urls:
            normalized = _normalize_media_url(raw)
            if not _allowed_video_url(normalized) or normalized in seen:
                continue
            seen.add(normalized)
            candidates.append(normalized)
        if not candidates:
            return ""

        target_dir = self._staging_dir(note_id)
        referer = f"{self.origin}/"
        for url in candidates:
            request = Request(url, headers={"User-Agent": _USER_AGENT, "Referer": referer}, method="GET")
            try:
                with self.open(request, timeout=self.timeout) as response:
                    headers = getattr(response, "headers", None)
                    content_type = (headers.get("Content-Type", "") if headers else "").lower()
                    if content_type and not (
                        content_type.startswith("video/") or "octet-stream" in content_type
                    ):
                        continue
                    filename = "video.mp4"
                    destination = target_dir / filename
                    fd, tmp_name = tempfile.mkstemp(prefix=".video.", suffix=".tmp", dir=str(target_dir))
                    written = 0
                    oversized = False
                    try:
                        with os.fdopen(fd, "wb") as stream:
                            while True:
                                chunk = response.read(65536)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > self.max_video_bytes:
                                    oversized = True
                                    break
                                stream.write(chunk)
                            stream.flush()
                        if oversized or written == 0:
                            os.unlink(tmp_name)
                            continue
                        os.replace(tmp_name, destination)
                        return filename
                    except OSError:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        continue
            except (HTTPError, URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException):
                continue
        return ""

    def extract_video(self, note) -> ExtractResult:
        note_id = note["note_id"]
        if not NOTE_ID.fullmatch(note_id or ""):
            return ExtractResult("needs_review", reason="DIRECT_VIDEO_EMPTY", empty_like=True, sent=False)
        token = note["xsec_token"] if "xsec_token" in note.keys() else ""
        url = self._note_page_url(note_id, token)
        try:
            nav = self.client.command("Page.navigate", {"url": url})
            if nav.get("errorText"):
                return ExtractResult("page_transient", reason="DIRECT_PAGE_TRANSIENT", sent=False)
            script = _extract_video_script(note_id)
            state = None
            for _ in range(self.max_poll):
                state = self._evaluate(script)
                if isinstance(state, dict) and state.get("ready"):
                    break
                self.sleep(0.5)
        except CDPError:
            return ExtractResult("page_transient", reason="cdp_interrupted", sent=False)

        if not isinstance(state, dict):
            return ExtractResult("page_transient", reason="DIRECT_PAGE_TRANSIENT", sent=True)
        if state.get("limited"):
            return ExtractResult("channel_rate_limited", reason="DIRECT_RATE_LIMITED", sent=True)
        if state.get("unavailable"):
            return ExtractResult(
                "confirmed_unavailable",
                reason="NOTE_UNAVAILABLE",
                evidence="deleted" if state.get("deleted") else "unavailable",
                permanent=bool(state.get("deleted")),
                sent=True,
            )

        desc = redact(without_private_value(state.get("desc") or "", token)).strip()
        urls = state.get("urls") if isinstance(state.get("urls"), list) else []
        try:
            saved_video = self._download_video(note_id, urls)
        except (ValueError, OSError):
            saved_video = ""

        if not saved_video:
            return ExtractResult("needs_review", reason="DIRECT_VIDEO_EMPTY", empty_like=True, sent=True)
        return ExtractResult(
            "ok",
            text=desc,
            staging_dir=note_id,
            video_path=saved_video,
            requires_vlm=True,
            sent=True,
        )
