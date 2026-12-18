"""交付物内容资产索引器（Content Catalog Plane）。

扫描本节点负责的 `01-采集产物/<平台>/` 目录，提取 Markdown 元数据、原文链接、总结稿、
逐字稿与本地媒体相对路径，输出单机独占分片 `catalog/shards/<node>/<platform>.jsonl`。
严禁写入本机绝对路径，全部使用相对于 `deliverable_root` 的正斜杠相对路径。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import CollectorSpec, HubConfig
from .runtime import atomic_write_json, atomic_write_text
from .yaml_lite import loads_yaml_or_json

_LEDGER_SKIP_NAMES = {
    "公众号收藏记录.md",
    "小红书收藏记录.md",
    "知乎收藏记录.md",
    "ledger.md",
    "readme.md",
}

_URL_RE = re.compile(r"https?://[^\s)\"'>]+")
_MD_LINK_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_VALID_SHARD_RE = re.compile(r"^[a-z0-9_]+\.jsonl$")


def _parse_collected_ts(ts: Any) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text
    fm_raw = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    try:
        parsed = loads_yaml_or_json(fm_raw, expand_env=False)
        return (parsed if isinstance(parsed, dict) else {}), body
    except Exception:
        return {}, body


def _infer_media_type(spec: CollectorSpec, rel_path: str, fm: Dict[str, Any]) -> str:
    declared = str(fm.get("media_type") or "").strip().lower()
    if declared in ("article", "image_post", "short_video", "long_video", "qa", "tweet", "other"):
        return declared
    if spec.id == "wechat":
        return "article"
    if spec.id == "zhihu":
        if "视频" in rel_path:
            return "short_video"
        return "qa"
    if spec.id == "xhs":
        if "视频" in rel_path or "逐字稿" in rel_path:
            return "short_video"
        return "image_post"
    if spec.id == "youtube":
        return "long_video"
    if spec.id in ("douyin", "channels", "tiktok"):
        return "short_video"
    if spec.id == "x":
        return "tweet"
    if spec.id == "quora":
        return "qa"
    if spec.id == "instagram":
        return "image_post"
    return "other"


def _extract_title(fm: Dict[str, Any], body: str, fallback_stem: str) -> str:
    if fm.get("title"):
        return str(fm["title"]).strip()
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return fallback_stem


def _extract_local_media(
    body: str, md_path: Path, deliverable_root: Path
) -> List[str]:
    media_paths: List[str] = []
    seen = set()
    root_resolved = deliverable_root.resolve()
    for raw_target in _MD_LINK_RE.findall(body):
        raw = raw_target.strip()
        if raw.startswith("<") and ">" in raw:
            target = raw[1:raw.index(">")].strip()
        else:
            target = raw.split()[0] if raw else ""
            if len(target) >= 2 and target[0] == target[-1] and target[0] in ('"', "'"):
                target = target[1:-1]
        if not target or target.startswith(("http://", "https://", "data:")):
            continue
        try:
            candidate = (md_path.parent / target).resolve()
            rel = candidate.relative_to(root_resolved).as_posix()
        except (OSError, ValueError):
            continue
        if not candidate.is_file():
            continue
        if rel not in seen:
            seen.add(rel)
            media_paths.append(rel)
    return media_paths


def _coerce_explicit_bool(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


def _has_nonempty_section(body: str, headings: Tuple[str, ...]) -> bool:
    lines = body.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() in headings:
            for sub in lines[idx + 1 :]:
                s = sub.strip()
                if s.startswith("## "):
                    break
                if s:
                    return True
    return False


def build_catalog_item(
    spec: CollectorSpec, md_path: Path, deliverable_root: Path
) -> Dict[str, Any]:
    rel_md = md_path.resolve().relative_to(deliverable_root.resolve()).as_posix()
    raw_text = md_path.read_text(encoding="utf-8", errors="replace")
    fm, body = _parse_frontmatter(raw_text)

    title = _extract_title(fm, body, md_path.stem)
    author = str(fm.get("author") or fm.get("account") or "").strip()
    explicit_url = fm.get("source_url") or fm.get("url") or fm.get("link")
    if explicit_url:
        source_url: Optional[str] = str(explicit_url).strip()
        uid_seed = source_url
    else:
        match = _URL_RE.search(body[:2000])
        source_url = match.group(0) if match else None
        # 正文抓到的 URL 可能是通用主页/图床，仅用相对路径作 uid 种子防止跨文章静默覆盖
        uid_seed = rel_md

    uid = str(fm.get("uid") or "").strip()
    if not uid:
        digest = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:16]
        uid = f"{spec.id}:{digest}"

    stat = md_path.stat()
    mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    collected_at = str(fm.get("collected_at") or fm.get("archived_at") or mtime_iso)
    published_at = fm.get("published_at") or fm.get("date")
    published_at = str(published_at).strip() if published_at else None

    tags_raw = fm.get("tags") or fm.get("collections") or []
    tags = [str(t) for t in tags_raw] if isinstance(tags_raw, list) else []

    explicit_transcript = _coerce_explicit_bool(fm.get("has_transcript"))
    has_transcript = (
        explicit_transcript
        if explicit_transcript is not None
        else (("逐字稿" in rel_md) or _has_nonempty_section(body, ("## 逐字稿", "## 视频逐字稿")))
    )
    explicit_summary = _coerce_explicit_bool(fm.get("has_summary"))
    has_summary = (
        explicit_summary
        if explicit_summary is not None
        else _has_nonempty_section(body, ("## 核心总结", "## 总结", "## 摘要"))
    )
    media_paths = _extract_local_media(body, md_path, deliverable_root)
    cover = media_paths[0] if media_paths else None
    word_count = len(re.sub(r"\s+", "", body))
    if "has_fulltext" in fm:
        explicit_fulltext = _coerce_explicit_bool(fm.get("has_fulltext"))
    elif "full_text" in fm:
        explicit_fulltext = _coerce_explicit_bool(fm.get("full_text"))
    else:
        explicit_fulltext = None
    has_fulltext = explicit_fulltext if explicit_fulltext is not None else (word_count >= 120)

    return {
        "schema_version": "catalog-item/v1",
        "uid": uid,
        "platform": spec.id,
        "region": spec.region,
        "title": title,
        "author": author,
        "source_url": source_url,
        "media_type": _infer_media_type(spec, rel_md, fm),
        "published_at": published_at,
        "collected_at": collected_at,
        "tags": tags,
        "assets": {
            "markdown": rel_md,
            "summary": rel_md if has_summary else None,
            "transcript": rel_md if has_transcript else None,
            "cover": cover,
            "media": media_paths,
        },
        "completeness": {
            "has_fulltext": has_fulltext,
            "has_transcript": has_transcript,
            "has_summary": has_summary,
            "word_count": word_count,
            "duration_sec": fm.get("duration_sec") if isinstance(fm.get("duration_sec"), int) else None,
        },
    }


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def _iter_safe_markdown_files(platform_dir: Path) -> List[Path]:
    """安全遍历平台交付目录下的 Markdown 文件，显式跳过隐藏目录与目录链接/junction。"""
    collected: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(platform_dir, followlinks=False):
        root = Path(dirpath)
        safe_dirs: List[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            if _is_link_or_junction(root / dname):
                continue
            safe_dirs.append(dname)
        dirnames[:] = safe_dirs

        for fname in filenames:
            if fname.startswith("."):
                continue
            if not fname.lower().endswith(".md"):
                continue
            if fname.lower() in _LEDGER_SKIP_NAMES or fname in _LEDGER_SKIP_NAMES:
                continue
            collected.append(root / fname)
    return sorted(collected)


def scan_platform_catalog(cfg: HubConfig, spec: CollectorSpec) -> Dict[str, Any]:
    """扫描单个平台的交付物目录并原子写出本节点分片 JSONL 及完整性清单。"""
    if cfg.deliverable_root is None:
        raise ValueError("deliverable_root 尚未配置，无法构建内容资产索引")
    platform_dir = cfg.resolve_collector_deliverable(spec)
    shard_path = cfg.node_catalog_shards_dir(spec.node) / f"{spec.id}.jsonl"
    manifest_path = shard_path.with_suffix(".manifest.json")
    shard_rel = shard_path.relative_to(cfg.deliverable_root).as_posix()
    manifest_rel = manifest_path.relative_to(cfg.deliverable_root).as_posix()

    if not platform_dir.is_dir():
        return {
            "platform": spec.id,
            "indexed_items": 0,
            "read_errors": 0,
            "complete": False,
            "preserved_existing": shard_path.is_file(),
            "shard_rel_path": shard_rel,
            "manifest_rel_path": manifest_rel,
        }

    items: List[Dict[str, Any]] = []
    read_errors = 0
    for md_path in _iter_safe_markdown_files(platform_dir):
        try:
            items.append(build_catalog_item(spec, md_path, cfg.deliverable_root))
        except (OSError, ValueError):
            read_errors += 1

    has_existing = shard_path.is_file() and shard_path.stat().st_size > 0
    if has_existing and (not items or read_errors > 0):
        return {
            "platform": spec.id,
            "indexed_items": len(items),
            "read_errors": read_errors,
            "complete": False,
            "preserved_existing": True,
            "shard_rel_path": shard_rel,
            "manifest_rel_path": manifest_rel,
        }

    lines = [json.dumps(item, ensure_ascii=False) for item in items]
    payload_text = ("\n".join(lines) + "\n") if lines else ""
    atomic_write_text(shard_path, payload_text)
    atomic_write_json(
        manifest_path,
        {
            "schema_version": "catalog-shard-manifest/v1",
            "node_id": spec.node,
            "platform": spec.id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "item_count": len(items),
            "read_errors": read_errors,
            "complete": read_errors == 0,
            "sha256": hashlib.sha256(payload_text.encode("utf-8")).hexdigest(),
        },
    )
    return {
        "platform": spec.id,
        "indexed_items": len(items),
        "read_errors": read_errors,
        "complete": read_errors == 0,
        "preserved_existing": False,
        "shard_rel_path": shard_rel,
        "manifest_rel_path": manifest_rel,
    }


def merge_unified_catalog(cfg: HubConfig) -> Dict[str, Any]:
    """汇总所有节点分片，原子生成 `catalog/unified_catalog.jsonl` 并返回统计摘要。"""
    if cfg.deliverable_root is None:
        raise ValueError("deliverable_root 尚未配置，无法汇总内容资产索引")
    shards_root = cfg.catalog_root / "shards"
    unified_path = cfg.catalog_root / "unified_catalog.jsonl"

    existing_by_platform: Dict[str, List[Dict[str, Any]]] = {}
    existing_all: List[Dict[str, Any]] = []
    if unified_path.is_file() and unified_path.stat().st_size > 0:
        try:
            existing_text = unified_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing_text = ""
        for line in existing_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                existing_all.append(item)
                plat_key = str(item.get("platform") or "")
                if plat_key:
                    existing_by_platform.setdefault(plat_key, []).append(item)

    by_uid: Dict[str, Dict[str, Any]] = {}
    corrupt_lines = 0
    shards_read = 0
    shard_warnings: List[Dict[str, Any]] = []
    known_platforms = {spec.id: spec.node for spec in cfg.collectors}

    def _add_item(item: Dict[str, Any]) -> None:
        uid = str(item.get("uid") or "")
        if not uid:
            return
        prev = by_uid.get(uid)
        if prev is None or _parse_collected_ts(item.get("collected_at")) >= _parse_collected_ts(
            prev.get("collected_at")
        ):
            by_uid[uid] = item

    def _restore_platform(plat_id: str) -> None:
        for item in existing_by_platform.get(plat_id, ()):
            _add_item(item)

    if shards_root.is_dir():
        for node_id in sorted(cfg.nodes_meta.keys()):
            node_dir = shards_root / node_id
            if not node_dir.is_dir() or _is_link_or_junction(node_dir):
                continue
            for shard_file in sorted(node_dir.iterdir()):
                if not shard_file.is_file() or not _VALID_SHARD_RE.match(shard_file.name):
                    continue
                plat_id = shard_file.stem
                if plat_id in known_platforms and known_platforms[plat_id] != node_id:
                    continue
                shards_read += 1
                try:
                    raw_bytes = shard_file.read_bytes()
                except OSError as exc:
                    shard_warnings.append(
                        {
                            "node_id": node_id,
                            "platform": plat_id,
                            "code": "shard_read_error",
                            "message": f"读取 {plat_id} 内容分片失败 ({exc})，已沿用上次目录快照",
                        }
                    )
                    _restore_platform(plat_id)
                    continue

                text = raw_bytes.decode("utf-8", errors="replace")
                parsed_items: List[Dict[str, Any]] = []
                shard_corrupt = 0
                for line in text.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        item = json.loads(stripped)
                    except json.JSONDecodeError:
                        shard_corrupt += 1
                        continue
                    if not isinstance(item, dict):
                        shard_corrupt += 1
                        continue
                    parsed_items.append(item)
                corrupt_lines += shard_corrupt

                manifest_path = shard_file.with_suffix(".manifest.json")
                manifest_fallback = False
                if manifest_path.is_file():
                    try:
                        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as exc:
                        shard_warnings.append(
                            {
                                "node_id": node_id,
                                "platform": plat_id,
                                "code": "shard_manifest_invalid",
                                "message": f"{plat_id} 分片清单解析失败 ({exc})，已沿用上次目录快照",
                            }
                        )
                        manifest_fallback = True
                    else:
                        if not isinstance(manifest, dict) or manifest.get("complete") is not True:
                            shard_warnings.append(
                                {
                                    "node_id": node_id,
                                    "platform": plat_id,
                                    "code": "shard_incomplete",
                                    "message": f"{plat_id} 分片清单未标记完成，已沿用上次目录快照",
                                }
                            )
                            manifest_fallback = True
                        else:
                            expected_sha = str(manifest.get("sha256") or "")
                            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                            try:
                                expected_count = int(manifest.get("item_count", -1))
                            except (TypeError, ValueError):
                                expected_count = -1
                            if (expected_sha and actual_sha != expected_sha) or (
                                expected_count >= 0 and len(parsed_items) != expected_count
                            ):
                                if existing_by_platform.get(plat_id) and len(parsed_items) < max(1, expected_count):
                                    shard_warnings.append(
                                        {
                                            "node_id": node_id,
                                            "platform": plat_id,
                                            "code": "shard_manifest_mismatch",
                                            "message": f"{plat_id} 分片哈希或条数与清单不一致（疑 OneDrive 半同步），已保留历史索引",
                                        }
                                    )
                                    manifest_fallback = True
                                elif expected_sha and actual_sha != expected_sha:
                                    shard_warnings.append(
                                        {
                                            "node_id": node_id,
                                            "platform": plat_id,
                                            "code": "shard_manifest_mismatch",
                                            "message": f"{plat_id} 分片校验与清单存在偏差（含 {shard_corrupt} 条坏行）",
                                        }
                                    )

                if manifest_fallback:
                    _restore_platform(plat_id)
                    continue

                if not parsed_items and existing_by_platform.get(plat_id):
                    attested_empty = (
                        manifest_path.is_file()
                        and isinstance(manifest, dict)
                        and manifest.get("complete") is True
                        and manifest.get("item_count") == 0
                    )
                    if not attested_empty:
                        shard_warnings.append(
                            {
                                "node_id": node_id,
                                "platform": plat_id,
                                "code": "shard_unexpected_empty",
                                "message": f"{plat_id} 分片为空且无完成清单确认，已保留历史索引",
                            }
                        )
                        _restore_platform(plat_id)
                        continue

                for item in parsed_items:
                    _add_item(item)

    preserved_existing = False
    if not by_uid and existing_all:
        preserved_existing = True
        ordered = existing_all
    else:
        ordered = sorted(
            by_uid.values(),
            key=lambda x: _parse_collected_ts(x.get("collected_at")),
            reverse=True,
        )
        lines = [json.dumps(item, ensure_ascii=False) for item in ordered]
        atomic_write_text(unified_path, ("\n".join(lines) + "\n") if lines else "")

    by_platform: Dict[str, int] = {}
    by_media_type: Dict[str, int] = {}
    with_transcript = 0
    with_summary = 0
    for item in ordered:
        plat = str(item.get("platform") or "unknown")
        mtype = str(item.get("media_type") or "other")
        by_platform[plat] = by_platform.get(plat, 0) + 1
        by_media_type[mtype] = by_media_type.get(mtype, 0) + 1
        comp = item.get("completeness") or {}
        if comp.get("has_transcript"):
            with_transcript += 1
        if comp.get("has_summary"):
            with_summary += 1

    return {
        "total_items": len(ordered),
        "by_platform": by_platform,
        "by_media_type": by_media_type,
        "with_transcript": with_transcript,
        "with_summary": with_summary,
        "preserved_existing": preserved_existing,
        "corrupt_lines": corrupt_lines,
        "shards_read": shards_read,
        "shard_warnings": shard_warnings,
        "unified_rel_path": unified_path.relative_to(cfg.deliverable_root).as_posix(),
    }
