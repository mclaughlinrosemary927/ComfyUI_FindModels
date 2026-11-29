"""已保存工作流文件的读取与解析。

ComfyUI 把工作流存在 ``<user>/default/workflows``（新版）或 ``<user>/workflows``，
文件既可能是界面格式（``{"nodes": [...]}``），也可能是 API 格式
（``{"1": {"class_type": "KSampler"}}``）。这个模块只做两件事：列出这些文件、
把文件内容拆成「节点类型 + 节点自带的包来源」；缺失判断与插件匹配仍由
``find_models`` / ``node_installer`` 负责，避免这里再长出一套平行逻辑。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

# 工作流里可能内嵌缩略图/整段 base64，超过这个体积基本不是正常文件，直接拒绝读取
MAX_WORKFLOW_BYTES = 32 * 1024 * 1024
# 列表页一次最多列多少个文件：目录被脚本刷屏时也不至于把面板拖死
MAX_WORKFLOW_FILES = 400
# 这些 "包名" 是 ComfyUI 自带的，不是需要安装的插件
CORE_PACKAGE_IDS = frozenset({"comfy-core", "comfyui", "comfyui-frontend", "core"})


class WorkflowError(RuntimeError):
    """工作流文件读不出来时抛出，消息可以直接显示给用户。"""


def _user_directory(folder_paths_module: Any) -> Path | None:
    getter = getattr(folder_paths_module, "get_user_directory", None)
    if callable(getter):
        try:
            value = getter()
        except Exception:  # noqa: BLE001 - 拿不到用户目录就当没有
            value = ""
    else:
        value = getattr(folder_paths_module, "user_directory", "")
    text = str(value or "").strip()
    return Path(text) if text else None


def workflow_roots(folder_paths_module: Any) -> list[Path]:
    """工作流可能落在这两个目录里：新版 ``default/workflows`` 与旧版 ``workflows``。"""
    user_dir = _user_directory(folder_paths_module)
    if user_dir is None:
        return []
    roots: list[Path] = []
    for candidate in (user_dir / "default" / "workflows", user_dir / "workflows"):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in roots:
            roots.append(resolved)
    return roots


def _iter_json_files(root: Path):
    for path in root.rglob("*.json"):
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        # 隐藏目录 / 缓存目录里的 json 不是用户的工作流
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
            continue
        yield path, relative


def list_workflow_files(roots: Iterable[Path], limit: int = MAX_WORKFLOW_FILES) -> list[dict[str, Any]]:
    """把工作流目录摊平成一份可点选的列表，按修改时间从新到旧。"""
    items: list[dict[str, Any]] = []
    for root in roots:
        root_path = Path(root)
        try:
            exists = root_path.is_dir()
        except OSError:
            exists = False
        if not exists:
            continue
        for path, relative in _iter_json_files(root_path):
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_WORKFLOW_BYTES:
                continue
            items.append(
                {
                    "name": path.name,
                    "rel": relative.as_posix(),
                    "root": str(root_path),
                    "size": int(stat.st_size),
                    "modified": int(stat.st_mtime),
                }
            )
    items.sort(key=lambda item: (-item["modified"], item["name"].lower()))
    return items[:limit]


def read_workflow_json(path: Path, max_bytes: int = MAX_WORKFLOW_BYTES) -> Any:
    """读一个工作流文件；所有失败都转成能直接显示的中文说明。"""
    path = Path(path)
    if path.suffix.lower() != ".json":
        raise WorkflowError("只支持 .json 工作流文件")
    try:
        if not path.is_file():
            raise WorkflowError("文件不存在或已经被移动")
        size = path.stat().st_size
    except OSError as error:
        raise WorkflowError(f"读取失败：{error}") from error
    if size > max_bytes:
        raise WorkflowError(f"文件太大（{size // 1024} KB），不像是普通的工作流文件")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as error:
        raise WorkflowError("文件不是 UTF-8 文本，无法解析为工作流") from error
    except OSError as error:
        raise WorkflowError(f"读取失败：{error}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise WorkflowError(f"不是有效的 JSON：第 {error.lineno} 行 {error.msg}") from error


def _node_package_id(node: dict[str, Any]) -> str:
    """节点自己带的包来源：界面格式写在 properties.cnr_id / aux_id 里。

    ``comfy-core`` 这类自带包名不是插件，必须排除，否则每个工作流都会多出一行
    「缺失 comfy-core」。
    """
    properties = node.get("properties")
    if not isinstance(properties, dict):
        return ""
    for key in ("cnr_id", "aux_id"):
        value = str(properties.get(key) or "").strip()
        if value and value.lower() not in CORE_PACKAGE_IDS:
            return value
    return ""


def _describe_node(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    node_type = node.get("type")
    if not isinstance(node_type, str) or not node_type.strip():
        # API 格式用 class_type，没有 type / id
        node_type = node.get("class_type")
    if not isinstance(node_type, str) or not node_type.strip():
        return None
    described: dict[str, Any] = {"type": node_type.strip()}
    if node.get("id") is not None:
        described["id"] = node.get("id")
    package_id = _node_package_id(node)
    if package_id:
        described["package_id"] = package_id
    return described


def _collect_ui_nodes(data: dict[str, Any]) -> tuple[list[Any], set[str]]:
    """界面格式：顶层 nodes + 子图定义 + 老式组节点。

    子图实例的 ``type`` 就是子图 id，组节点实例的 ``type`` 是组名——它们都不需要安装，
    所以要把这些「本地类型」收集起来，交给调用方从缺失列表里排除。
    """
    nodes: list[Any] = list(data.get("nodes") or [])
    local_types: set[str] = set()
    definitions = data.get("definitions")
    if isinstance(definitions, dict):
        subgraphs = definitions.get("subgraphs")
        if isinstance(subgraphs, list):
            for subgraph in subgraphs:
                if not isinstance(subgraph, dict):
                    continue
                subgraph_id = str(subgraph.get("id") or "").strip()
                if subgraph_id:
                    local_types.add(subgraph_id)
                nodes.extend(subgraph.get("nodes") or [])
    extra = data.get("extra")
    if isinstance(extra, dict):
        group_nodes = extra.get("groupNodes")
        if isinstance(group_nodes, dict):
            for name, group in group_nodes.items():
                if not str(name or "").strip():
                    continue
                local_types.add(str(name))
                if isinstance(group, dict):
                    nodes.extend(group.get("nodes") or [])
    return nodes, local_types


def parse_workflow(data: Any) -> dict[str, Any]:
    """把工作流内容整理成统一结构：节点列表 + 类型清单 + 本地类型（子图 / 组节点）。"""
    if not isinstance(data, dict):
        raise WorkflowError("工作流文件的最外层不是 JSON 对象")
    if isinstance(data.get("nodes"), list):
        raw_nodes, local_types = _collect_ui_nodes(data)
        file_format = "ui"
    elif any(isinstance(value, dict) and "class_type" in value for value in data.values()):
        raw_nodes = [
            {"class_type": value.get("class_type"), "id": key}
            for key, value in data.items()
            if isinstance(value, dict) and "class_type" in value
        ]
        local_types = set()
        file_format = "api"
    else:
        raise WorkflowError("这个文件里没有 nodes 列表，可能不是 ComfyUI 工作流")

    nodes = [described for described in (_describe_node(node) for node in raw_nodes) if described]
    if raw_nodes and not nodes:
        raise WorkflowError("工作流里的节点都缺少类型字段，无法识别（可能不是 ComfyUI 保存的文件）")
    types = sorted({node["type"] for node in nodes}, key=str.lower)
    return {
        "format": file_format,
        "nodes": nodes,
        "node_count": len(nodes),
        "type_count": len(types),
        "types": types,
        "local_types": sorted(local_types, key=str.lower),
    }
