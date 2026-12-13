"""脱敏工具：用于脱敏写入 OneDrive 排障包前的 stdout/stderr 与命令行。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable, List, Optional

_SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)[^\s\"']+"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+"),
    re.compile(
        r'(?i)("[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?secret|secret|token|password|passwd|cookie|authorization|session[_-]?id|credential)[A-Za-z0-9_.-]*"\s*:\s*")[^"]+(")'
    ),
    re.compile(
        r"(?i)([?&][A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?secret|secret|token|password|passwd|cookie|key)=)[^&\s\"']+"
    ),
    re.compile(
        r"(?i)(\b[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?secret|secret|token|password|passwd|cookie|authorization)\s*[:=]\s*)[^\s\"',;&]+"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
]

_SENSITIVE_FLAG_RE = re.compile(
    r"(?i)^--?[a-z0-9_-]*(?:token|secret|password|passwd|cookie|api[-_]?key|auth(?:orization)?|credential)$"
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|access[_-]?secret|secret|token|password|passwd|cookie|authorization|session[_-]?id|credential)"
)


def redact_text(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    if not text:
        return ""
    masked = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 2:
            masked = pattern.sub(r"\1[REDACTED]\2", masked)
        elif pattern.groups == 1:
            masked = pattern.sub(r"\1[REDACTED]", masked)
        else:
            masked = pattern.sub("[REDACTED]", masked)

    # 隐藏用户主目录和 Windows 常见用户目录绝对路径（大小写不敏感，覆盖正斜杠与转义反斜杠）
    raw_paths = [
        str(Path.home()),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
    ]
    sensitive_paths = sorted({p for p in raw_paths if p and len(p) > 3}, key=len, reverse=True)

    for path in sensitive_paths:
        variants = sorted(
            {path, path.replace("\\", "/"), path.replace("\\", "\\\\")},
            key=len,
            reverse=True,
        )
        for variant in variants:
            masked = re.sub(re.escape(variant), lambda _: "~", masked, flags=re.IGNORECASE)

    # 隐藏当前进程环境变量中的敏感值
    for key, val in os.environ.items():
        if not val or len(val) < 6:
            continue
        upper = key.upper()
        if any(tag in upper for tag in ("KEY", "SECRET", "TOKEN", "COOKIE", "PASSWORD")):
            masked = masked.replace(val, "[REDACTED]")

    if extra_secrets:
        for secret in extra_secrets:
            if secret and len(secret) >= 4:
                masked = masked.replace(secret, "[REDACTED]")

    return masked


def redact_command(cmd: Iterable[str], extra_secrets: Optional[Iterable[str]] = None) -> List[str]:
    """脱敏命令行参数列表，兼容 `--flag value` 与 `--flag=value` 形式。"""
    masked: List[str] = []
    redact_next = False
    for raw_part in cmd:
        part = str(raw_part)
        if redact_next:
            masked.append("[REDACTED]")
            redact_next = False
            continue
        if "=" in part:
            flag, _ = part.split("=", 1)
            if _SENSITIVE_FLAG_RE.match(flag):
                masked.append(f"{flag}=[REDACTED]")
                continue
        if _SENSITIVE_FLAG_RE.match(part):
            masked.append(part)
            redact_next = True
            continue
        masked.append(redact_text(part, extra_secrets=extra_secrets))
    return masked


def redact_value(value: Any, extra_secrets: Optional[Iterable[str]] = None) -> Any:
    """递归脱敏字典/列表/字符串中的敏感键值与文本片段。"""
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if (
                isinstance(k, str)
                and _SENSITIVE_KEY_RE.search(k)
                and isinstance(v, (str, int, float))
                and not isinstance(v, bool)
                and str(v) != ""
            ):
                result[k] = "[REDACTED]"
            else:
                result[k] = redact_value(v, extra_secrets=extra_secrets)
        return result
    if isinstance(value, list):
        return [redact_value(item, extra_secrets=extra_secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, extra_secrets=extra_secrets) for item in value)
    return value
