from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse


COMFY_MANAGER_NODE_MAP_URL = "https://raw.githubusercontent.com/ltdrdata/ComfyUI-Manager/main/extension-node-map.json"
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
# 未认证的 GitHub 搜索接口只有 10 次/分钟，结果必须缓存，避免一次扫描把额度打光
GITHUB_SEARCH_CACHE_TTL = 600
GITHUB_SEARCH_FAILURE_TTL = 90
# 节点类型名里的通用词，去掉后剩下的才是可用于搜索的辨识词（DLSS5Settings → DLSS5）
NODE_NAME_STOPWORDS = frozenset(
    {
        "settings", "setting", "config", "option", "options", "node", "nodes", "loader", "load",
        "save", "saver", "image", "images", "img", "text", "video", "audio", "latent", "sampler",
        "sample", "sampling", "enhance", "enhancer", "enhancement", "upscale", "upscaler", "resize",
        "advanced", "control", "panel", "widget", "data", "input", "inputs", "output", "outputs",
        "util", "utils", "utility", "helper", "helpers", "simple", "basic", "custom", "comfy",
        "comfyui", "extension", "plugin", "pack", "suite", "toolkit", "tool", "tools", "manager",
        "preview", "detailer", "detail", "mask", "masks", "conditioning", "prompt", "encode",
        "decode", "encoder", "decoder", "model", "models", "clip", "vae", "sampler2",
    }
)
PROTECTED_DEPENDENCIES = {
    "torch",
    "torchvision",
    "torchaudio",
    "xformers",
    "triton",
    "onnxruntime",
    "onnxruntime-gpu",
}
FRONTEND_ONLY_NODE_HINTS = ("note", "markdown", "注释", "comment", "reroute")
# GitHub 加速镜像：都是「前缀 + GitHub 完整地址」，可以直接用于 git clone。
# 极狐（gitcode）的仓库路径带随机短码，无法由 owner/repo 推导，因此不在克隆镜像里。
MIRROR_CLONE_PREFIXES = {
    "github": "",
    "gh-proxy": "https://gh-proxy.com/",
    "qninq": "https://gh.qninq.cn/",
    "ghfast": "https://ghfast.top/",
    "llkk": "https://gh.llkk.cc/",
}
# 镜像把「仓库不存在」变成 401 时 git 会去调凭证助手，任务就永远停在 5%；
# 这里禁掉凭证助手，并给低速黑洞镜像一个放弃阈值（60 秒低于 1 KB/s 直接失败）。
GIT_SAFE_OPTIONS = [
    "-c", "credential.helper=",
    "-c", "http.lowSpeedLimit=1000",
    "-c", "http.lowSpeedTime=60",
]


def missing_node_types(node_types: Iterable[Any], registered: Iterable[str]) -> list[str]:
    known = set(registered)
    return sorted(
        {
            str(node_type).strip()
            for node_type in node_types
            if isinstance(node_type, str)
            and node_type.strip()
            and node_type not in known
            and not any(hint in node_type.lower() for hint in FRONTEND_ONLY_NODE_HINTS)
        },
        key=str.lower,
    )


def missing_workflow_node_types(nodes: Iterable[Any], registered: Iterable[str]) -> list[str]:
    return missing_node_types(
        (
            node.get("type")
            for node in nodes
            if isinstance(node, dict)
            and node.get("active") is not False
            and node.get("frontend_registered") is not True
        ),
        registered,
    )


def missing_workflow_node_packages(nodes: Iterable[Any], registered: Iterable[str]) -> list[dict[str, Any]]:
    missing = set(missing_workflow_node_types(nodes, registered))
    packages: dict[str, dict[str, Any]] = {}
    for node in nodes:
        if not isinstance(node, dict) or str(node.get("type") or "").strip() not in missing:
            continue
        node_type = str(node["type"]).strip()
        package_id = str(node.get("package_id") or "").strip()
        key = package_id.lower() if package_id else f"__unknown__:{node_type.lower()}"
        package = packages.setdefault(
            key,
            {
                "id": package_id or "__unknown__",
                "title": package_id or "未知包",
                "known": bool(package_id),
                "version": str(node.get("package_version") or "").strip(),
                "node_types": [],
                "node_ids": [],
                "count": 0,
            },
        )
        if node_type not in package["node_types"]:
            package["node_types"].append(node_type)
        node_id = node.get("id")
        if node_id is not None and str(node_id) not in package["node_ids"]:
            package["node_ids"].append(str(node_id))
        package["count"] += 1
    return sorted(packages.values(), key=lambda item: (not item["known"], item["title"].lower()))


def normalize_repo_url(value: str) -> str:
    url = value.strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    return url.lower()


def allowed_repo_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme == "https" and parsed.hostname == "github.com" and len(parsed.path.strip("/").split("/")) >= 2


def normalize_mirror(value: str) -> str:
    key = str(value or "").strip().lower()
    return key if key in MIRROR_CLONE_PREFIXES else "github"


def clone_url(repo_url: str, mirror: str = "") -> str:
    """把 GitHub 官方地址拼成镜像地址；镜像不支持（如极狐）时退回官方地址。"""
    prefix = MIRROR_CLONE_PREFIXES.get(normalize_mirror(mirror), "")
    if not prefix or not repo_url.startswith("https://github.com/"):
        return repo_url
    return f"{prefix}{repo_url}"


# 安装阶段固定为这五个名字：进度、失败归因、结果文案都按它对齐，界面不再自己猜“卡在哪一步”
STAGE_LABELS = {
    "resolve": "解析仓库",
    "clone": "克隆仓库",
    "deps": "依赖安装",
    "init": "校验插件结构",
    "reload": "加载到当前会话",
    "done": "完成",
}
# 这些是 ComfyUI 自己的目录名：插件落到同名目录会被当成内置模块，必须拒绝
RESERVED_INSTALL_DIR_NAMES = frozenset(
    {"models", "web", "custom_nodes", "comfyui", "comfy", "user", "input", "output", "temp", "notebooks"}
)


class InstallError(RuntimeError):
    """带阶段归因的安装失败：界面必须能说出“哪一步、为什么”，不能只给一句失败。"""

    def __init__(self, message: str, stage: str = "resolve", log_tail: str = "") -> None:
        super().__init__(message)
        self.stage = stage if stage in STAGE_LABELS else "resolve"
        self.log_tail = log_tail or "\n".join(str(message).splitlines()[-30:])

    @property
    def stage_label(self) -> str:
        return STAGE_LABELS[self.stage]


