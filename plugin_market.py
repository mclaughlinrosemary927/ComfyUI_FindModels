"""官方插件市场：读 ComfyUI-Manager 的索引缓存，做检索 / 排序 / 分页。

只碰文件与纯数据：不 import ``folder_paths``、不 import ComfyUI 节点树，测试可以脱离
运行中的 ComfyUI 跑（路由层把 user 目录与已安装清单传进来）。

ComfyUI-Manager 把远端索引缓存在 ``<user>/__manager/cache/<hash>_custom-node-list.json``，
每刷新一次就写一份新哈希前缀的文件，所以只能挑 mtime 最新的那份，不能写死文件名。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

CACHE_TTL_SECONDS = 120
DESCRIPTION_LIMIT = 200
NODE_LIMIT = 8
PAGE_LIMIT = 500
DEFAULT_PAGE = 300

_STATE: dict[str, Any] = {"key": "", "at": 0.0, "items": [], "sources": {}}


def repo_key(url: Any) -> str:
    """把 GitHub / gist / 镜像地址压成 ``owner/repo``（小写），用来对齐已安装插件。"""
    text = str(url or "").strip().split("?")[0].split("#")[0].rstrip("/")
    if text.lower().endswith(".git"):
        text = text[:-4]
    lower = text.lower()
    marker = "github.com/"
    index = lower.find(marker)
    if index >= 0:
        parts = [part for part in text[index + len(marker) :].split("/") if part]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}".lower()
        if parts:
            return parts[0].lower()
    return lower


def newest_cache(user_dir: Path, suffix: str) -> Path | None:
    cache = Path(user_dir) / "__manager" / "cache"
    try:
        candidates = [path for path in cache.iterdir() if path.is_file() and path.name.endswith(suffix)]
    except OSError:
        return None
    if not candidates:
        return None
    try:
        return max(candidates, key=lambda path: path.stat().st_mtime)
    except OSError:
        return candidates[0]


def _mtime(path: Path | None) -> float:
    """缓存 key 用：文件可能不存在（只装了 Manager 没刷过节点映射）。"""
    try:
        return path.stat().st_mtime if path is not None else 0.0
    except OSError:
        return 0.0


def stamp(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(path.stat().st_mtime))
    except OSError:
        return ""


def read_json(path: Path | None) -> Any:
    if path is None:
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def installable(reference: str) -> bool:
    """这条索引能不能直接 git clone 安装。

    只看「包含 github.com」会把 ``gist.github.com/xxx`` 也放进来，界面上给出「安装」，
    点下去却拼出一个不存在的仓库地址 —— 必须排除 gist，并要求真的有两段路径。
    """
    text = str(reference or "").strip()
    if not text:
        return False
    parsed = urlparse(text if "://" in text else f"https://{text}")
    host = (parsed.netloc or "").lower()
    if host.startswith("gist.") or host == "gist.github.com":
        return False
    path_parts = [part for part in parsed.path.split("/") if part]
    if host == "github.com":
        return len(path_parts) >= 2
    lower = text.lower()
    if "github.com/" in lower:
        # 加速镜像：https://gh-proxy.com/https://github.com/owner/repo
        tail = lower.split("github.com/", 1)[1]
        return len([part for part in tail.split("/") if part]) >= 2
    return False


def _node_map(user_dir: Path, map_file: Path | None) -> dict[str, list[str]]:
    raw = read_json(map_file)
    mapping: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return mapping
    for repo_url, value in raw.items():
        names = value[0] if isinstance(value, (list, tuple)) and value else None
        if not isinstance(names, list):
            continue
        key = repo_key(repo_url)
        if not key:
            continue
        cleaned = [str(name) for name in names if str(name).strip()]
        if cleaned:
            mapping[key] = cleaned
    return mapping


def market_index(user_dir: Path, force: bool = False) -> dict[str, Any]:
    """整理成可检索的插件清单（按两份缓存的路径 + mtime + TTL 缓存）。"""
    index_file = newest_cache(user_dir, "_custom-node-list.json")
    map_file = newest_cache(user_dir, "_extension-node-map.json")
    key = f"{index_file}|{_mtime(index_file)}|{map_file}|{_mtime(map_file)}"

    now = time.time()
    if not force and _STATE["key"] == key and _STATE["items"] and (now - _STATE["at"]) < CACHE_TTL_SECONDS:
        return _STATE

    payload = read_json(index_file)
    entries = payload.get("custom_nodes") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        entries = []

    node_map = _node_map(user_dir, map_file)
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or entry.get("name") or "").strip()
        if not title:
            continue
        files = entry.get("files")
        first_file = str(files[0]) if isinstance(files, list) and files else ""
        reference = str(entry.get("reference") or first_file).strip()
        repo = repo_key(reference) or repo_key(first_file)
        dedupe = (repo or title).lower()
        if dedupe in seen:
            continue
        seen.add(dedupe)
        nodes = node_map.get(repo, [])
        items.append(
            {
                "title": title,
                "author": str(entry.get("author") or "").strip(),
                "description": str(entry.get("description") or "").strip()[:DESCRIPTION_LIMIT],
                "repo": repo,
                "reference": reference,
                # 只有指向 GitHub 仓库的条目才给「安装」：gist / 网盘 / 非 GitHub 域名装了也跑不起来
                "installable": installable(reference),
                "nodes": nodes[:NODE_LIMIT],
                "node_count": len(nodes),
            }
        )
    items.sort(key=lambda item: item["title"].lower())
    _STATE.update(
        {
            "key": key,
            "at": now,
            "items": items,
            "sources": {
                "index": index_file.name if index_file else "",
                "map": map_file.name if map_file else "",
                "stamp": stamp(index_file),
                "map_stamp": stamp(map_file),
            },
        }
    )
    return _STATE


def _installed_lookup(installed: list[dict[str, Any]]) -> set[str]:
    lookup: set[str] = set()
    for plugin in installed or []:
        for value in (plugin.get("repo"), plugin.get("name"), plugin.get("directory")):
            if not value:
                continue
            text = str(value).lower()
            lookup.add(text)
            if text.endswith(".disabled"):
                lookup.add(text[: -len(".disabled")])
    return lookup


def plugin_market(
    user_dir: Path,
    installed: list[dict[str, Any]],
    keyword: str = "",
    node_search: bool = False,
    hide_installed: bool = False,
    sort: str = "title",
    order: str = "asc",
    offset: int = 0,
    limit: int = DEFAULT_PAGE,
) -> dict[str, Any]:
    """分页返回官方插件市场清单。

    6078 条一次性下发是 3MB JSON，界面会卡在解析与上万个 DOM 节点上；这里按页返回，
    过滤 / 排序仍作用在完整集合上，滚动到底再取下一页。
    """
    base = market_index(user_dir)
    items: list[dict[str, Any]] = base["items"]
    lookup = _installed_lookup(installed)

    rows: list[dict[str, Any]] = []
    needle = keyword.strip().lower()
    for item in items:
        repo = item["repo"]
        directory = repo.split("/")[-1].lower() if repo else ""
        is_installed = bool(
            (repo and repo.lower() in lookup)
            or item["title"].lower() in lookup
            or (directory and directory in lookup)
        )
        if hide_installed and is_installed:
            continue
        if needle:
            haystack: list[str] = [item["title"], item["author"], item["description"], repo]
            if node_search:
                haystack.extend(item["nodes"])
            if not any(needle in str(part).lower() for part in haystack if part):
                continue
        row = dict(item)
        row["installed"] = is_installed
        rows.append(row)

    reverse = order == "desc"
    if sort == "author":
        rows.sort(key=lambda row: (row["author"] or "~").lower(), reverse=reverse)
    else:
        rows.sort(key=lambda row: row["title"].lower(), reverse=reverse)

    total = len(rows)
    try:
        start = max(0, min(int(offset), total))
    except (TypeError, ValueError):
        start = 0
    # 0 与 None 是两种意思：None 用默认页，0 说明调用方算错了窗口，夹到 1 而不是悄悄放大成 300
    try:
        page = int(limit) if limit is not None else DEFAULT_PAGE
    except (TypeError, ValueError):
        page = DEFAULT_PAGE
    page = max(1, min(page, PAGE_LIMIT))
    window = rows[start : start + page]
    return {
        "items": window,
        "total": total,
        "all": len(items),
        "offset": start,
        "limit": page,
        "has_more": start + len(window) < total,
        "installed_count": len(installed or []),
        "source": base["sources"].get("index", ""),
        "stamp": base["sources"].get("stamp", ""),
        "node_map_stamp": base["sources"].get("map_stamp", ""),
        "message": ""
        if items
        else (
            "还没有 ComfyUI-Manager 的插件索引：先在管理器里刷新一次插件列表，"
            "这里会读 user/__manager/cache/custom-node-list.json"
        ),
    }
