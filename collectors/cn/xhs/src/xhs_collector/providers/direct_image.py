"""Read Xiaohongshu image note details and download carousel images via the existing browser session."""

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

from ..core.quality_gate import NOTE_ID, SITE, note_url, without_private_value
from ..platform.cdp import CDPError
from ..platform.favorites import _ORIGINS
from ..platform.secrets import redact
from .base import ExtractResult

_ALLOWED_IMAGE_SUFFIXES = ("xhscdn.com", "xiaohongshu.com", "rednote.com")
_MAX_IMAGE_BYTES = 12 * 1024 * 1024
_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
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


def _allowed_image_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_IMAGE_SUFFIXES)


def _normalize_image_url(url: str) -> str:
    cleaned = (url or "").strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    elif cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[len("http://"):]
    return cleaned


def _extension_for(content_type: str, data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return _EXT_BY_MIME.get(mime, ".jpg")


def _extract_script(note_id: str) -> str:
    allowed = json.dumps(sorted(_ORIGINS))
    target_id = json.dumps(note_id)
    return f"""(() => {{
  if (!{allowed}.includes(location.origin)) return null;
  if (document.readyState === 'loading') return null;
  const noteId = {target_id};
  if (!location.pathname.includes('/explore/' + noteId)) return null;

  let desc = '';
  const urls = [];
  const seen = new Set();
  const pushUrl = (value) => {{
    if (typeof value !== 'string') return;
    const trimmed = value.trim();
    if (!trimmed || seen.has(trimmed)) return;
    seen.add(trimmed);
    urls.push(trimmed);
  }};

  const state = window.__INITIAL_STATE__;
  const detailMap = state && state.note && state.note.noteDetailMap;
  const entry = detailMap && (detailMap[noteId] || detailMap[noteId.toLowerCase()]);
  const noteObj = entry && (entry.note || entry);
  if (noteObj && typeof noteObj === 'object') {{
    if (typeof noteObj.desc === 'string') desc = noteObj.desc.trim();
    const list = Array.isArray(noteObj.imageList) ? noteObj.imageList : [];
    for (const item of list) {{
      if (!item || typeof item !== 'object') continue;
      let chosen = '';
      if (Array.isArray(item.infoList)) {{
        const dft = item.infoList.find(info => info && info.imageScene === 'WB_DFT' && info.url);
        const prv = item.infoList.find(info => info && info.url);
        chosen = (dft && dft.url) || (prv && prv.url) || '';
      }}
      pushUrl(chosen || item.urlDefault || item.urlPre || item.url || '');
    }}
  }}

  if (!desc) {{
    const descNode = document.querySelector('#detail-desc, .note-content .desc, .note-text');
    if (descNode && descNode.innerText) desc = descNode.innerText.trim();
  }}
  if (!urls.length) {{
    const imgs = document.querySelectorAll('.swiper-slide img, .note-slider img, .media-container img');
    for (const img of imgs) {{
      const src = img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '';
      if (src && !/avatar|icon|logo/i.test(src)) pushUrl(src);
    }}
  }}

  const hasMediaOrDesc = Boolean(
    desc || urls.length || document.querySelector('#detail-desc, .note-content .desc, .note-text, .swiper-slide img, .note-slider img')
  );
  const bodyText = (document.body && document.body.innerText || '').slice(0, 4000);
  const limited = !hasMediaOrDesc
    && /操作频繁|请求频繁|验证码|安全验证|请先登录|扫码登录|访问受限/.test(bodyText);
  const noEntry = !(noteObj && typeof noteObj === 'object') && !hasMediaOrDesc;
  const deleted = noEntry && /笔记已被删除|该笔记已删除|内容已删除|该笔记已失效|笔记已失效/.test(bodyText);
  const unavailable = deleted || (noEntry && /当前笔记暂时无法浏览|笔记不存在|内容不可见|内容涉嫌违规|该笔记涉嫌违规/.test(bodyText));

  const ready = Boolean(desc || urls.length || unavailable || limited);
  return {{
    ready,
    desc,
    urls,
    limited,
    unavailable,
    deleted,
  }};
}})()"""


class DirectImageProvider:
    def __init__(self, config, client, origin=SITE, *, staging_root, opener=None,
                 sleep_fn=time.sleep, timeout=20, max_poll=15, max_images=18):
        self.config = config
        self.client = client
        self.origin = origin if origin in _ORIGINS else SITE
        self.staging_root = Path(staging_root)
        self.open = _open if opener is None else opener
        self.sleep = sleep_fn
        self.timeout = timeout
        self.max_poll = max_poll
        self.max_images = max_images

    def _evaluate(self, expression: str):
        result = self.client.command("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        })
        if result.get("exceptionDetails"):
            raise CDPError("direct image evaluation failed")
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

    def _download_images(self, note_id: str, urls: list) -> list[str]:
        valid_urls = []
        seen = set()
        for raw in urls:
            normalized = _normalize_image_url(raw)
            if not _allowed_image_url(normalized) or normalized in seen:
                continue
            seen.add(normalized)
            valid_urls.append(normalized)
            if len(valid_urls) >= self.max_images:
                break
        if not valid_urls:
            return []

        target_dir = self._staging_dir(note_id)
        saved = []
        referer = f"{self.origin}/"
        for index, url in enumerate(valid_urls, start=1):
            request = Request(url, headers={"User-Agent": _USER_AGENT, "Referer": referer}, method="GET")
            try:
                with self.open(request, timeout=self.timeout) as response:
                    headers = getattr(response, "headers", None)
                    content_type = headers.get("Content-Type", "") if headers else ""
                    if content_type and not content_type.lower().startswith("image/"):
                        continue
                    data = response.read(_MAX_IMAGE_BYTES + 1)
            except (HTTPError, URLError, TimeoutError, socket.timeout, OSError, http.client.HTTPException):
                continue
            if not data or len(data) > _MAX_IMAGE_BYTES:
                continue
            ext = _extension_for(content_type, data)
            filename = f"{index:02d}{ext}"
            destination = target_dir / filename
            fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(target_dir))
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                os.replace(tmp_name, destination)
            except OSError:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                continue
            saved.append(filename)
        return saved

    def extract_image(self, note) -> ExtractResult:
        note_id = note["note_id"]
        if not NOTE_ID.fullmatch(note_id or ""):
            return ExtractResult("needs_review", reason="DIRECT_IMAGE_EMPTY", empty_like=True, sent=False)
        token = note["xsec_token"] if "xsec_token" in note.keys() else ""
        url = self._note_page_url(note_id, token)
        try:
            nav = self.client.command("Page.navigate", {"url": url})
            if nav.get("errorText"):
                return ExtractResult("page_transient", reason="DIRECT_PAGE_TRANSIENT", sent=False)
            script = _extract_script(note_id)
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
        try:
            saved = self._download_images(note_id, urls)
        except (ValueError, OSError):
            saved = []

        if not desc and not saved:
            return ExtractResult("needs_review", reason="DIRECT_IMAGE_EMPTY", empty_like=True, sent=True)
        return ExtractResult(
            "ok",
            text=desc,
            staging_dir=note_id if saved else "",
            image_paths=tuple(saved),
            requires_vlm=bool(saved),
            sent=True,
        )