def repo_dir_name(repo_url: str) -> str:
    """从仓库地址推导插件目录名。

    `.git` 后缀只在这里去掉：以前直接拿 URL 末段当目录名，装
    ``https://github.com/owner/repo.git`` 会得到 ``custom_nodes/repo.git``，
    而 ComfyUI 按目录名 import，这个点号让模块名非法、插件永远加载不起来。
    """
    tail = urlparse(str(repo_url).strip().rstrip("/")).path.rstrip("/").rsplit("/", 1)[-1]
    if tail.lower().endswith(".git"):
        tail = tail[:-4]
    return re.sub(r'[\\/:*?"<>|]+', "-", tail).strip(" .-")


def resolve_target_dir(custom_nodes: Path, repo_url: str) -> Path:
    """把仓库地址收成一个安全的落盘目录：去点号、清洗非法字符、拒绝保留名与越界。"""
    name = repo_dir_name(repo_url)
    if not name:
        raise InstallError(f"无法从仓库地址推导目录名：{repo_url}", stage="resolve")
    if name.lower() in RESERVED_INSTALL_DIR_NAMES:
        raise InstallError(f"仓库名「{name}」与 ComfyUI 自身目录冲突，请换一个仓库或手动改名", stage="resolve")
    root = Path(os.path.realpath(custom_nodes))
    target = root / name
    if root not in target.parents:
        raise InstallError(f"目标目录越界：{target}", stage="resolve")
    if target.exists() and not target.is_dir():
        raise InstallError(f"同名文件已存在：{name}", stage="resolve")
    return target


def fix_legacy_git_dir(directory: Path | None) -> tuple[Path | None, str]:
    """把历史遗留的 ``X.git`` 目录改名回 ``X``，返回 ``(新路径, 原标题)``。

    老版本安装器把 `.git` 一起当成了目录名，这些目录还在用户机器上（插件一直是坏的）。
    再次安装同一仓库时它们会被 `_existing_repo` 找到，就地改名比让用户手动删更安全。
    """
    if directory is None or not directory.is_dir() or not directory.name.lower().endswith(".git"):
        return directory, ""
    stripped = directory.with_name(directory.name[:-4])
    if not stripped.name or stripped.exists():
        return directory, ""
    try:
        directory.rename(stripped)
    except OSError:
        return directory, ""
    return stripped, directory.name


def _split_identifier(value: str) -> list[str]:
    """把 DLSS5Settings / dlss5_settings / DLSS5-Settings 拆成词。"""
    spaced = re.sub(r"[^A-Za-z0-9]+", " ", value or "")
    raw: list[str] = []
    for chunk in spaced.split():
        raw.extend(re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]*|\d+|[a-z]+", chunk))
    # 型号数字要紧跟前一个词：DLSS5Settings → DLSS5，而不是 DLSS + 5
    merged: list[str] = []
    for part in raw:
        if part.isdigit() and merged:
            merged[-1] += part
        else:
            merged.append(part)
    return merged


def node_search_terms(node_type: str, package_id: str = "") -> list[str]:
    """从节点类型名 / 包名生成 GitHub 搜索词，去掉 Loader、Settings 这类通用词。

    ``DLSS5Settings`` → ``DLSS5``；``ComfyUI-DLSS5-Enhancer`` → ``DLSS5``。
    中文节点名拆不出辨识词时返回空列表（只能靠包名或手动搜索）。
    """
    terms: list[str] = []
    repo_name = package_id.strip().strip("/").rsplit("/", 1)[-1] if package_id else ""
    if repo_name.startswith("__") or repo_name.lower() in {"unknown", "none", "null"}:
        repo_name = ""
    if repo_name:
        # 包名本身就是仓库名，比节点类型名更可靠；有它就不再拿节点名多打一次搜索额度
        repo_tokens = [
            token for token in _split_identifier(repo_name)
            if token.lower() not in NODE_NAME_STOPWORDS and len(token) >= 3 and not token.isdigit()
        ]
        if repo_tokens:
            terms.append("".join(repo_tokens))
    if not terms:
        meaningful = [
            token for token in _split_identifier(node_type)
            if token.lower() not in NODE_NAME_STOPWORDS and len(token) >= 3 and not token.isdigit()
        ]
        if meaningful:
            terms.append(max(meaningful, key=len))
    return terms


def _repo_similarity(repo_full_name: str, term: str) -> float:
    """仓库名与搜索词的相似度，用于在搜索结果里给真正相关的仓库排前面。"""
    name = str(repo_full_name).rsplit("/", 1)[-1].lower()
    wanted = term.lower()
    if not wanted:
        return 0.0
    compact = name.replace("-", "").replace("_", "").replace(".", "")
    if compact == wanted:
        return 1.0
    if wanted in compact:
        # 命中片段之外如果都是 ComfyUI / Enhancer 这类通用词，说明就是目标仓库；
        # 不能按名字长度给分——短名（ComfyUI-DLSS5）会把真正的插件仓库挤下去。
        leftover = [token for token in _split_identifier(name) if token.lower() != wanted]
        generic = sum(1 for token in leftover if token.lower() in NODE_NAME_STOPWORDS)
        return 0.88 + 0.06 * (generic / max(len(leftover), 1))
    return SequenceMatcher(None, compact, wanted).ratio()


def rank_github_repos(
    items: Iterable[Any],
    term: str,
    *,
    limit: int = 5,
    min_score: float = 0.45,
) -> list[dict[str, Any]]:
    """把 GitHub 搜索接口的 items 整理成候选；只留与节点名确实相关的仓库。"""
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        repo_url = str(item.get("html_url") or "").rstrip("/")
        if not allowed_repo_url(repo_url):
            continue
        repo_id = "/".join(urlparse(repo_url).path.strip("/").split("/")[:2])
        if not repo_id or repo_id.lower() in seen:
            continue
        similarity = _repo_similarity(repo_id, term)
        description = str(item.get("description") or "")
        if similarity < min_score and term.lower() not in description.lower():
            continue
        seen.add(repo_id.lower())
        candidates.append(
            {
                "id": repo_id,
                "title": repo_id.rsplit("/", 1)[-1],
                "author": repo_id.split("/", 1)[0],
                "description": description or "GitHub 搜索结果（按节点名匹配）",
                "repo_url": repo_url,
                "confidence": round(0.6 + 0.35 * similarity, 3),
                "stars": int(item.get("stargazers_count") or 0),
                "updated_at": str(item.get("pushed_at") or ""),
                "reason": "github_search",
                "installable": False,
                "pip": [],
                "apt_dependency": [],
            }
        )
    candidates.sort(key=lambda item: (-item["confidence"], -item["stars"], item["id"].lower()))
    return candidates[:limit]


