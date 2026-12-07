"""零外部依赖的轻量 YAML/JSON 解析器。

支持 JSON 以及常见缩进式 YAML（嵌套字典、块级列表、列表内字典、行内列表、布尔/数字/空值、环境变量占位符）。
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, List, Tuple

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _expand_env(value: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        return os.environ.get(match.group(1), "")

    return _ENV_PATTERN.sub(_replace, value)


def _parse_scalar(raw: str, *, expand_env: bool = True) -> Any:
    text = raw.strip()
    if text == "" or text in ("null", "Null", "NULL", "~"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        inner = text[1:-1]
        if text.startswith('"'):
            try:
                inner = json.loads(text)
            except json.JSONDecodeError:
                pass
        return _expand_env(inner) if expand_env else inner
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [
                    _expand_env(item) if (expand_env and isinstance(item, str)) else item
                    for item in parsed
                ]
        except json.JSONDecodeError:
            pass
        return [_parse_scalar(part, expand_env=expand_env) for part in _split_inline(inner)]
    if text == "{}":
        return {}
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return _expand_env(text) if expand_env else text


def _split_inline(inner: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "," and not in_single and not in_double:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


def _split_key_value(content: str) -> Tuple[str, str]:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                return content[:idx].strip().strip('"').strip("'"), content[idx + 1 :].strip()
    raise ValueError(f"Invalid YAML mapping line: {content!r}")


def _tokenize(text: str) -> List[Tuple[int, str]]:
    tokens: List[Tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.lstrip(" ")))
    return tokens


def _parse_block(
    tokens: List[Tuple[int, str]], index: int, indent: int, *, expand_env: bool
) -> Tuple[Any, int]:
    if index >= len(tokens):
        return {}, index
    first_indent, first_content = tokens[index]
    if first_indent < indent:
        return {}, index
    if first_content.startswith("- ") or first_content == "-":
        return _parse_list(tokens, index, first_indent, expand_env=expand_env)
    return _parse_dict(tokens, index, first_indent, expand_env=expand_env)


def _parse_list(
    tokens: List[Tuple[int, str]], index: int, indent: int, *, expand_env: bool
) -> Tuple[List[Any], int]:
    items: List[Any] = []
    while index < len(tokens):
        cur_indent, content = tokens[index]
        if cur_indent < indent or not (content.startswith("- ") or content == "-"):
            break
        if cur_indent > indent:
            break
        rest = content[2:].strip() if content.startswith("- ") else ""
        index += 1
        if not rest:
            if index < len(tokens) and tokens[index][0] > indent:
                val, index = _parse_block(tokens, index, tokens[index][0], expand_env=expand_env)
                items.append(val)
            else:
                items.append(None)
            continue
        # 检查是否是 "- key: val" 形式的字典列表项
        if _looks_like_mapping(rest):
            k, v_raw = _split_key_value(rest)
            item_dict: dict[str, Any] = {}
            if v_raw != "":
                item_dict[k] = _parse_scalar(v_raw, expand_env=expand_env)
            elif index < len(tokens) and tokens[index][0] > indent + 2:
                val, index = _parse_block(tokens, index, tokens[index][0], expand_env=expand_env)
                item_dict[k] = val
            else:
                item_dict[k] = None
            if index < len(tokens) and tokens[index][0] > indent:
                nested, index = _parse_dict(tokens, index, tokens[index][0], expand_env=expand_env)
                item_dict.update(nested)
            items.append(item_dict)
        else:
            items.append(_parse_scalar(rest, expand_env=expand_env))
    return items, index


def _looks_like_mapping(text: str) -> bool:
    if text.startswith(('"', "'", "[", "{")):
        return False
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(text) or text[idx + 1].isspace():
                return True
    return False


def _parse_dict(
    tokens: List[Tuple[int, str]], index: int, indent: int, *, expand_env: bool
) -> Tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while index < len(tokens):
        cur_indent, content = tokens[index]
        if cur_indent < indent:
            break
        if cur_indent > indent:
            break
        if content.startswith("- ") or content == "-":
            break
        key, v_raw = _split_key_value(content)
        index += 1
        if v_raw != "":
            result[key] = _parse_scalar(v_raw, expand_env=expand_env)
        else:
            if index < len(tokens) and tokens[index][0] > indent:
                val, index = _parse_block(tokens, index, tokens[index][0], expand_env=expand_env)
                result[key] = val
            else:
                result[key] = {}
    return result, index


def loads_yaml_or_json(text: str, *, expand_env: bool = True) -> Any:
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(stripped)
    tokens = _tokenize(text)
    if not tokens:
        return {}
    parsed, _ = _parse_block(tokens, 0, tokens[0][0], expand_env=expand_env)
    return parsed
