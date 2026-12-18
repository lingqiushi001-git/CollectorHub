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
_MAX_VIDEO_BYTES = 60 * 1024 * 1024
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
  if (document.readyState === 'loading') return null;
  const noteId = {target_id};
  if (!location.pathname.includes('/explore/' + noteId)) return null;

  let desc = '';
  const urls = [];
  const streams = [];
  const seen = new Set();
  const pushUrl = (value, meta) => {{
    if (typeof value !== 'string') return;
    const trimmed = value.trim();
    if (!trimmed || trimmed.startsWith('blob:') || seen.has(trimmed)) return;
    seen.add(trimmed);
    urls.push(trimmed);
    if (meta) {{
      streams.push({{
        url: trimmed,
        codec: meta.codec || '',
        width: Number(meta.width) || 0,
        height: Number(meta.height) || 0,
        size: Number(meta.size) || 0,
        bitrate: Number(meta.bitrate) || 0,
      }});
    }}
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
          const meta = {{
            codec,
            width: item.width || 0,
            height: item.height || 0,
            size: item.size || 0,
            bitrate: item.avgBitrate || item.videoBitrate || 0,
          }};
          pushUrl(item.masterUrl || '', meta);
          if (Array.isArray(item.backupUrls)) {{
            for (const backup of item.backupUrls) pushUrl(backup, meta);
          }}
        }}
      }}
    }}
    const consumer = video && video.consumer;
    if (consumer && typeof consumer.originVideoKey === 'string' && consumer.originVideoKey) {{
      pushUrl('https://sns-video-bd.xhscdn.com/' + consumer.originVideoKey.replace(/^\\/+/, ''), {{codec: 'origin'}});
    }}
  }}

  if (!desc) {{
    const descNode = document.querySelector('#detail-desc, .note-content .desc, .note-text');
    if (descNode && descNode.innerText) desc = descNode.innerText.trim();
  }}
  if (!urls.length) {{
    for (const node of document.querySelectorAll('video, video source')) {{
      const src = node.currentSrc || node.getAttribute('src') || '';
      pushUrl(src, {{codec: 'dom'}});
    }}
  }}

  const hasMedia = Boolean(urls.length || document.querySelector('video, #detail-desc, .note-text'));
  const bodyText = (document.body && document.body.innerText || '').slice(0, 4000);
  const limited = !hasMedia
    && /操作频繁|请求频繁|验证码|安全验证|请先登录|扫码登录|访问受限/.test(bodyText);
  const noEntry = !(noteObj && typeof noteObj === 'object') && !hasMedia;
  const deleted = noEntry && /笔记已被删除|该笔记已删除|内容已删除|该笔记已失效|笔记已失效/.test(bodyText);
  const unavailable = deleted || (noEntry && /当前笔记暂时无法浏览|笔记不存在|内容不可见|内容涉嫌违规|该笔记涉嫌违规/.test(bodyText));

  const ready = Boolean(urls.length || unavailable || limited);
  return {{
    ready,
    desc,
    urls,
    streams,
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

    @staticmethod
    def _rank_video_candidates(urls: list, streams: list, max_video_bytes: int) -> list:
        if not isinstance(streams, list) or not streams:
            return list(urls)
        ranked = []
        for idx, item in enumerate(streams):
            if not isinstance(item, dict):
                continue
            raw_url = item.get("url")
            if not isinstance(raw_url, str) or not raw_url.strip():
                continue
            codec = str(item.get("codec") or "").lower()
            try:
                width = int(item.get("width") or 0)
                height = int(item.get("height") or 0)
                size = int(item.get("size") or 0)
                bitrate = int(item.get("bitrate") or 0)
            except (TypeError, ValueError):
                width = height = size = bitrate = 0
            short_side = min(width, height) if (width > 0 and height > 0) else max(width, height)
            if 480 <= short_side <= 720:
                res_tier = 0
            elif 360 <= short_side < 480:
                res_tier = 1
            elif short_side == 0:
                res_tier = 2
            elif short_side > 720:
                res_tier = 3
            else:
                res_tier = 4
            codec_tier = 0 if codec == "h264" else (1 if codec in ("h265", "av1") else 2)
            over_cap = 1 if (size > 0 and size > max_video_bytes) else 0
            size_rank = size if size > 0 else (bitrate if bitrate > 0 else 10 ** 12)
            ranked.append(((over_cap, res_tier, codec_tier, size_rank, idx), raw_url))
        if not ranked:
            return list(urls)
        ranked.sort(key=lambda pair: pair[0])
        ordered = [url for _, url in ranked]
        seen = set(ordered)
        for raw_url in urls:
            if isinstance(raw_url, str) and raw_url not in seen:
                ordered.append(raw_url)
                seen.add(raw_url)
        return ordered

    def _download_video(self, note_id: str, urls: list, streams=None) -> tuple:
        candidates = []
        seen = set()
        for raw in self._rank_video_candidates(urls, streams or [], self.max_video_bytes):
            normalized = _normalize_media_url(raw)
            if not _allowed_video_url(normalized) or normalized in seen:
                continue
            seen.add(normalized)
            candidates.append(normalized)
        if not candidates:
            return "", False

        target_dir = self._staging_dir(note_id)
        referer = f"{self.origin}/"
        saw_oversized = False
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
                    content_length_raw = headers.get("Content-Length", "") if headers else ""
                    try:
                        if content_length_raw and int(content_length_raw) > self.max_video_bytes:
                            saw_oversized = True
                            continue
                    except ValueError:
                        pass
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
                                    saw_oversized = True
                                    break
                                stream.write(chunk)
                            stream.flush()
                        if oversized or written == 0:
                            os.unlink(tmp_name)
                            continue
                        os.replace(tmp_name, destination)
                        return filename, False
                    except Exception:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                        raise
            except (HTTPError, URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException):
                continue
        if target_dir.exists() and not any(target_dir.iterdir()):
            try:
                target_dir.rmdir()
            except OSError:
                pass
        return "", saw_oversized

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

        if not isinstance(state, dict) or not state.get("ready"):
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
        streams = state.get("streams") if isinstance(state.get("streams"), list) else []
        try:
            saved_video, saw_oversized = self._download_video(note_id, urls, streams=streams)
        except (ValueError, OSError):
            saved_video, saw_oversized = "", False

        if not saved_video:
            if saw_oversized:
                return ExtractResult("needs_review", reason="VIDEO_TOO_LARGE", empty_like=False, sent=True)
            return ExtractResult("needs_review", reason="DIRECT_VIDEO_EMPTY", empty_like=True, sent=True)
        return ExtractResult(
            "ok",
            text=desc,
            staging_dir=note_id,
            video_path=saved_video,
            requires_vlm=True,
            sent=True,
        )