def github_fallback_candidates(
    package_id: str,
    node_type: str,
    node_map: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build installable candidates only from workflow or official-manager GitHub mappings."""
    candidates: dict[str, dict[str, Any]] = {}
    normalized_package = package_id.strip().strip("/")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", normalized_package):
        repo_url = f"https://github.com/{normalized_package}"
        candidates[normalize_repo_url(repo_url)] = {
            "id": normalized_package,
            "title": normalized_package,
            "author": normalized_package.split("/", 1)[0],
            "description": "工作流 aux_id 提供的 GitHub 插件仓库",
            "repo_url": repo_url,
            "confidence": 1.0,
            "reason": "workflow_package_github",
            "installable": True,
            "pip": [],
            "apt_dependency": [],
        }
    for repo_url, value in (node_map or {}).items():
        if (
            allowed_repo_url(str(repo_url))
            and isinstance(value, list)
            and value
            and isinstance(value[0], list)
            and node_type in value[0]
        ):
            normalized = normalize_repo_url(str(repo_url))
            parts = normalized.rsplit("/", 2)
            candidates[normalized] = {
                "id": "/".join(parts[-2:]),
                "title": parts[-1],
                "author": parts[-2],
                "description": "ComfyUI-Manager 官方节点映射提供的 GitHub 插件仓库",
                "repo_url": str(repo_url).rstrip("/"),
                "confidence": 0.99,
                "reason": "comfy_manager_github",
                "installable": True,
                "pip": [],
                "apt_dependency": [],
            }
    return sorted(candidates.values(), key=lambda item: (-item["confidence"], item["title"].lower()))


def _comfy_root(folder_paths_module: Any) -> Path:
    module_file = getattr(folder_paths_module, "__file__", None)
    if module_file:
        return Path(module_file).resolve().parent
    return Path(folder_paths_module.models_dir).resolve().parent


def custom_nodes_root(folder_paths_module: Any) -> Path:
    """``custom_nodes`` 的绝对路径，用于把激活请求钉在这一个目录里。"""
    return (_comfy_root(folder_paths_module) / "custom_nodes").resolve()


def resolve_activation_target(folder_paths_module: Any, raw_path: Any) -> tuple[Path | None, str]:
    """把前端传来的插件目录收敛成可以安全 ``load_custom_node`` 的目标。

    返回 ``(路径, 拒绝原因)``，路径合法时原因为空串。只接受 ``custom_nodes`` 的直接子目录、
    必须带 ``__init__.py``；救援模式落盘的 ``*.disabled`` 与嵌套目录一律拒绝，
    避免把任意路径塞给 importlib 执行。
    """
    root = custom_nodes_root(folder_paths_module)
    if not str(raw_path or "").strip():
        return None, "缺少插件目录"
    try:
        target = Path(str(raw_path)).expanduser().resolve()
    except OSError:
        return None, "插件目录无法解析"
    if target == root or root not in target.parents:
        return None, "插件目录不在 custom_nodes 下"
    if target.parent != root:
        return None, "只支持加载 custom_nodes 的一级插件目录"
    if target.name.endswith(".disabled"):
        return None, "救援模式落盘的插件是禁用状态，不能直接加载"
    if not target.is_dir():
        return None, "插件目录不存在"
    if not (target / "__init__.py").is_file():
        return None, "插件目录缺少 __init__.py，需要在 ComfyUI 启动时加载"
    return target, ""


def _launcher_preferences(root: Path) -> dict[str, Any]:
    path = root / ".launcher" / "preference.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _resolve_tool(root: Path, configured: str | None, fallback: str) -> str:
    if configured:
        path = (root / configured).resolve()
        if path.exists():
            return str(path)
    return fallback


def _resolve_python(root: Path, configured: str | None) -> str:
    candidates = [
        (root / configured).resolve() if configured else None,
        Path(sys.executable).resolve(),
        (root.parent / "python_embeded" / "python.exe").resolve(),
        (root / "venv" / "Scripts" / "python.exe").resolve(),
    ]
    portable_root = root.parent.resolve()
    for candidate in candidates:
        if candidate and candidate.exists() and (portable_root == candidate.parent or portable_root in candidate.parents):
            return str(candidate)
    return sys.executable


def _install_environment(root: Path) -> tuple[str, str, dict[str, str]]:
    preference = _launcher_preferences(root)
    expert = preference.get("expert_settings") or {}
    network = preference.get("network_preference") or {}
    python = _resolve_python(root, expert.get("python_path_override"))
    git = _resolve_tool(root, expert.get("git_path_override"), shutil.which("git") or "git")
    env = os.environ.copy()
    # 仓库不存在 / 镜像返回 401 时，git 会去调 credential-manager 等输入，任务就永远停在 5%。
    # 关掉终端提示与交互式凭证助手，让 git 立刻失败并把真实错误回给界面。
    env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
    proxy = str(network.get("proxy_address") or "").strip()
    if proxy and not _proxy_available(proxy):
        proxy = _windows_proxy()
    if proxy and network.get("proxy_env"):
        env.update({"HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy, "https_proxy": proxy})
    return python, git, env


def _proxy_available(value: str) -> bool:
    parsed = urlparse(value if "://" in value else f"http://{value}")
    try:
        with socket.create_connection((parsed.hostname or "", parsed.port or 80), timeout=1):
            return True
    except OSError:
        return False


def _windows_proxy() -> str:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
        return f"http://{server}" if enabled and server else ""
    except (ImportError, OSError):
        return ""


def _run(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: int = 900,
    allow_failure: bool = False,
    on_line: Callable[[str], None] | None = None,
) -> str:
    """执行命令并逐行回调。

    git / pip 都是长时间命令（克隆 + 装依赖常见几分钟），装插件时必须在运行中就能看到进度，
    所以这里不用 subprocess.run，改成边读输出边回调；超时由看门狗线程负责终止。
    """
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines: list[str] = []
    timed_out = threading.Event()

    def _watch() -> None:
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out.set()
            process.kill()

    watcher = threading.Thread(target=_watch, name="findmodels-install-timeout", daemon=True)
    watcher.start()
    try:
        stream = process.stdout
        if stream is not None:
            for raw in stream:
                line = raw.rstrip("\r\n")
                lines.append(line)
                if on_line is not None:
                    try:
                        on_line(line)
                    except Exception:  # noqa: BLE001 - 进度回调异常不能中断真正的安装
                        pass
    finally:
        if process.stdout is not None:
            process.stdout.close()
        watcher.join(timeout=5)
    if timed_out.is_set():
        raise subprocess.TimeoutExpired(command, timeout)
    output = "\n".join(lines).strip()
    if process.returncode and not allow_failure:
        # 一句 "Command failed: <exe>" 对排查毫无用处：既没退出码也没原因，用户只能看到
        # 一个路径。无输出退出通常意味着可执行文件根本起不来（PATH 指向的 git 不被当前
        # 环境接受、缺运行库、被杀软拦下），要把退出码和这个判断一起说清楚。
        detail = output or (
            f"命令没有任何输出就退出（退出码 {process.returncode}）：{command[0]}；"
            "可执行文件可能存在但无法在此环境运行（PATH 指向了不可用的 git / 缺少运行库 / 被安全软件拦截）"
        )
        raise RuntimeError(detail)
    return output


# git 在非 TTY 下只有加 --progress 才输出百分比；这里按阶段把真实百分比映射到总进度条
GIT_RECEIVING_RE = re.compile(r"Receiving objects:\s+(\d+)%")
GIT_DELTA_RE = re.compile(r"Resolving deltas:\s+(\d+)%")
# pip 每收集一个包输出一行 “Collecting xxx”，用它统计已处理包数（比凭空漂移的进度更可信）
PIP_COLLECT_RE = re.compile(r"^\s*Collecting\s+([A-Za-z0-9][A-Za-z0-9_.\-]*)")


def _would_install_packages(output: str) -> list[str]:
    """从 `pip install --dry-run` 的输出里读出待安装包名，作为安装阶段的百分比分母。

    实测格式只有一行 `Would install packaging-23.0 numpy-1.26.4`；老版本可能再带
    `(from -r ...)` 尾巴，这里一律在第一个括号处截断。
    """
    packages: list[str] = []
    for line in output.splitlines():
        text = line.strip()
        if not text.startswith("Would install "):
            continue
        body = text[len("Would install ") :]
        body = re.split(r"\s+\(", body, maxsplit=1)[0]
        packages.extend(part for part in body.split() if part)
    return packages


def progress_reporter(callback: Callable[[int, str], None] | None) -> Callable[[int, str], None]:
    """把上报包装成单调递增：git 的解包百分比回落、pip 的重复行都不会让进度条倒退。"""
    if callback is None:
        return lambda percent, message: None
    state = {"percent": -1, "message": ""}
    lock = threading.Lock()

    def _report(percent: int, message: str) -> None:
        value = max(0, min(100, int(percent)))
        with lock:
            if value < state["percent"] or (value == state["percent"] and message == state["message"]):
                return
            state["percent"] = value
            state["message"] = message
        callback(value, message)

    return _report



def _requirement_files(repo: Path) -> list[Path]:
    result = []
    queue = [repo / "requirements.txt"]
    visited = set()
    while queue:
        path = queue.pop(0).resolve()
        if path in visited or not path.is_file() or repo.resolve() not in path.parents:
            continue
        visited.add(path)
        result.append(path)
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith(("-r ", "--requirement ")):
                nested = line.split(maxsplit=1)[1].strip()
                queue.append(path.parent / nested)
    return result


def dependency_conflicts(repo: Path) -> list[str]:
    conflicts = []
    for path in _requirement_files(repo):
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(("-r ", "--requirement ")):
                continue
            if line.startswith("-") or ("://" in line and not line.startswith("git+https://github.com/")):
                conflicts.append(f"不安全或无法预检的依赖声明: {line}")
                continue
            package = re.split(r"[\s\[<>=!~;]", line, maxsplit=1)[0].lower().replace("_", "-")
            if package in PROTECTED_DEPENDENCIES and re.search(r"[<>=!~]", line):
                conflicts.append(f"插件要求修改核心运行依赖: {line}")
    return conflicts


def declared_dependency_conflicts(requirements: Iterable[Any]) -> list[str]:
    conflicts = []
    for value in requirements:
        line = str(value).strip()
        if not line:
            continue
        if line.startswith("-") or ("://" in line and not line.startswith("git+https://github.com/")):
            conflicts.append(f"不安全或无法预检的市场依赖声明: {line}")
            continue
        package = re.split(r"[\s\[<>=!~;]", line, maxsplit=1)[0].lower().replace("_", "-")
        if package in PROTECTED_DEPENDENCIES and re.search(r"[<>=!~]", line):
            conflicts.append(f"插件要求修改核心运行依赖: {line}")
    return conflicts


def _git_origin_url(directory: Path) -> str:
    """直接读 .git/config 里的 origin 地址。

    实测 custom_nodes 有 145 个目录时，逐个跑 `git remote get-url` 要 12.5 秒，
    安装进度会长时间停在 4% 像卡住；读配置文件是毫秒级。
    """
    try:
        text = (directory / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    in_origin = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_origin = line.replace(" ", "").lower() == '[remote"origin"]'
            continue
        if in_origin and line.lower().startswith("url"):
            return line.partition("=")[2].strip()
    return ""


def _github_repo_from_remote(remote: str) -> str:
    """把 origin 地址收成 ``owner/repo``（只认 GitHub），用于「同一仓库」比对。

    保留仓库名的原始大小写（界面要照原样显示），比对时再统一转小写——
    ``Owner/Repo`` 与 ``owner/repo`` 是同一个仓库，不能因为大小写又克隆一份。
    """
    text = str(remote or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.hostname not in {"github.com", "www.github.com"}:
        return ""
    tail = parsed.path.strip("/")
    parts = [part for part in tail.split("/") if part]
    if len(parts) < 2:
        return ""
    return f"{parts[0]}/{parts[1].removesuffix('.git')}"


def _existing_repo(
    custom_nodes: Path,
    repo_url: str,
    git: str,
    env: dict[str, str],
    on_scan: Callable[[int, int], None] | None = None,
) -> Path | None:
    wanted = normalize_repo_url(repo_url)
    try:
        directories = [directory for directory in custom_nodes.iterdir() if directory.is_dir()]
    except OSError:
        return None
    total = len(directories)
    for index, directory in enumerate(directories, start=1):
        if on_scan is not None:
            on_scan(index, total)
        if not (directory / ".git").exists():
            continue
        remote = _git_origin_url(directory)
        if not remote:
            # .git 是文件（worktree / submodule）或 config 读不出来时，才退回 git 命令
            try:
                remote = _run([git, "remote", "get-url", "origin"], directory, env, timeout=30)
            except RuntimeError:
                continue
        if normalize_repo_url(remote) == wanted:
            return directory
    return None


# 目录名里明确的「副本」痕迹：X-main（GitHub 压缩包解压）、X - 副本（Windows 复制）、
# X (1)、X_old、X-copy 等。只认这些，不剥普通数字后缀——ComfyUI-Flux-2 与 ComfyUI-Flux-3
# 是两个不同插件，误判比漏判更烦人。
_DUPLICATE_SUFFIX_PATTERN = re.compile(
    r"(?:[\s_\-]*副本|[\s_\-]*copy|[\s_\-]*backup|[\s_\-]*bak|[\s_\-]*old"
    r"|[\s_\-]*main|[\s_\-]*master|[\s_\-]*\(\d+\))$",
    re.IGNORECASE,
)


def duplicate_name_key(name: str) -> str:
    """把同一份插件的多种落盘形态归一到同一个键。

    ``X`` / ``X.git`` / ``X.disabled`` / ``X-main`` / ``X - 副本`` / ``X (1)`` 都算同一份插件：
    这些正是重复安装、解压压缩包、手工改名后最常见的目录名差异。
    """
    key = str(name or "").strip().lower()
    for suffix in (".disabled", ".git"):
        if key.endswith(suffix):
            key = key[: -len(suffix)]
    previous = None
    while previous != key:
        previous = key
        key = _DUPLICATE_SUFFIX_PATTERN.sub("", key)
    return key.strip(" ._-")


def duplicate_plugin_groups(plugins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 custom_nodes 里指向同一份插件的多个目录聚成组。

    两条判据：目录名归一后相同、``.git/config`` 里的 origin 指向同一个 GitHub 仓库。
    两者任一命中即视为重复（同名目录换了源的也算，因为它仍然会把同一批节点注册两遍）。

    返回空列表表示没有重复；每组带 ``directories``（真实目录名，含 ``.disabled`` 后缀）、
    ``kind`` 与 ``reason``，界面直接拿去渲染，不再二次推导。
    """
    parent = list(range(len(plugins)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left, right = find(left), find(right)
        if left != right:
            parent[max(left, right)] = min(left, right)

    by_name: dict[str, int] = {}
    by_repo: dict[str, int] = {}
    for index, plugin in enumerate(plugins):
        name_key = duplicate_name_key(plugin.get("name", ""))
        if name_key:
            union(index, by_name.setdefault(name_key, index))
        repo = str(plugin.get("repo") or "").lower()
        if repo:
            union(index, by_repo.setdefault(repo, index))

    buckets: dict[int, list[dict[str, Any]]] = {}
    for index, plugin in enumerate(plugins):
        buckets.setdefault(find(index), []).append(plugin)

    groups: list[dict[str, Any]] = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        repos = sorted({str(item.get("repo")) for item in members if item.get("repo")})
        name_keys = {duplicate_name_key(item.get("name", "")) for item in members}
        # 仓库地址大小写不敏感：owner/Repo 与 Owner/repo 是同一个仓库
        same_repo = len({repo.lower() for repo in repos}) == 1 and all(item.get("repo") for item in members)
        if same_repo:
            kind = "同一仓库"
            label = next(str(item.get("repo")) for item in members if item.get("repo"))
            reason = "多个目录指向同一个 GitHub 仓库"
        elif len(name_keys) == 1:
            kind, label = "同名目录", str(members[0].get("name") or "")
            reason = "目录重名，相当于同一插件装了两份"
        else:
            kind, label = "交叉重复", str(members[0].get("name") or "")
            reason = "目录名与仓库地址互相重叠"
        groups.append(
            {
                "key": f"{kind}:{label.lower()}",
                "kind": kind,
                "label": label,
                "reason": reason,
                "directories": [str(item.get("directory") or "") for item in members],
                "plugins": [
                    {
                        "name": item.get("name", ""),
                        "directory": item.get("directory", ""),
                        "repo": item.get("repo", ""),
                        "disabled": bool(item.get("disabled")),
                    }
                    for item in members
                ],
            }
        )
    groups.sort(key=lambda item: (item["kind"], str(item["label"]).lower()))
    return groups


def installed_plugins(folder_paths_module: Any) -> dict[str, Any]:
    """列出 custom_nodes 下已经落盘的插件目录（含 ``*.disabled``）。

    界面上的「屏蔽已安装插件」靠这份清单判断：工作流缺的节点包其实已经克隆到本地、
    只是还没重启 / 加载失败时，勾上就先把它们从缺失列表里藏起来。
    """
    root = _comfy_root(folder_paths_module)
    custom_nodes = root / "custom_nodes"
    try:
        directories = sorted(
            (path for path in custom_nodes.iterdir() if path.is_dir()),
            key=lambda path: path.name.lower(),
        )
    except OSError:
        directories = []
    plugins: list[dict[str, Any]] = []
    for directory in directories:
        directory_name = directory.name
        if directory_name.startswith(".") or directory_name == "__pycache__":
            continue
        disabled = directory_name.endswith(".disabled")
        name = directory_name[: -len(".disabled")] if disabled else directory_name
        # 老版本安装器留下的 X.git 目录：按真实插件名显示，用户才不会以为是两个插件
        if name.lower().endswith(".git"):
            name = name[:-4]
        if not name or name.startswith("."):
            continue
        repo = _github_repo_from_remote(_git_origin_url(directory))
        plugins.append(
            {
                "name": name,
                "directory": directory_name,
                "path": str(directory),
                "repo": repo,
                "disabled": disabled,
            }
        )
    duplicates = duplicate_plugin_groups(plugins)
    return {
        "root": str(custom_nodes),
        "plugins": plugins,
        "count": len(plugins),
        "disabled_count": sum(1 for plugin in plugins if plugin["disabled"]),
        # 重复节点：同一插件落成了多个目录，会把同一批节点注册两遍
        "duplicates": duplicates,
        "duplicate_count": len(duplicates),
    }


def install_conflicts(folder_paths_module: Any, candidate: dict[str, Any]) -> dict[str, Any]:
    """安装前预检：这次安装会不会在 ``custom_nodes`` 里再造出一份重复节点。

    三条判据都算撞车：

    1. 同一个 GitHub 仓库已经装在别的目录里（再克隆一份 = 同一批节点注册两遍）；
    2. 推导出来的目录名已被占用（同名目录，哪怕它指向另一个仓库）；
    3. 目录名的各种变体已经在场（``X-main`` / ``X - 副本`` / ``X (1)``），再加一份只会更乱。

    返回的 ``blocking`` 为真时安装必须停下来问用户，不能静默 pull / 覆盖——这里只做判定，
    不改动任何目录；真正的改名备份发生在用户确认覆盖之后的 ``install_plugin`` 里。
    """
    repo_url = str(candidate.get("repo_url") or "").strip()
    target_name = repo_dir_name(repo_url)
    if not target_name:
        raise InstallError(f"无法从仓库地址推导目录名：{repo_url}", stage="resolve")
    display_repo = _github_repo_from_remote(repo_url)
    wanted_repo = display_repo.lower()
    name_key = duplicate_name_key(target_name)
    conflicts: list[dict[str, Any]] = []
    for plugin in installed_plugins(folder_paths_module)["plugins"]:
        same_repo = bool(wanted_repo) and str(plugin.get("repo") or "").lower() == wanted_repo
        same_name = bool(name_key) and duplicate_name_key(plugin.get("name", "")) == name_key
        if not (same_repo or same_name):
            continue
        conflicts.append(
            {
                "name": plugin.get("name", ""),
                "directory": plugin.get("directory", ""),
                "path": plugin.get("path", ""),
                "repo": plugin.get("repo", ""),
                "disabled": bool(plugin.get("disabled")),
                "kind": "同一仓库" if same_repo else "同名目录",
                # 同名不同源：覆盖安装要换成本次仓库的代码，旧目录只能备份后让位。
                # 老版本留下的 X.git 目录其实还是同一份插件（会就地改名后继续用），不算「换源」。
                "replaces_dir": (
                    same_name
                    and not same_repo
                    and not str(plugin.get("directory") or "").lower().endswith(".git")
                ),
            }
        )
    conflicts.sort(key=lambda item: (item["kind"], str(item["name"]).lower()))
    return {
        "repo_url": repo_url,
        "dir_name": target_name,
        "repo": display_repo,
        "blocking": bool(conflicts),
        "conflicts": conflicts,
        "count": len(conflicts),
    }


def duplicate_install_text(check: dict[str, Any]) -> str:
    """把预检结果写成一句人能读的失败原因（接口直接调用安装时用）。"""
    conflicts = check.get("conflicts") or []
    if not conflicts:
        return ""
    names = "、".join(str(item.get("directory") or item.get("name")) for item in conflicts[:4])
    more = f" 等 {len(conflicts)} 个目录" if len(conflicts) > 4 else ""
    return (
        f"重复安装已阻止：custom_nodes 里已有这个插件（{names}{more}）。"
        "确认覆盖请点「覆盖安装」，否则不会新建任何目录。"
    )


def _backup_duplicate_dir(directory: Path) -> str:
    """覆盖安装前把旧目录改名成不会被加载的备份。

    ``X`` → ``X.replaced-20261128-183000.disabled``：ComfyUI 只跳过 ``.disabled`` 结尾的目录，
    备份留在原地既不注册节点、也方便用户确认新版本没问题后手动删掉或改回来。
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = directory.name[:-len(".disabled")] if directory.name.endswith(".disabled") else directory.name
    for attempt in range(1, 50):
        suffix = f".replaced-{stamp}" + (f"-{attempt}" if attempt > 1 else "") + ".disabled"
        target = directory.with_name(f"{base}{suffix}")
        if target.exists():
            continue
        try:
            directory.rename(target)
        except OSError as error:
            raise InstallError(f"无法备份旧目录 {directory.name}：{error}", stage="resolve") from error
        return target.name
    raise InstallError(f"无法备份旧目录 {directory.name}：同名备份已存在", stage="resolve")


_GIT_HASH_RE = re.compile(r"^[0-9a-f]{40,64}$", re.IGNORECASE)


def _git_head(directory: Path, git: str, env: dict[str, str]) -> str:
    """读取当前 HEAD；读不出来只返回空串，不影响安装主流程。"""
    try:
        head = _run(
            [git, "rev-parse", "HEAD"], directory, env, timeout=60, allow_failure=True
        ).strip()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return ""
    return head if _GIT_HASH_RE.match(head) else ""


def _brief_git_error(value: Any) -> str:
    lines = [line.strip() for line in str(value).splitlines() if line.strip()]
    return (lines[-1] if lines else str(value).strip())[:160]


def _rollback_failed_update(
    directory: Path,
    git: str,
    env: dict[str, str],
    old_head: str,
) -> str:
    """把成功 pull 过的插件退回更新前提交，不带走用户的未提交改动。

    必须用 ``git reset --keep``，不能用 ``--hard``：后者会把用户为插件打的本地补丁
    连同失败的安装一起抹掉。``--keep`` 遇到会覆盖未提交内容的情况自己拒绝，
    这时如实回报「自动回退失败」，绝不谎称磁盘已经恢复。
    """
    if not old_head:
        return ""
    current = _git_head(directory, git, env)
    if not current or current == old_head:
        return ""
    try:
        output = _run(
            [git, *GIT_SAFE_OPTIONS, "reset", "--keep", old_head],
            directory,
            env,
            timeout=120,
            allow_failure=True,
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        return f"自动回退失败：{_brief_git_error(error)}"
    if _git_head(directory, git, env) != old_head:
        return f"自动回退失败：{_brief_git_error(output) or 'git reset --keep 被拒绝，当前提交未变'}"
    return f"已将 Git 回退到 {old_head[:7]}（本地未提交改动保留）"


def install_plugin(
    folder_paths_module: Any,
    candidate: dict[str, Any],
    install_dependencies: bool = True,
    progress: Callable[[int, str], None] | None = None,
    mirror: str = "",
    rescue: bool = False,
    stage_hook: Callable[[str], None] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """安装 / 更新一个自定义节点包。

    `progress(percent, message)` 会在每个阶段回调：克隆阶段是 git 自报的真实百分比，
    依赖阶段按 `pip install --dry-run` 预检出的包数折算，因此界面上的百分比有实际依据。
    `stage_hook(stage)` 同步告知当前阶段（resolve/clone/deps/init），失败时异常上带同一个阶段名。

    `mirror` 指定克隆走哪个 GitHub 加速镜像（克隆成功后再把 origin 改回官方地址，
    这样后续更新与「是否已安装」的判断仍然按官方仓库对齐）。
    `rescue`（救援模式）只拉代码：不装依赖、不跑 install.py，新克隆的插件以
    ``<目录名>.disabled`` 落盘，避免把本来就起不来的环境再弄坏。
    `overwrite` 必须是用户在「确认安装」弹窗里点过「覆盖安装」：没有它，一旦 `custom_nodes`
    里已经有同一插件（同仓库或同目录名），这里直接抛错停下——静默再克隆一份就是把同一批
    节点注册两遍，正是重复节点的来源。
    """
    started = time.time()
    report = progress_reporter(progress)
    stage = {"name": "resolve"}

    def enter(name: str) -> None:
        stage["name"] = name
        if stage_hook is not None:
            try:
                stage_hook(name)
            except Exception:  # noqa: BLE001 - 阶段回调只用于展示，不能影响安装
                pass

    if rescue:
        install_dependencies = False
    enter("resolve")
    report(2, "正在准备安装环境")
    repo_url = str(candidate.get("repo_url") or "")
    if not candidate.get("installable") or not allowed_repo_url(repo_url):
        raise InstallError(
            "只允许安装工作流 aux_id、ComfyUI-Manager 官方映射或用户指定的 GitHub 插件", stage="resolve"
        )

    declared = candidate.get("pip") or []
    if install_dependencies:
        # 先用市场元数据做一次廉价预检，避免克隆几百兆之后才发现依赖不可接受
        early_conflicts = declared_dependency_conflicts(declared)
        if candidate.get("apt_dependency"):
            early_conflicts.append("插件需要系统级 apt 依赖，当前 Windows 环境无法安全自动安装")
        if early_conflicts:
            raise InstallError("\n".join(early_conflicts), stage="resolve")

    FETCH_START, FETCH_END = 5.0, 58.0
    DEPS_START, DEPS_END = 62.0, 86.0

    root = _comfy_root(folder_paths_module)
    custom_nodes = root / "custom_nodes"
    python, git, env = _install_environment(root)
    report(4, "正在检查是否已安装同一仓库")
    # 先判重：没有用户在弹窗里确认「覆盖安装」，就不允许动 custom_nodes（连 git pull 都不做，
    # 因为 pull 完同样会让用户搞不清自己装的是哪一份）
    conflict_check = install_conflicts(folder_paths_module, candidate)
    if conflict_check["blocking"] and not overwrite:
        raise InstallError(duplicate_install_text(conflict_check), stage="resolve")

    def _scan_progress(index: int, total: int) -> None:
        # 只在目录很多时给出细粒度提示，避免刷屏
        if total > 40 and index % 20 and index != total:
            return
        report(4 + min(1.0, 2.0 * index / max(total, 1)), f"正在检查已安装插件（{index}/{total}）")

    found = _existing_repo(custom_nodes, repo_url, git, env, on_scan=_scan_progress)
    # 老版本留下的 X.git 目录：改名回 X 后再当“已安装”处理，避免又克隆一份
    existing, renamed_from = fix_legacy_git_dir(found)
    installed_path = existing
    action = "updated" if existing else "installed"
    temp_path: Path | None = None
    target: Path | None = None
    install_py_ran = False
    # 用户确认覆盖后，被顶掉的旧目录（同名不同源）改名成 .disabled 备份的目录名
    replaced_from = ""
    # 只对「同一仓库原地 pull 成功」的情况做回退：新克隆失败有 finally 清临时目录，
    # 这里的 HEAD 变更才是真正需要收尾的副作用。
    rollback: dict[str, Any] = {"head": "", "eligible": False}

    def _roll_back_if_needed() -> str:
        if not rollback["eligible"] or existing is None:
            return ""
        return _rollback_failed_update(existing, git, env, str(rollback["head"]))

    try:
        if existing:
            enter("clone")
            rollback["head"] = _git_head(existing, git, env)
            report(FETCH_START, "已安装过同一仓库，正在更新（git pull --ff-only）")

            def _update_line(line: str) -> None:
                match = GIT_RECEIVING_RE.search(line)
                if match:
                    percent = int(match.group(1))
                    report(FETCH_START + (FETCH_END - FETCH_START) * percent / 100, f"正在更新仓库：{percent}%")

            _run([git, *GIT_SAFE_OPTIONS, "pull", "--ff-only", "--progress"], existing, env, on_line=_update_line)
            rollback["eligible"] = True
            repo = existing
        else:
            target = resolve_target_dir(custom_nodes, repo_url)
            if target.exists():
                if not overwrite:
                    raise InstallError(
                        f"重复安装已阻止：目录 {target.name} 已存在（不是同一个仓库）。"
                        "确认覆盖请点「覆盖安装」",
                        stage="resolve",
                    )
                # 同名不同源：旧代码先改名成 .disabled 备份，再把本次仓库放进去
                replaced_from = _backup_duplicate_dir(target)
            enter("clone")
            temp_path = Path(tempfile.mkdtemp(prefix=".findmodels-install-", dir=custom_nodes))
            report(FETCH_START, "正在克隆仓库")

            def _clone_line(line: str) -> None:
                match = GIT_RECEIVING_RE.search(line)
                if match:
                    percent = int(match.group(1))
                    # 接收对象占这一段的前 90%，剩下 10% 留给解包 / 检出
                    report(FETCH_START + (FETCH_END - FETCH_START) * 0.9 * percent / 100, f"正在克隆仓库：{percent}%")
                    return
                match = GIT_DELTA_RE.search(line)
                if match:
                    percent = int(match.group(1))
                    report(FETCH_START + (FETCH_END - FETCH_START) * (0.9 + 0.1 * percent / 100), f"正在解包仓库：{percent}%")

            source = clone_url(repo_url, mirror)
            if source != repo_url:
                report(FETCH_START, f"正在通过镜像克隆仓库：{source.split('/')[2]}")
            _run(
                [git, *GIT_SAFE_OPTIONS, "clone", "--depth", "1", "--progress", source, str(temp_path)],
                custom_nodes,
                env,
                on_line=_clone_line,
            )
            if source != repo_url:
                # 镜像地址只用于下载；origin 必须指回官方，否则“已安装”判断和后续更新都会失效
                _run(
                    [git, "remote", "set-url", "origin", repo_url],
                    temp_path,
                    env,
                    timeout=60,
                    allow_failure=True,
                )
            repo = temp_path
        report(FETCH_END, "仓库已就绪")

        enter("deps")
        report(59, "正在检查 requirements.txt 与依赖声明")
        conflicts = dependency_conflicts(repo) + declared_dependency_conflicts(declared) if install_dependencies else []
        if install_dependencies and candidate.get("apt_dependency"):
            conflicts.append("插件需要系统级 apt 依赖，当前 Windows 环境无法安全自动安装")
        if conflicts:
            raise InstallError("\n".join(conflicts), stage="deps")
        requirements = _requirement_files(repo)
        conflicts_before = set()
        if install_dependencies:
            report(61, "正在记录安装前的环境基线（pip check）")
            conflicts_before = set(
                _run([python, "-m", "pip", "check"], repo, env, allow_failure=True).splitlines()
            )
            plans: list[tuple[list[str], list[str]]] = []
            planned_total = 0
            report(62, "正在预检依赖（pip install --dry-run）")
            for requirement in requirements:
                output = _run([python, "-m", "pip", "install", "--dry-run", "-r", str(requirement)], repo, env)
                packages = _would_install_packages(output)
                plans.append((["-r", str(requirement)], packages))
                planned_total += len(packages)
            if declared:
                output = _run([python, "-m", "pip", "install", "--dry-run", *map(str, declared)], repo, env)
                packages = _would_install_packages(output)
                plans.append(([*map(str, declared)], packages))
                planned_total += len(packages)
            installed_names: set[str] = set()
            for index, (arguments, packages) in enumerate(plans, start=1):
                group = f"第 {index}/{len(plans)} 组"
                report(
                    DEPS_START,
                    f"正在安装依赖（{group}，共 {planned_total} 个包）" if planned_total else f"正在安装依赖（{group}）",
                )

                def _pip_line(line: str, group: str = group) -> None:
                    match = PIP_COLLECT_RE.match(line)
                    if not match:
                        return
                    name = match.group(1).lower().replace("_", "-")
                    if name in installed_names:
                        return
                    installed_names.add(name)
                    done = len(installed_names)
                    denominator = max(planned_total, done)
                    report(
                        DEPS_START + (DEPS_END - DEPS_START) * min(1.0, done / denominator),
                        f"正在安装依赖 {done}/{denominator}：{match.group(1)}",
                    )

                _run([python, "-m", "pip", "install", *arguments], repo, env, on_line=_pip_line)
            report(DEPS_END, "依赖已安装")
        if install_dependencies and (repo / "install.py").is_file():
            report(87, "正在运行插件自带安装脚本 install.py")
            # install.py 常见是下载权重或编译扩展，给到 300 秒；超时按依赖阶段失败处理
            _run([python, "install.py"], repo, env, timeout=300)
            install_py_ran = True
            report(92, "install.py 执行完成")
        conflicts_after = (
            set(_run([python, "-m", "pip", "check"], repo, env, allow_failure=True).splitlines())
            if install_dependencies else conflicts_before
        )
        report(95, "正在复核依赖一致性（pip check）")
        new_conflicts = sorted(conflicts_after - conflicts_before)
        if new_conflicts:
            raise InstallError(
                "安装依赖后发现新的环境冲突，插件未启用：\n" + "\n".join(new_conflicts), stage="deps"
            )

        enter("init")
        report(96, "正在校验插件结构")
        if not (repo / "__init__.py").is_file() and not any(repo.glob("*.py")):
            # 目录里连一个 .py 都没有：ComfyUI 启动时也加载不了，装进去只会变成“装了但还是缺节点”
            raise InstallError(
                "不是有效节点包：仓库里没有 __init__.py，也没有任何 .py 文件", stage="init"
            )

        if temp_path and target:
            # 救援模式：新克隆的插件带着 .disabled 后缀落盘，ComfyUI 不会加载它，
            # 用户可以之后再手动改名启用（先把启动问题排查清楚）。
            final_target = custom_nodes / f"{target.name}.disabled" if rescue else target
            if final_target.exists():
                # 上一次救援留下的同名 .disabled：覆盖安装要先把旧的挪成备份，不能直接 replace
                if not overwrite:
                    raise InstallError(
                        f"重复安装已阻止：目录 {final_target.name} 已存在。确认覆盖请点「覆盖安装」",
                        stage="resolve",
                    )
                replaced_from = replaced_from or _backup_duplicate_dir(final_target)
            report(98, "正在放置插件目录（救援模式：以禁用状态落盘）" if rescue else "正在启用插件目录")
            temp_path.replace(final_target)
            installed_path = final_target
            temp_path = None
        report(100, "完成")
        duration = round(time.time() - started, 1)
        return {
            "action": action,
            "title": candidate.get("title"),
            "path": str(installed_path),
            "dir_name": (installed_path.name.removesuffix(".disabled") if installed_path else ""),
            "renamed_from": renamed_from,
            "replaced_from": replaced_from,
            # 覆盖安装只处理其中一个目录：其余同名 / 同仓库目录仍在，界面要提示用户去清
            "duplicate_left": max(0, int(conflict_check["count"]) - 1),
            "conflicts": conflict_check["conflicts"],
            "stage": "init",
            "duration": duration,
            "dependencies": len(requirements) if install_dependencies else 0,
            "dependencies_skipped": not install_dependencies,
            "install_py": install_py_ran,
            "existing_conflicts": sorted(conflicts_before),
            "new_conflicts": new_conflicts,
            "pip_check": "No new broken requirements found." if not new_conflicts else "\n".join(new_conflicts),
            "mirror": normalize_mirror(mirror),
            "rescue": bool(rescue),
            "disabled": bool(rescue and installed_path is not None and installed_path.name.endswith(".disabled")),
            "restart_required": not rescue,
        }
    except InstallError as error:
        note = _roll_back_if_needed()
        if not note:
            raise
        raise InstallError(
            f"{error}\n{note}", stage=error.stage, log_tail=f"{error.log_tail}\n{note}".strip()
        ) from error
    except subprocess.TimeoutExpired as error:
        note = _roll_back_if_needed()
        message = f"命令执行超时：{' '.join(map(str, error.cmd or []))}"
        raise InstallError(f"{message}\n{note}" if note else message, stage=stage["name"]) from error
    except RuntimeError as error:
        # git / pip 的原始输出原样带上，界面才能说清“哪一步、为什么失败”
        note = _roll_back_if_needed()
        message = str(error)
        raise InstallError(f"{message}\n{note}" if note else message, stage=stage["name"]) from error
    finally:
        if temp_path and temp_path.exists():
            shutil.rmtree(temp_path, ignore_errors=True)
