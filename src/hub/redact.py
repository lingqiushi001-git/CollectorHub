"""脱敏工具：用于脱敏写入 OneDrive 排障包前的 stdout/stderr 与命令行。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, List, Optional

_SECRET_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"']+"),
    re.compile(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+"),
    re.compile(r'(?i)("(?:api[_-]?key|access[_-]?secret|secret|token|password|cookie|authorization)"\s*:\s*")[^"]+(")'),
    re.compile(r"(?i)([?&](?:api[_-]?key|access[_-]?secret|secret|token|password|key)=)[^&\s\"']+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?secret|secret|token|password)\s*[:=]\s*)[^\s\"',;&]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
]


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

    # 隐藏用户主目录和 Windows 常见用户目录绝对路径
    sensitive_paths = [
        str(Path.home()),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("APPDATA", ""),
        os.environ.get("TEMP", ""),
        os.environ.get("TMP", ""),
    ]
    
    for path in sensitive_paths:
        if path and len(path) > 3:
            # 替换反斜杠和正斜杠两种形式
            masked = masked.replace(path, "~")
            masked = masked.replace(path.replace("\\", "/"), "~")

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


def redact_command(cmd: Iterable[str]) -> List[str]:
    return [redact_text(str(part)) for part in cmd]
