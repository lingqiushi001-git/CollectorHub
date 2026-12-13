"""零硬编码路径解析与节点配置加载器。"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .yaml_lite import loads_yaml_or_json

_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def detect_repo_root(start: Optional[Path] = None) -> Path:
    """从当前模块位置向上自动推导 collector-hub 仓库根，不依赖绝对路径配置。"""
    current = (start or Path(__file__)).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "registry" / "collectors.yaml").is_file():
            return candidate
    return Path.cwd().resolve()


def default_state_root() -> Path:
    if sys.platform.startswith("win"):
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "collector-hub"
        return Path.home() / ".collector-hub"
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state) / "collector-hub"
    return Path.home() / ".local" / "state" / "collector-hub"


@dataclass
class CollectorSpec:
    id: str
    display_name: str
    node: str
    region: str
    order: int
    enabled: bool
    status: str
    adapter: str
    source_rel_path: str
    deliverable_rel_path: str
    timeout_sec: int = 900
    execution_mode: str = "auto"
    sync_max_items: Optional[int] = None
    notes: str = ""
    profile: str = "default"
    python_executable: Optional[str] = None
    extra_args: List[str] = field(default_factory=list)


@dataclass
class HubConfig:
    repo_root: Path
    node_id: str
    timezone: str
    deliverable_root: Optional[Path]
    state_root: Path
    schedule: Dict[str, Any]
    vpn_gate: Dict[str, Any]
    nodes_meta: Dict[str, Dict[str, Any]]
    collectors: List[CollectorSpec]

    # ---------- OneDrive 共享区标准子路径（严格对齐 90-自动运行） ----------
    @property
    def summary_root(self) -> Path:
        if self.deliverable_root is None:
            raise ValueError("COLLECTOR_DELIVERABLE_ROOT / deliverable_root 尚未配置")
        return self.deliverable_root / "02-运行摘要" / "内容采集"

    @property
    def ops_root(self) -> Path:
        return self.summary_root / "ops"

    @property
    def catalog_root(self) -> Path:
        return self.summary_root / "catalog"

    @property
    def reports_root(self) -> Path:
        return self.summary_root / "reports"

    @property
    def shared_config_root(self) -> Path:
        if self.deliverable_root is None:
            raise ValueError("COLLECTOR_DELIVERABLE_ROOT / deliverable_root 尚未配置")
        return self.deliverable_root / "03-脚本配置" / "内容采集"

    def node_ops_dir(self, node_id: Optional[str] = None) -> Path:
        return self.ops_root / "nodes" / (node_id or self.node_id)

    def node_runs_dir(self, node_id: Optional[str] = None) -> Path:
        return self.ops_root / "runs" / (node_id or self.node_id)

    def node_catalog_shards_dir(self, node_id: Optional[str] = None) -> Path:
        return self.catalog_root / "shards" / (node_id or self.node_id)

    def resolve_collector_source(self, spec: CollectorSpec) -> Optional[Path]:
        primary = (self.repo_root / spec.source_rel_path).resolve()
        if not _is_within(primary, self.repo_root):
            raise ValueError(f"采集器源码路径越界: {spec.source_rel_path}")
        if primary.is_dir():
            return primary
        return None

    def resolve_collector_deliverable(self, spec: CollectorSpec) -> Path:
        if self.deliverable_root is None:
            raise ValueError("COLLECTOR_DELIVERABLE_ROOT / deliverable_root 尚未配置")
        target = (self.deliverable_root / Path(*spec.deliverable_rel_path.split("/"))).resolve()
        if not _is_within(target, self.deliverable_root):
            raise ValueError(f"采集器交付路径越界: {spec.deliverable_rel_path}")
        return target

    def collectors_for_node(
        self, node_id: Optional[str] = None, *, only_enabled: bool = True
    ) -> List[CollectorSpec]:
        target_node = node_id or self.node_id
        items = [c for c in self.collectors if c.node == target_node]
        if only_enabled:
            items = [c for c in items if c.enabled]
        return sorted(items, key=lambda c: (c.order, c.id))

    def resolve_target_collectors(
        self, platforms: Optional[List[str]] = None, *, only_enabled: bool = True
    ) -> List[CollectorSpec]:
        targets = self.collectors_for_node(only_enabled=only_enabled)
        if not platforms:
            return targets
        available = {c.id for c in targets}
        invalid = sorted({p for p in platforms if p not in available})
        if invalid:
            raise ValueError(f"节点 {self.node_id} 不存在或未启用指定平台: {', '.join(invalid)}")
        wanted = set(platforms)
        return [c for c in targets if c.id in wanted]


def _read_config_text(path: Path) -> str:
    """读取配置文件文本：剥离 UTF-8 BOM，并明确拒绝 UTF-16 或非法 UTF-8 文件。"""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:200]:
        raise ValueError(f"配置文件 {path.name} 疑似 UTF-16 编码，请另存为 UTF-8 编码")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"配置文件 {path.name} 不是有效的 UTF-8 编码，请另存为 UTF-8 编码") from None


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def load_hub_config(
    *,
    repo_root: Optional[Path] = None,
    node_config_path: Optional[Path] = None,
    node_id_override: Optional[str] = None,
    deliverable_root_override: Optional[str] = None,
    state_root_override: Optional[str] = None,
) -> HubConfig:
    root = detect_repo_root(repo_root)
    registry_path = root / "registry" / "collectors.yaml"
    registry_data = loads_yaml_or_json(_read_config_text(registry_path))

    # 本机私有配置查找顺序：显式参数 -> COLLECTOR_HUB_CONFIG -> registry/node.local.yaml -> registry/node.local.json
    node_cfg_data: Dict[str, Any] = {}
    env_cfg = os.environ.get("COLLECTOR_HUB_CONFIG")
    if node_config_path is not None:
        explicit = Path(node_config_path).expanduser()
        if not explicit.is_file():
            raise FileNotFoundError(f"指定的节点配置文件不存在: {node_config_path}")
        loaded = loads_yaml_or_json(_read_config_text(explicit))
        if isinstance(loaded, dict):
            node_cfg_data = loaded
    elif env_cfg:
        explicit_env = Path(env_cfg).expanduser()
        if not explicit_env.is_file():
            raise FileNotFoundError(f"环境变量 COLLECTOR_HUB_CONFIG 指定的配置文件不存在: {env_cfg}")
        loaded = loads_yaml_or_json(_read_config_text(explicit_env))
        if isinstance(loaded, dict):
            node_cfg_data = loaded
    else:
        for candidate in (
            root / "registry" / "node.local.yaml",
            root / "registry" / "node.local.json",
        ):
            if candidate.is_file():
                loaded = loads_yaml_or_json(_read_config_text(candidate))
                if isinstance(loaded, dict):
                    node_cfg_data = loaded
                    break

    node_id = (
        node_id_override
        or os.environ.get("COLLECTOR_NODE_ID")
        or str(node_cfg_data.get("node_id") or "").strip()
        or ("win-cn" if sys.platform.startswith("win") else "mac-intl")
    )
    if not _NODE_ID_RE.match(node_id):
        raise ValueError(f"非法节点标识: {node_id}")

    timezone = (
        os.environ.get("COLLECTOR_TIMEZONE")
        or str(node_cfg_data.get("timezone") or "").strip()
        or "Asia/Shanghai"
    )

    raw_deliverable = (
        deliverable_root_override
        or os.environ.get("COLLECTOR_DELIVERABLE_ROOT")
        or str(node_cfg_data.get("deliverable_root") or "").strip()
    )
    if _has_control_chars(raw_deliverable):
        raise ValueError(
            "deliverable_root 包含非法控制字符（如 \\n/\\r/\\t/\\b/\\f 等控制字符）；Windows 路径请在 YAML 中使用单引号 'C:\\...' 或正斜杠 C:/..."
        )
    deliverable_root = Path(raw_deliverable).expanduser().resolve() if raw_deliverable else None

    raw_state = (
        state_root_override
        or os.environ.get("COLLECTOR_STATE_ROOT")
        or str(node_cfg_data.get("state_root") or "").strip()
    )
    if _has_control_chars(raw_state):
        raise ValueError(
            "state_root 包含非法控制字符（如 \\n/\\r/\\t/\\b/\\f 等控制字符）；Windows 路径请在 YAML 中使用单引号 'C:\\...' 或正斜杠 C:/..."
        )
    state_root = Path(raw_state).expanduser().resolve() if raw_state else default_state_root()
    if deliverable_root is not None and (
        _is_within(state_root, deliverable_root) or _is_within(deliverable_root, state_root)
    ):
        raise ValueError("state_root 不得与 deliverable_root 重叠，避免私有运行态同步至 OneDrive")

    schedule = dict(node_cfg_data.get("schedule") or {})
    if os.environ.get("COLLECTOR_SCHEDULE_TIME"):
        schedule["sync_time"] = os.environ["COLLECTOR_SCHEDULE_TIME"]

    vpn_gate = dict(node_cfg_data.get("vpn_gate") or {})
    vpn_gate.setdefault("enabled", node_id == "mac-intl")
    vpn_gate.setdefault("timeout_sec", 8)
    vpn_gate.setdefault(
        "probe_urls",
        ["https://api.ip.sb/geoip", "https://ipinfo.io/json"],
    )
    vpn_gate.setdefault("blocked_country_codes", ["CN"])
    vpn_gate.setdefault(
        "connectivity_check_urls",
        ["https://www.youtube.com/generate_204"],
    )

    overrides = node_cfg_data.get("collector_overrides") or {}
    collectors: List[CollectorSpec] = []
    for raw in registry_data.get("collectors") or []:
        cid = str(raw["id"])
        ov = overrides.get(cid) if isinstance(overrides, dict) else None
        ov = ov if isinstance(ov, dict) else {}
        collectors.append(
            CollectorSpec(
                id=cid,
                display_name=str(raw.get("display_name") or cid),
                node=str(raw["node"]),
                region=str(raw.get("region") or ("cn" if raw["node"] == "win-cn" else "intl")),
                order=int(raw.get("order", 100)),
                enabled=bool(ov["enabled"]) if "enabled" in ov else bool(raw.get("enabled", False)),
                status=str(raw.get("status") or "planned"),
                adapter=str(raw.get("adapter") or "generic_v2"),
                source_rel_path=str(raw["source_rel_path"]),
                deliverable_rel_path=str(raw["deliverable_rel_path"]),
                timeout_sec=int(ov.get("timeout_sec", raw.get("timeout_sec", 900))),
                execution_mode=str(raw.get("execution_mode") or "auto"),
                sync_max_items=raw.get("sync_max_items"),
                notes=str(raw.get("notes") or ""),
                profile=str(ov.get("profile") or "default"),
                python_executable=str(ov["python"]).strip() if ov.get("python") else None,
                extra_args=list(ov.get("extra_args") or []),
            )
        )

    return HubConfig(
        repo_root=root,
        node_id=node_id,
        timezone=timezone,
        deliverable_root=deliverable_root,
        state_root=state_root,
        schedule=schedule,
        vpn_gate=vpn_gate,
        nodes_meta=dict(registry_data.get("nodes") or {}),
        collectors=collectors,
    )
