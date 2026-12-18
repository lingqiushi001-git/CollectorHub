"""脱敏工具：用于脱敏写入 OneDrive 排障包前的 stdout/stderr 与命令行。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable, List, Optional

_SECRET_PATTERNS = [
    re.compile(
        r"(?i)(authorization\s*[:=]\s*(?:(?:bearer|basic|token|apikey|api-key|digest|oauth)\s+)?)[^\s\"',;]+"
    ),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+"),
    re.compile(
        r'(?i)("[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?secret|secret|token|password|passwd|cookie|authorization|session[_-]?id|credential)[A-Za-z0-9_.-]*"\s*:\s*")[^"]+(")'
    ),
    re.compile(
        r"""(?i)(['"]?[A-Za-z0-9_.-]*(?:api[_-]?key|access[_-]?secret|secret|token|password|passwd|cookie|authorization|session[_-]?id|credential)[A-Za-z0-9_.-]*['"]?\s*[:=]\s*['"])[^'"]+(['"])"""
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


def redact_text(
    text: str,
    extra_secrets: Optional[Iterable[str]] = None,
    extra_paths: Optional[Iterable[str]] = None,
) -> str:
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

    # 隐藏用户主目录、工作区/交付物根和 Windows 常见用户目录绝对路径
    raw_paths = [
        str(Path.home()),
        os.environ.get("USERPROFILE", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
        os.environ.get("TMPDIR", ""),
    ]
    if extra_paths:
        raw_paths.extend(str(p) for p in extra_paths if p)
    sensitive_paths = sorted({p for p in raw_paths if p and len(p) > 3}, key=len, reverse=True)

    for path in sensitive_paths:
        variants = sorted(
            {path, path.replace("\\", "/"), path.replace("\\", "\\\\")},
            key=len,
            reverse=True,
        )
        for variant in variants:
            masked = re.sub(re.escape(variant), lambda _: "~", masked, flags=re.IGNORECASE)

    # 隐藏当前进程环境变量中的敏感值（按长度降序替换避免子串截断）
    env_secrets = []
    for key, val in os.environ.items():
        if not val or len(val) < 6:
            continue
        upper = key.upper()
        if upper == "SSH_AUTH_SOCK":
            continue
        if any(
            tag in upper
            for tag in ("KEY", "SECRET", "TOKEN", "COOKIE", "PASSWORD", "PASSWD", "CREDENTIAL", "SESSION")
        ):
            env_secrets.append(val)
    for val in sorted(set(env_secrets), key=len, reverse=True):
        masked = masked.replace(val, "[REDACTED]")

    if extra_secrets:
        for secret in sorted({s for s in extra_secrets if s and len(s) >= 4}, key=len, reverse=True):
            masked = masked.replace(secret, "[REDACTED]")

    return masked


def redact_command(
    cmd: Iterable[str],
    extra_secrets: Optional[Iterable[str]] = None,
    extra_paths: Optional[Iterable[str]] = None,
) -> List[str]:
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
        masked.append(redact_text(part, extra_secrets=extra_secrets, extra_paths=extra_paths))
    return masked


def _redact_all_scalars(value: Any) -> Any:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return "[REDACTED]" if str(value) != "" else value
    if isinstance(value, dict):
        return {k: _redact_all_scalars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_all_scalars(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_all_scalars(item) for item in value)
    return value


def redact_value(
    value: Any,
    extra_secrets: Optional[Iterable[str]] = None,
    extra_paths: Optional[Iterable[str]] = None,
) -> Any:
    """递归脱敏字典/列表/字符串中的敏感键值与文本片段。"""
    if isinstance(value, str):
        return redact_text(value, extra_secrets=extra_secrets, extra_paths=extra_paths)
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k):
                if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                    result[k] = "[REDACTED]" if str(v) != "" else v
                elif isinstance(v, (list, tuple, dict)):
                    result[k] = _redact_all_scalars(v)
                else:
                    result[k] = redact_value(v, extra_secrets=extra_secrets, extra_paths=extra_paths)
            else:
                result[k] = redact_value(v, extra_secrets=extra_secrets, extra_paths=extra_paths)
        return result
    if isinstance(value, list):
        return [redact_value(item, extra_secrets=extra_secrets, extra_paths=extra_paths) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, extra_secrets=extra_secrets, extra_paths=extra_paths) for item in value)
    return value
