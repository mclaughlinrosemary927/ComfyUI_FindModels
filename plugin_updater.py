"""custom_nodes 里 Git 插件的扫描、更新、版本切换与停用（改名）。

设计取舍：

1. **只做快进**。插件目录里可能有用户自己改过的文件，``git reset --hard`` 会静默丢掉这些改动，
   所以本地有未提交修改时一律跳过并把原因报给界面，由用户自己决定怎么处理。
2. **卸载 = 改名成 ``X.disabled``**。与插件安装器的命名约定一致：ComfyUI 启动时不加载它，
   但文件一个都不删，改回原名即可恢复。
3. **扫描不跑 git 子进程**。custom_nodes 有一百多个目录时逐个 ``git log`` 要十几秒，界面会
   卡在「正在读取」上。首屏只读 ``.git`` 里的文本文件（HEAD / refs / packed-refs）拿提交哈希，
   需要问远端的「更新日期 / 是否有更新」交给后台任务按需补，界面先显示「未知」。
4. **不更新自己**。正在运行的插件更新自己会在进程里留下半新半旧的模块，只在界面上标出来并跳过。
5. **检查并发，写入串行**。「是否有更新」是 138 次 ``git fetch``，时间几乎全花在等网络往返上，
   所以检查按 ``CHECK_CONCURRENCY`` 路并发跑；更新/切换/停用会写盘、装依赖、合并，仍然一个接一个，
   避免抢同一个仓库的 ``index.lock``。并发下每条命令仍是独立子进程，只共享只读的 ``env``。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .node_installer import (
    GIT_SAFE_OPTIONS,
    MIRROR_CLONE_PREFIXES,
    _comfy_root,
    _git_origin_url,
    _github_repo_from_remote,
    _install_environment,
    _run,
    clone_url,
    normalize_mirror,
)

# 任务保留时长：界面轮询走到终点后就不再需要，但用户可能切走页签再回来，留半小时够用
# 每个插件随清单下发的节点名条数上限（搜索与 tooltip 用，不是全量统计）
NODE_NAME_LIMIT = 200
JOB_TTL_SECONDS = 1800
JOB_ACTIVE_STATUSES = {"queued", "running"}
GIT_TIMEOUT = 180
PIP_TIMEOUT = 900
# 「检查更新」原来是一个 for 循环里逐个 git fetch：138 个插件排队跑 5 分钟，
# 其中 90% 的时间在等 DNS / TCP / TLS / 协议往返，本地 CPU 与磁盘几乎空闲。
# fetch 是纯 I/O 等待，天然可并发；8 路是实测拐点（再高会被系统代理与 GitHub 限流拖慢）。
CHECK_CONCURRENCY = 8
SELF_PACKAGE = "ComfyUI_FindModels"
# 「切换版本」列表的提交上限：22 个版本够用，但有的插件有一两千个提交，
# 全量塞进一个 JSON 既慢又没人会往下翻。超出时后端回 truncated=True，界面说明「仅显示最近 N 个」。
VERSION_LOG_LIMIT = 200
# 文件名里的中文 / 空格在默认 core.quotepath=true 下会被写成 "\346\217\220..." 转义串，
# 既没法回填到界面（用户看到的是乱码），也没法再喂回 git 做逐文件比对。
# 凡是有路径输出的命令统一关掉 quotepath。
_PATH_SAFE_OPTIONS = [*GIT_SAFE_OPTIONS, "-c", "core.quotepath=false"]
# status 取值与界面文案的对应关系（界面按 code 决定颜色，文案由后端给，避免两边各写一套）
STATUS_LABELS = {
    "unknown": "未知",
    "latest": "最新",
    "update": "可更新",
    "ahead": "本地领先",
    "dirty": "有改动",
    # 1.49.5：判定被挡住时，仓库的真实状态无法可靠给出（本地改动 / 同名未跟踪文件
    # 都会让「装不装得上」变成未知），统一报「未知」而不是编一个具体结论。
    "blocked": "未知",
    "error": "失败",
    "disabled": "已停用",
    "self": "自身",
    "busy": "进行中",
}
# 判定不出来的情况只有一个显示词：行状态、底部提示、结果文案共用同一字面量，
# 避免三处各写一遍之后又漂成三种说法。
UNKNOWN_TEXT = "未知"

_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# .git 文本解析：只读文件，毫秒级
# ---------------------------------------------------------------------------


def _resolve_git_dir(directory: Path) -> Path | None:
    """``.git`` 可能是目录，也可能是 worktree / submodule 里的 ``gitdir:`` 指针文件。"""
    git_path = directory / ".git"
    if git_path.is_dir():
        return git_path
    if git_path.is_file():
        try:
            text = git_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if text.lower().startswith("gitdir:"):
            target = text.split(":", 1)[1].strip()
            candidate = Path(target)
            if not candidate.is_absolute():
                candidate = (directory / candidate).resolve()
            return candidate if candidate.exists() else None
    return None


def _read_packed_ref(git_dir: Path, ref: str) -> str:
    try:
        text = (git_dir / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "^")):
            continue
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[1].strip() == ref:
            return parts[0].strip()
    return ""


def _read_ref(git_dir: Path, ref: str) -> str:
    try:
        value = (git_dir / ref).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        value = ""
    if value and re.fullmatch(r"[0-9a-fA-F]{4,64}", value):
        return value
    # 打包过的仓库（clone 之后跑过 gc）refs 只在 packed-refs 里
    return _read_packed_ref(git_dir, ref)


def _head_state(git_dir: Path) -> tuple[str, str]:
    """返回 ``(分支名, 完整提交哈希)``；detached HEAD 时分支名为空。"""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "", ""
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        branch = ref.rsplit("/", 1)[-1] if ref.startswith("refs/heads/") else ref
        return branch, _read_ref(git_dir, ref)
    return "", head if re.fullmatch(r"[0-9a-fA-F]{7,64}", head) else ""


def _short(hash_value: str) -> str:
    return hash_value[:7] if hash_value else ""


def _requirements_path(directory: Path) -> Path | None:
    for name in ("requirements.txt", "requirements-dev.txt"):
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _local_entry(directory: Path) -> dict[str, Any] | None:
    """单个目录的本地状态：不联网、不跑 git。"""
    directory_name = directory.name
    if directory_name.startswith(".") or directory_name == "__pycache__":
        return None
    disabled = directory_name.lower().endswith(".disabled")
    name = directory_name[: -len(".disabled")] if disabled else directory_name
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not name or name.startswith("."):
        return None
    git_dir = _resolve_git_dir(directory)
    branch, head = _head_state(git_dir) if git_dir else ("", "")
    remote = _git_origin_url(directory)
    repo = _github_repo_from_remote(remote)
    url = f"https://github.com/{repo}" if repo else ""
    return {
        "name": name,
        "directory": directory_name,
        "path": str(directory),
        "git": bool(git_dir),
        "repo": repo,
        "url": url,
        "remote": remote,
        "branch": branch,
        "version": _short(head),
        "date": "",
        "status": "disabled" if disabled else ("unknown" if git_dir else "unknown"),
        "status_text": "已停用" if disabled else "未知",
        "disabled": disabled,
        "requirements": bool(_requirements_path(directory)),
        "self": name == SELF_PACKAGE,
        # 本地领先 / 落后 / 脏标记都只有问过 git 才知道，先留空
        "behind": 0,
        "ahead": 0,
        # 还没检查过远端：has_update 必须为 None，不能默认 False
        # （默认 False 会让「仅显示有更新」在未检查时把整张表清空，看起来像筛选坏了）
        "has_update": None,
        "checked": False,
        "message": "",
        "dirty_files": [],
    }


def list_plugins(
    folder_paths_module: Any,
    node_index: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """列出 custom_nodes 下全部插件目录及本地 Git 信息（首屏用，纯文件读取）。

    ``node_index`` 是「插件目录名 -> 该目录注册到 ComfyUI 的节点类型」，由调用方从
    运行中的 ``NODE_CLASS_MAPPINGS`` 反查后传入：本模块不 import ComfyUI 的节点树，
    保持可单测。界面用它实现「按节点名搜插件」。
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
    plugins = [entry for entry in (_local_entry(path) for path in directories) if entry]
    index = node_index or {}
    for plugin in plugins:
        if plugin["self"]:
            plugin["status"] = "self"
            plugin["status_text"] = "自身"
        names = [str(item) for item in (index.get(plugin["directory"]) or [])]
        # 节点名只用于搜索与 tooltip：上限挡住个别插件注册上千个节点把回包撑大
        plugin["nodes"] = names[:NODE_NAME_LIMIT]
        plugin["node_count"] = len(names)
    return {
        "root": str(custom_nodes),
        "plugins": plugins,
        "count": len(plugins),
        "git_count": sum(1 for plugin in plugins if plugin["git"]),
        "disabled_count": sum(1 for plugin in plugins if plugin["disabled"]),
        "requirements_count": sum(1 for plugin in plugins if plugin["requirements"]),
    }


# ---------------------------------------------------------------------------
# 目录定位：所有写操作都必须先过这一关，避免把任意路径当插件目录
# ---------------------------------------------------------------------------


def resolve_plugin_dir(folder_paths_module: Any, directory_name: str) -> Path:
    root = (_comfy_root(folder_paths_module) / "custom_nodes").resolve()
    raw = str(directory_name or "").strip()
    if not raw or raw in {".", ".."} or "/" in raw or "\\" in raw:
        raise ValueError("插件目录名不合法")
    candidate = (root / raw).resolve()
    if candidate.parent != root:
        raise ValueError("只允许操作 custom_nodes 的一级目录")
    if not candidate.is_dir():
        raise ValueError(f"插件目录不存在：{raw}")
    return candidate


# ---------------------------------------------------------------------------
# git 操作
# ---------------------------------------------------------------------------


def _upstream_ref(directory: Path, git: str, env: dict[str, str], branch: str) -> str:
    """找到可比较的远端引用：优先跟踪分支，其次 ``origin/<当前分支>``。"""
    output = _run(
        [git, *GIT_SAFE_OPTIONS, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        directory,
        env,
        timeout=30,
        allow_failure=True,
    ).strip()
    if output and "/" in output:
        return output.splitlines()[-1].strip()
    if branch:
        return f"origin/{branch}"
    return "origin/HEAD"


def _counts(directory: Path, git: str, env: dict[str, str], upstream: str) -> tuple[int, int]:
    output = _run(
        [git, *GIT_SAFE_OPTIONS, "rev-list", "--left-right", "--count", f"HEAD...{upstream}"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    ).strip()
    parts = output.split()
    if len(parts) != 2:
        return 0, 0
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except ValueError:
        return 0, 0
    return ahead, behind


def _upstream_counts(
    directory: Path,
    git: str,
    env: dict[str, str],
    branch: str,
    explicit: str = "",
) -> tuple[str, int, int]:
    """一次调用拿到 ``(上游引用, ahead, behind)``。

    ``rev-parse @{u}`` 和 ``rev-list`` 本来是两条 git 命令，每启动一次 Windows 进程
    就要 30~60ms，138 个插件白扔十几秒。``rev-list`` 自己就能解析 ``@{u}``，所以合并
    成一次；只有跟踪分支不存在时才多试一个候选（顺序与 ``_upstream_ref`` 一致：
    跟踪分支 → ``origin/<当前分支>`` → ``origin/HEAD``）。
    """
    if explicit:
        candidates = [explicit]
    else:
        candidates = ["@{u}"]
        if branch:
            candidates.append(f"origin/{branch}")
        candidates.append("origin/HEAD")
    for candidate in candidates:
        output = _run(
            [git, *GIT_SAFE_OPTIONS, "rev-list", "--left-right", "--count", f"HEAD...{candidate}"],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        ).strip()
        parts = output.split()
        if len(parts) != 2:
            continue
        try:
            ahead, behind = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        # 只用于展示/日志，不再为了拿真实名字多跑一个 rev-parse。
        upstream = f"origin/{branch}" if candidate == "@{u}" and branch else candidate
        return upstream, ahead, behind
    return "", 0, 0


def _commit_meta(directory: Path, git: str, env: dict[str, str]) -> tuple[str, str]:
    """``(短哈希, 提交日期)``，一次调用取完。"""
    output = _run(
        [git, *GIT_SAFE_OPTIONS, "log", "-1", "--format=%h|%cd", "--date=format:%Y-%m-%d %H:%M"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    ).strip()
    if "|" in output:
        short, _, date = output.partition("|")
        return short.strip(), date.strip()
    return "", ""


def _dirty_files(directory: Path, git: str, env: dict[str, str]) -> list[str]:
    """列出「被本地改动过的跟踪文件」；未跟踪文件不算（插件运行时产物常落在那里）。

    只取路径，用来两件事：① 更新后告诉用户保留了多少本地改动；
    ② 合并被拒时把具体文件摆出来，而不是一句「有改动，已跳过」。

    这里刻意**不解析 ``status --porcelain``**：``_run`` 会对整段输出做 ``.strip()``，
    porcelain 第一行的状态位前导空格因此被吃掉，``" M __init__.py"`` 变成
    ``"M __init__.py"``，再按固定偏移 ``line[3:]`` 切就得到 ``"_init__.py"``——
    界面把不存在的文件名摆给用户，照着清理必然找不到。改成两次 ``diff --name-only``
    只取路径，既没有状态位宽度问题，也不受首行被 strip 影响。
    """
    files: list[str] = []
    for args in (["diff", "--name-only"], ["diff", "--cached", "--name-only"]):
        output = _run(
            [git, *_PATH_SAFE_OPTIONS, *args],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        )
        for raw in output.splitlines():
            name = raw.strip().strip('"')
            if name and name not in files:
                files.append(name)
    return files


def _is_dirty(directory: Path, git: str, env: dict[str, str]) -> bool:
    return bool(_dirty_files(directory, git, env))


def _untracked_files(directory: Path, git: str, env: dict[str, str]) -> set[str]:
    """列出「Git 没跟踪、也没被 .gitignore 忽略」的文件，路径统一成正斜杠。

    ``_dirty_files`` 有意排除未跟踪文件（插件运行时产物都落在那里），
    但 ``git merge`` 拒绝快进的理由里未跟踪文件同样算数：两边判据不一致，
    就会把「覆盖安装留下的同名副本」误报成「本地有未提交改动」。
    """
    output = _run(
        [git, *_PATH_SAFE_OPTIONS, "ls-files", "--others", "--exclude-standard"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    )
    return {line.strip().replace("\\", "/") for line in output.splitlines() if line.strip()}


_CONFLICT_HEADER_RE = re.compile(
    r"(would be overwritten by merge|following untracked working tree files would be|"
    r"local changes to the following files would be overwritten|not uptodate\.\s*Cannot merge)",
    re.IGNORECASE,
)
# 单文件形态把路径直接写在报错行里，例如
#   error: Untracked working tree file 'py/utils_graph.py' would be overwritten by merge.
#   error: Entry 'py/utils_graph.py' not uptodate. Cannot merge.
# 只在标题行里抠引号内的路径，多文件形态仍然是后面缩进的列表。
_INLINE_PATH_RE = re.compile(r"'([^']+)'|\"([^\"]+)\"")


def _conflict_files(output: str) -> list[str]:
    """从 git 的拒绝输出里抠出被挡住的文件名。

    git 的格式是「一行 error: … would be overwritten by merge:」后面跟若干缩进的路径，
    直到空行或「Please …」为止。这里不做整体依赖，只按缩进收，收不到就返回空。
    """
    files: list[str] = []
    collecting = False
    for raw in output.splitlines():
        line = raw.rstrip()
        if _CONFLICT_HEADER_RE.search(line):
            inline = [quoted or double for quoted, double in _INLINE_PATH_RE.findall(line)]
            if inline:
                files.extend(item.strip() for item in inline if item.strip())
            collecting = True
            continue
        if not collecting:
            continue
        if not line.strip():
            collecting = False
            continue
        if line.startswith(("\t", " ")):
            files.append(line.strip().strip('"'))
            continue
        collecting = False
    return files


def _conflict_detail(local_hits: list[str], untracked_hits: list[str], limit: int = 4) -> str:
    """把两类被挡住的文件分开列，谁都不许被另一类挤掉。

    ``git merge`` 一次能报出两类：先 ``Your local changes to the following files...``
    再 ``The following untracked working tree files...``。原先 ``conflicts[:6]`` 按原始
    顺序截断，前几个名额被本地改动占满，屏幕上就只剩「commit or stash」那一半：
    用户照做清理完，再次更新仍然被未跟踪文件挡住，而提示里连文件名都不见了
    （本机 ``Goohaitools-comfyui`` 正是 5 个本地改动 + 2 个上游新增同名文件）。
    """
    def describe(names: list[str]) -> str:
        shown = names[:limit]
        body = "、".join(shown)
        if len(names) > len(shown):
            return f"{body} 等 {len(names)} 个"
        return body

    pieces: list[str] = []
    if local_hits:
        pieces.append(f"本地改动 {describe(local_hits)}")
    if untracked_hits:
        pieces.append(f"未跟踪同名 {describe(untracked_hits)}")
    return "；".join(pieces) or "未能定位具体文件"


def _last_line(text: str) -> str:
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    return lines[-1][:220] if lines else ""


def _fetch(
    directory: Path,
    git: str,
    env: dict[str, str],
    mirror: str,
    remote: str,
    branch: str,
) -> str:
    """拉远端对象；返回这次要用来比较的引用名。

    镜像前缀只对 GitHub 官方地址有意义，``clone_url`` 已经处理了「镜像不支持就退回官方」。
    指定分支时必须把它抓成 ``origin/<branch>`` 而不是落到 ``FETCH_HEAD``：
    FETCH_HEAD 只会指向远端默认分支，接到非默认分支上会把另一条线合进来。
    """
    prefix = MIRROR_CLONE_PREFIXES.get(normalize_mirror(mirror), "")
    if prefix and remote.startswith("https://github.com/"):
        target = clone_url(remote, mirror)
        refspec = (
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
            if branch
            else "+refs/heads/*:refs/remotes/origin/*"
        )
        _run(
            [git, *GIT_SAFE_OPTIONS, "fetch", "--prune", "--quiet", target, refspec],
            directory,
            env,
            timeout=GIT_TIMEOUT,
            allow_failure=False,
        )
        return f"origin/{branch}" if branch else ""
    _run(
        [git, *GIT_SAFE_OPTIONS, "fetch", "--prune", "--quiet", "origin"],
        directory,
        env,
        timeout=GIT_TIMEOUT,
        allow_failure=False,
    )
    return ""


def _check_one(
    directory: Path,
    entry: dict[str, Any],
    git: str,
    env: dict[str, str],
    mirror: str,
) -> dict[str, Any]:
    """查这一个插件的远端状态。返回可直接合并进列表的字段。

    ``has_update`` 是「仅显示有更新」唯一该信的字段：它只由 ``behind`` 决定，
    和行里的状态胶囊、批量选择、批量更新共用同一个判据，避免三处各判一套。
    """
    remote = str(entry.get("remote") or "")
    if not remote:
        return {"status": "error", "status_text": "无远端", "message": "该目录没有 origin 远端地址", "checked": True}
    # 并发跑 status 时谁都不需要写 index 缓存，关掉可选锁既省一次写盘也避免抢锁。
    env = dict(env, GIT_OPTIONAL_LOCKS="0")
    branch = str(entry.get("branch") or "")
    explicit = _fetch(directory, git, env, mirror, remote, branch)
    upstream, ahead, behind = _upstream_counts(directory, git, env, branch, explicit)
    short, date = _commit_meta(directory, git, env)
    files = _dirty_files(directory, git, env)
    # 状态列只放一个短词：落后多少个提交、有多少本地改动都属于细节，
    # 一律由 ``behind`` / ``dirty_files`` 字段带走，交给行 tooltip 和详细模式展示。
    if behind > 0:
        status, text = "update", "有更新"
    elif ahead > 0:
        status, text = "ahead", "本地领先"
    else:
        status, text = "latest", "最新"
    return {
        "status": status,
        "status_text": text,
        "version": short or entry.get("version", ""),
        "date": date,
        "behind": behind,
        "ahead": ahead,
        "has_update": behind > 0,
        "checked": True,
        "message": "",
        "upstream": upstream,
        "dirty_files": files[:12],
    }


def _pip_install(directory: Path, python: str, env: dict[str, str], requirement: Path) -> str:
    output = _run(
        [python, "-m", "pip", "install", "-r", str(requirement)],
        directory,
        env,
        timeout=PIP_TIMEOUT,
        allow_failure=True,
    )
    tail = [line for line in output.splitlines() if line.strip()][-1:] or [""]
    return tail[0][:160]


_MERGE_HASH_RE = re.compile(r"^[0-9a-f]{40,64}$")


def _merge_ff(directory: Path, git: str, env: dict[str, str], upstream: str) -> None:
    """快进到 ``upstream``；被拒绝时抛 ``RuntimeError``，输出里是 git 的原话。"""
    _run(
        [git, *_PATH_SAFE_OPTIONS, "merge", "--ff-only", upstream],
        directory,
        env,
        timeout=GIT_TIMEOUT,
        allow_failure=False,
    )


def _salvage_untracked(
    directory: Path,
    git: str,
    env: dict[str, str],
    upstream: str,
    names: list[str],
    backup: Path,
) -> list[str]:
    """把「未跟踪、且与上游目标版本逐字节相同」的同名文件挪进 ``backup``，返回挪动的名字。

    ``git merge --ff-only`` 判未跟踪文件时**只看路径在不在，不看内容**，所以覆盖安装
    或手工解压留下的同名副本会让快进永远失败——本机 ``audio-separation-nodes-comfyui``
    就是 15 个未跟踪文件全部与上游同内容，被误判成「本地冲突」卡了整整一个版本。
    这类文件合并后会被写成同一份字节，挪开零损失；内容不同的一个都不动。

    注意是**挪**不是删：万一挪完合并仍被别的文件（真正的本地改动）挡住，
    调用方要用 ``_restore_salvage`` 把它们原样放回，磁盘不能因为一次失败的尝试少文件。
    """
    if not names or not upstream:
        return []
    untracked = _untracked_files(directory, git, env)
    moved: list[str] = []
    for raw in names:
        rel = raw.replace("\\", "/").strip()
        if rel.startswith("./"):  # 只削掉真正的当前目录前缀，别动点开头的目录
            rel = rel[2:]
        if not rel or rel not in untracked:
            continue
        local = _run(
            [git, *_PATH_SAFE_OPTIONS, "hash-object", "--", rel],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        ).strip()
        remote = _run(
            [git, *_PATH_SAFE_OPTIONS, "rev-parse", "--verify", "--quiet", f"{upstream}:{rel}"],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        ).strip()
        if not _MERGE_HASH_RE.match(local) or local != remote:
            continue
        target = backup / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(directory / rel, target)
        except OSError:
            continue
        moved.append(rel)
    return moved


def _restore_salvage(directory: Path, backup: Path, names: list[str]) -> None:
    """把 ``_salvage_untracked`` 挪走的文件按原路径放回。"""
    for rel in names:
        source = backup / rel
        if not source.is_file():
            continue
        target = directory / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        except OSError:
            continue


def _drop_backup(backup: Path) -> None:
    """合并成功后才允许删备份；``backup`` 是本次新建的仓内临时目录。"""
    shutil.rmtree(backup, ignore_errors=True)


def _unmerged_files(directory: Path, git: str, env: dict[str, str]) -> list[str]:
    """``stash pop`` 之后仍然冲突的文件（index 里处于 unmerged 状态）。"""
    output = _run(
        [git, *_PATH_SAFE_OPTIONS, "diff", "--name-only", "--diff-filter=U"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    )
    return [line.strip() for line in output.splitlines() if line.strip()]


def _stash_listed(directory: Path, git: str, env: dict[str, str], label: str) -> bool:
    """stash 还在列表里 = ``pop`` 没成功（git 只有在干净应用后才 drop）。"""
    output = _run(
        [git, *_PATH_SAFE_OPTIONS, "stash", "list"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    )
    return label in output


def _preserve_and_update(
    directory: Path,
    git: str,
    env: dict[str, str],
    upstream: str,
    names: list[str],
) -> tuple[bool, str]:
    """把挡住快进的本地改动收进 stash，先让代码到最新，再尝试把改动重放回去。

    这是「用户点了更新就得更新成功」的最后一段路。前面的 ``_salvage_untracked`` 只能
    处理「未跟踪且与上游逐字节相同」的副本；剩下的是**真的本地改动**（本机 ``ComfyUI-Whisper``
    改了 ``apply_whisper.py`` 加 wav 保存、``ComfyUI-zhenzhen`` 重写了 ``__init__.py`` 的子进程管理），
    直接覆盖等于替用户删代码，原地卡住等于永远更新不了，两条路都不能走。

    流程：同内容副本照旧挪开 → 其余冲突文件 ``git stash push -u`` → 快进 → ``stash pop``。
    - ``pop`` 成功：本地改动已重放到新版本，工作区干净，返回 True。
    - ``pop`` 冲突：改动**完整留在 stash 里**（git 失败时不会 drop），冲突文件回退为上游版本
      以保证插件还能加载，返回 True 并在说明里给出 stash 名，用户可随时 ``git stash pop`` 手动合并。
    - 快进仍失败：``pop`` 复原 + 副本放回，磁盘恢复原状，返回 False 走原来的「更新受阻」。
    """
    targets = [name for name in dict.fromkeys(names) if name]
    if not targets or not upstream:
        return False, ""
    stamp = int(time.time() * 1000)
    label = f"fm-auto-{stamp}"
    git_dir = _resolve_git_dir(directory) or (directory / ".git")
    backup = git_dir / label
    moved = _salvage_untracked(directory, git, env, upstream, targets, backup)
    remaining = [name for name in targets if name not in moved]
    stashed = False
    if remaining:
        _run(
            [git, *_PATH_SAFE_OPTIONS, "stash", "push", "-u", "-m", label, "--", *remaining],
            directory,
            env,
            timeout=GIT_TIMEOUT,
            allow_failure=True,
        )
        stashed = _stash_listed(directory, git, env, label)
    try:
        _merge_ff(directory, git, env, upstream)
    except (RuntimeError, OSError):
        if stashed:
            _run(
                [git, *_PATH_SAFE_OPTIONS, "stash", "pop"],
                directory,
                env,
                timeout=GIT_TIMEOUT,
                allow_failure=True,
            )
        if moved:
            _restore_salvage(directory, backup, moved)
        _drop_backup(backup)
        return False, ""
    notes: list[str] = []
    if moved:
        _drop_backup(backup)
        notes.append(f"已清掉 {len(moved)} 个与上游完全相同的副本")
    if stashed:
        _run(
            [git, *_PATH_SAFE_OPTIONS, "stash", "pop"],
            directory,
            env,
            timeout=GIT_TIMEOUT,
            allow_failure=True,
        )
        if _stash_listed(directory, git, env, label):
            unmerged = _unmerged_files(directory, git, env)
            if unmerged:
                # 冲突标记会让插件直接加载失败，先回退到上游版本；用户版本仍在 stash 里。
                _run(
                    [git, *_PATH_SAFE_OPTIONS, "checkout", "HEAD", "--", *unmerged],
                    directory,
                    env,
                    timeout=GIT_TIMEOUT,
                    allow_failure=True,
                )
            notes.append(
                f"本地改动与上游冲突，已原样存入 stash「{label}」"
                f"（{len(unmerged)} 个冲突文件已回退为上游版本）"
                if unmerged
                else f"本地改动未能自动重放，已原样存入 stash「{label}」"
            )
            notes.append("需要时在该插件目录执行 git stash list / git stash pop 手动合并")
        else:
            notes.append("本地改动已重放到新版本")
    return True, "；".join(notes)


def _update_one(
    directory: Path,
    entry: dict[str, Any],
    git: str,
    env: dict[str, str],
    mirror: str,
    install_dependencies: bool,
    python: str,
    preserve_local: bool = False,
) -> dict[str, Any]:
    """快进一个插件。

    **不再「有本地改动就跳过」**——原来的写法让 16 个插件永远无法更新：
    它们在运行时改写自己仓库里的 `config.json`（LG_HotReload、Apt_Preset、mixlab 等都这样），
    `git status` 一脏就直接 return dirty，用户看到的就是「点了更新什么都没发生」。
    正确做法是把判断交给 git：`merge --ff-only` 只在「本地改动的文件正好也被上游改动」时拒绝，
    其余情况快进成功且本地改动原样保留。
    """
    remote = str(entry.get("remote") or "")
    if not remote:
        return {"status": "error", "status_text": "无远端", "message": "该目录没有 origin 远端地址"}
    dirty_before = _dirty_files(directory, git, env)
    try:
        explicit = _fetch(directory, git, env, mirror, remote, str(entry.get("branch") or ""))
    except (RuntimeError, OSError) as error:
        return {
            "status": "error",
            "status_text": "拉取失败",
            "message": _last_line(str(error)) or "git fetch 失败，检查网络 / 代理 / 远端地址",
        }
    branch = str(entry.get("branch") or "")
    upstream = explicit or _upstream_ref(directory, git, env, branch)
    ahead, behind = _counts(directory, git, env, upstream)
    if behind <= 0:
        short, date = _commit_meta(directory, git, env)
        return {
            "status": "latest",
            "status_text": "已是最新",
            "version": short or entry.get("version", ""),
            "date": date,
            "behind": 0,
            "ahead": ahead,
            "message": "远端没有新提交",
            "dirty_files": dirty_before[:12],
        }
    if not branch:
        return {
            "status": "error",
            "status_text": "分离 HEAD",
            "message": f"当前处于分离 HEAD（{upstream}），请先用「切换版本」切回分支再更新",
        }
    salvaged: list[str] = []
    backup: Path | None = None
    failure = ""
    try:
        _merge_ff(directory, git, env, upstream)
    except (RuntimeError, OSError) as error:
        failure = str(error)
        # 未跟踪同名文件多半是覆盖安装留下的副本：内容与上游一致时挪开再合并零损失。
        git_dir = _resolve_git_dir(directory) or (directory / ".git")
        backup = git_dir / f"fm-salvage-{int(time.time() * 1000)}"
        salvaged = _salvage_untracked(
            directory, git, env, upstream, _conflict_files(failure), backup
        )
        if salvaged:
            try:
                _merge_ff(directory, git, env, upstream)
                failure = ""
            except (RuntimeError, OSError) as retry_error:
                failure = str(retry_error)
    if failure:
        if salvaged and backup is not None:
            # 合并最终还是被别的文件挡住：把挪走的副本原样放回，用户的磁盘必须保持原状。
            _restore_salvage(directory, backup, salvaged)
            _drop_backup(backup)
        conflicts = _conflict_files(failure) or dirty_before
        if preserve_local:
            # 保留本地改动 = 先 stash 再快进再重放；插件能到最新，改动一分不丢。
            updated, note = _preserve_and_update(directory, git, env, upstream, conflicts)
            if updated:
                short, date = _commit_meta(directory, git, env)
                message = (
                    f"已从 {_short(str(entry.get('version') or '')) or '旧版本'} 快进到 {short}"
                    + (f" · {note}" if note else "")
                )
                requirement = _requirements_path(directory)
                if install_dependencies and requirement is not None:
                    pip_note = _pip_install(directory, python, env, requirement)
                    message += f" · 依赖已处理（{pip_note}）" if pip_note else " · 依赖已处理"
                return {
                    "status": "latest",
                    "status_text": "已更新",
                    "version": short,
                    "date": date,
                    "behind": 0,
                    "ahead": 0,
                    "message": message,
                    "dirty_files": _dirty_files(directory, git, env)[:12],
                }
        untracked = _untracked_files(directory, git, env)
        untracked_hits = list(
            dict.fromkeys(name for name in conflicts if name.replace("\\", "/") in untracked)
        )
        local_hits = list(
            dict.fromkeys(name for name in conflicts if name.replace("\\", "/") not in untracked)
        )
        detail = _conflict_detail(local_hits, untracked_hits)
        if untracked_hits and local_hits:
            reason = "mixed"
            headline = "这些文件一部分是本地未提交改动，一部分是 Git 没跟踪、上游这次也新增了同名文件："
        elif untracked_hits:
            reason = "untracked"
            headline = "这些文件 Git 没有跟踪，上游这次正好新增了同名文件，合并会覆盖它们："
        else:
            reason = "local"
            headline = "这些文件你本地有未提交改动，上游这次也改了它们："
        if reason == "untracked":
            hint = "内容与上游一致的副本会自动清掉；内容不同的必须先备份 / 挪走，或用「切换版本」跳到目标版本"
        else:
            hint = "先提交 / 备份 / 挪走它们，或用「切换版本」跳到目标版本后再更新"
        message = f"{headline}{detail}。{hint}"
        if salvaged:
            message = (
                f"已尝试挪开 {len(salvaged)} 个与上游完全相同的未跟踪副本，但仍被剩下这些挡住，"
                "已把它们原样放回。" + message
            )
        return {
            "status": "blocked",
            # 短词只说明结果，原因在 message 里。行仍带 behind > 0，所以「有更新」
            # 与红标都会保留：这次装不上不代表它已经是最新的。
            # 1.49.5：状态一律「未知」。这里能算出 behind，但「这次到底能不能装上」
            # 取决于本地改动与同名未跟踪文件，属于无法判定的部分，界面不该替用户下结论。
            "status_text": "未知",
            "message": message,
            "blocked_reason": reason,
            "behind": behind,
            "ahead": ahead,
            "conflict_files": conflicts[:12],
            "untracked_conflict_files": untracked_hits[:12],
            "dirty_files": dirty_before[:12],
        }
    if salvaged and backup is not None:
        _drop_backup(backup)
    short, date = _commit_meta(directory, git, env)
    message = f"已从 {_short(str(entry.get('version') or '')) or '旧版本'} 快进到 {short}"
    if salvaged:
        message += f" · 已清掉 {len(salvaged)} 个与上游完全相同的未跟踪副本"
    if dirty_before:
        message += f" · 本地改动 {len(dirty_before)} 个文件已保留"
    requirement = _requirements_path(directory)
    if install_dependencies and requirement is not None:
        note = _pip_install(directory, python, env, requirement)
        message += f" · 依赖已处理（{note}）" if note else " · 依赖已处理"
    return {
        "status": "latest",
        "status_text": "已更新",
        "version": short,
        "date": date,
        "behind": 0,
        "ahead": 0,
        "message": message,
        "dirty_files": dirty_before[:12],
    }


def _switch_one(
    directory: Path,
    entry: dict[str, Any],
    git: str,
    env: dict[str, str],
    ref: str,
) -> dict[str, Any]:
    target = str(ref or "").strip()
    if not target:
        return {"status": "error", "status_text": "缺少版本", "message": "请选择或填写要切换到的版本"}
    if _is_dirty(directory, git, env):
        return {
            "status": "blocked",
            "status_text": "本地改动挡住切换",
            "message": "插件目录里有未提交的修改，切换版本会覆盖它们；先提交 / 备份再切",
            "dirty_files": _dirty_files(directory, git, env)[:12],
        }
    _run(
        [git, *GIT_SAFE_OPTIONS, "fetch", "--tags", "--prune", "--quiet", "origin"],
        directory,
        env,
        timeout=GIT_TIMEOUT,
        allow_failure=True,
    )
    try:
        _run(
            [git, *GIT_SAFE_OPTIONS, "checkout", target],
            directory,
            env,
            timeout=GIT_TIMEOUT,
            allow_failure=False,
        )
    except RuntimeError as error:
        text = str(error).strip().splitlines()
        return {
            "status": "error",
            "status_text": "切换失败",
            "message": text[-1][:200] if text else "git checkout 失败",
        }
    short, date = _commit_meta(directory, git, env)
    git_dir = _resolve_git_dir(directory)
    branch = _head_state(git_dir)[0] if git_dir else ""
    return {
        "status": "unknown",
        "status_text": f"已切到 {target}",
        "version": short,
        "date": date,
        "branch": branch,
        "behind": 0,
        "ahead": 0,
        "message": f"已切换到 {target}（{short}）",
    }


def _disable_one(directory: Path) -> dict[str, Any]:
    """改名停用：不删任何文件，改回原名即可恢复。

    停用与卸载在这个约定里是同一件事（都靠 ``.disabled`` 后缀让 ComfyUI 不加载），
    所以对已经是 ``X.disabled`` 的目录必须**幂等成功**：回报「此前就已停用」并带上
    ``already``，由任务结束语汇总成真实结论。历史上这里只回一句 message，而 ``start_job``
    的卸载结束语写死「目录已改名为 .disabled」，于是「已停用插件点卸载」得到的是一句
    自相矛盾的假成功——界面没变化、磁盘没变化、结论却说改好了。
    """
    base = directory.name
    if base.lower().endswith(".disabled"):
        return {
            "status": "disabled",
            "status_text": "已停用",
            "already": True,
            "directory": base,
            "path": str(directory),
            "message": (
                f"{base} 此前已是停用状态（等同于已卸载），文件原样保留，"
                "改回不带 .disabled 的原名即可恢复"
            ),
        }
    target = directory.with_name(f"{base}.disabled")
    if target.exists():
        target = directory.with_name(f"{base}.disabled-{int(time.time())}")
    try:
        os.rename(directory, target)
    except OSError as error:
        return {"status": "error", "status_text": "卸载失败", "message": f"改名失败：{error}"}
    return {
        "status": "disabled",
        "status_text": "已停用",
        "already": False,
        "directory": target.name,
        "path": str(target),
        "message": f"已改名为 {target.name}（重启 ComfyUI 后不再加载，改回原名即可恢复）",
    }


def _rmtree_force(target: Path) -> None:
    """删目录；遇到只读文件先清只读位再重试。

    Windows 上 ``.git/objects/**`` 全是只读，直接 ``shutil.rmtree`` 会抛
    ``[WinError 5] 拒绝访问`` —— 探针实测就卡在第一个 object 上，结论报「删除失败」，
    用户看到的是「彻底删除也删不掉」。必须逐个清 ``S_IWRITE`` 后重试。
    """

    def _retry(func, path, _exc_info) -> None:
        try:
            os.chmod(path, stat.S_IWRITE)
        except OSError:
            pass
        func(path)

    try:
        shutil.rmtree(target, onexc=_retry)  # 3.12+
    except TypeError:  # pragma: no cover - 3.11 及更早
        shutil.rmtree(target, onerror=_retry)


def _size_text(size: int) -> str:
    """人看的容量：小于 1 MB 的插件写「0.0 MB」等于没说，按量级换单位。"""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


def _purge_one(directory: Path) -> dict[str, Any]:
    """彻底删除：真的把目录从磁盘上移除，而不是补一个 ``.disabled`` 后缀。

    ``_disable_one()`` 那条路只改名，文件一个都不会少——用户点十次「卸载」也看不到
    任何文件消失，于是判断成「卸载不掉 / 只停用了」。要真删必须走这里：先统计文件数
    与占用，再 ``shutil.rmtree``，并把释放空间写进结论，让用户能核对磁盘变化。
    """
    base = directory.name
    if SELF_PACKAGE.lower() in base.lower():
        return {
            "status": "error",
            "status_text": "拒绝删除",
            "directory": base,
            "path": str(directory),
            "message": "不能删除 FindModels 自身：它正在运行，删掉会当场打断模块导入",
        }
    # 联接点 / 符号链接在 resolve 阶段通常已被 resolve_plugin_dir 挡掉；这里再兜一层，
    # 避免 rmtree 顺着链接把 custom_nodes 之外的真实目录删掉。
    try:
        linked = directory.is_symlink() or directory.is_junction()
    except OSError:
        linked = False
    if linked:
        return {
            "status": "error",
            "status_text": "拒绝删除",
            "directory": base,
            "path": str(directory),
            "message": "该目录是符号链接 / 联接点，删除会连带真实目标，请在资源管理器里手工处理",
        }
    total_files = 0
    total_bytes = 0
    for item in directory.rglob("*"):
        try:
            if item.is_file():
                total_files += 1
                total_bytes += item.stat().st_size
        except OSError:
            continue
    try:
        _rmtree_force(directory)
    except OSError as error:
        return {
            "status": "error",
            "status_text": "删除失败",
            "directory": base,
            "path": str(directory),
            "message": f"删除目录失败：{error}",
        }
    freed = _size_text(total_bytes)
    return {
        "status": "purged",
        "status_text": "已删除",
        "directory": base,
        "path": str(directory),
        "files": total_files,
        "bytes": total_bytes,
        "message": f"已彻底删除 {base}：{total_files} 个文件，释放 {freed}",
    }


def _ref_decorations(raw: str) -> list[str]:
    """把 ``%D`` 的装饰串拆成干净的名字：``HEAD -> main, tag: v1.0`` → ``["main", "v1.0"]``。

    ``origin/HEAD -> origin/main`` 这种指针不是可切换的入口，直接丢掉；
    ``origin/main`` 与 ``main`` 在界面上是同一处，去重后只留一个。
    """
    names: list[str] = []
    for item in str(raw or "").split(","):
        name = item.strip()
        if not name:
            continue
        if name.startswith("tag: "):
            name = name[len("tag: ") :].strip()
        elif "->" in name:
            left, _, right = name.partition("->")
            # 「origin/HEAD -> origin/main」只是个远端指针，不是可切换的入口
            if left.strip().endswith("HEAD") and left.strip() != "HEAD":
                continue
            name = right.strip()
        name = name.removeprefix("origin/").strip()
        # 分离 HEAD 状态下 `%D` 会多出一个裸 HEAD，它不是引用名
        if name and name != "HEAD" and name not in names:
            names.append(name)
    return names


def _version_rows(
    directory: Path, git: str, env: dict[str, str], branch: str
) -> tuple[list[dict[str, Any]], int, bool]:
    """提交历史（新 → 旧），一行 = 一个可以 checkout 的版本。

    范围取 ``HEAD`` ∪ 上游：往上能回退到旧版本，往下也能看到上游还有哪些新版本——
    只取 ``HEAD`` 的话，落后时「想切到的那个新版本」根本不在列表里。
    用 ``%D`` 顺手把标签 / 分支装饰一起取回来，省掉再跑一次 ``for-each-ref`` 并把
    名字映射回提交的麻烦；``%x1f`` 作分隔符，提交标题里出现什么字符都不会串列。
    """
    revs = ["HEAD"]
    for candidate in (
        _run(
            [git, *GIT_SAFE_OPTIONS, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            directory,
            env,
            timeout=30,
            allow_failure=True,
        ).strip(),
        f"origin/{branch}" if branch else "",
        "origin/HEAD",
    ):
        name = str(candidate or "").strip().splitlines()
        rev = name[-1].strip() if name else ""
        if not rev or rev == "HEAD":
            continue
        if rev in revs:
            continue
        exists = _run(
            [git, *GIT_SAFE_OPTIONS, "rev-parse", "--verify", "--quiet", rev],
            directory,
            env,
            timeout=30,
            allow_failure=True,
        ).strip()
        if exists:
            revs.append(rev)
            break
    rows: list[dict[str, Any]] = []
    for line in _run(
        [
            git,
            *_PATH_SAFE_OPTIONS,
            "log",
            "--date=format:%Y-%m-%d %H:%M",
            "--pretty=format:%h\x1f%ad\x1f%s\x1f%D",
            f"-n{VERSION_LOG_LIMIT}",
            *revs,
        ],
        directory,
        env,
        timeout=90,
        allow_failure=True,
    ).splitlines():
        parts = line.split("\x1f")
        if len(parts) < 3 or not parts[0].strip():
            continue
        rows.append(
            {
                "id": parts[0].strip(),
                "date": parts[1].strip(),
                "subject": parts[2].strip(),
                "refs": _ref_decorations(parts[3] if len(parts) > 3 else ""),
            }
        )
    total_text = _run(
        [git, *GIT_SAFE_OPTIONS, "rev-list", "--count", *revs],
        directory,
        env,
        timeout=90,
        allow_failure=True,
    ).strip()
    total = int(total_text) if total_text.isdigit() else len(rows)
    return rows, total, total > len(rows)


def plugin_refs(folder_paths_module: Any, directory_name: str) -> dict[str, Any]:
    """列出可切换的版本：提交历史 + 标签 + 远端分支 + 当前分支。"""
    directory = resolve_plugin_dir(folder_paths_module, directory_name)
    root = _comfy_root(folder_paths_module)
    _, git, env = _install_environment(root)
    git_dir = _resolve_git_dir(directory)
    branch, head = _head_state(git_dir) if git_dir else ("", "")
    tags = [
        line.strip()
        for line in _run(
            [git, *GIT_SAFE_OPTIONS, "tag", "--list", "--sort=-creatordate"],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        ).splitlines()
        if line.strip()
    ][:40]
    branches = [
        line.strip().removeprefix("origin/")
        for line in _run(
            [git, *GIT_SAFE_OPTIONS, "branch", "-r", "--format=%(refname:short)"],
            directory,
            env,
            timeout=60,
            allow_failure=True,
        ).splitlines()
        if line.strip() and "HEAD" not in line
    ][:40]
    versions, total, truncated = _version_rows(directory, git, env, branch)
    return {
        "directory": directory.name,
        "branch": branch,
        "version": _short(head),
        "head": _short(head),
        "tags": tags,
        "branches": sorted(set(branches)),
        "versions": versions,
        "total": total,
        "truncated": truncated,
        "limit": VERSION_LOG_LIMIT,
    }


# ---------------------------------------------------------------------------
# 后台任务：git 网络操作动辄几十秒，前端 60 秒就超时，必须拆成「起任务 + 轮询」
# ---------------------------------------------------------------------------


def _purge_jobs() -> None:
    now = time.time()
    with _JOBS_LOCK:
        stale = [
            job_id
            for job_id, job in _JOBS.items()
            if job.get("status") not in JOB_ACTIVE_STATUSES
            and now - float(job.get("updated_at") or 0) > JOB_TTL_SECONDS
        ]
        for job_id in stale:
            _JOBS.pop(job_id, None)


def _snapshot(job: dict[str, Any]) -> dict[str, Any]:
    with _JOBS_LOCK:
        return {
            "id": job["id"],
            "kind": job["kind"],
            "status": job["status"],
            "progress": job["progress"],
            "message": job["message"],
            "note": job.get("note", ""),
            "total": job.get("total", 0),
            "done": job.get("done", 0),
            "results": {key: dict(value) for key, value in job.get("results", {}).items()},
            "log": list(job.get("log", []))[-12:],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
        }


def get_job(job_id: str) -> dict[str, Any] | None:
    _purge_jobs()
    job = _JOBS.get(job_id)
    return _snapshot(job) if job else None


def _set(job: dict[str, Any], **fields: Any) -> None:
    with _JOBS_LOCK:
        job.update(fields)
        job["updated_at"] = time.time()


def _log(job: dict[str, Any], line: str) -> None:
    with _JOBS_LOCK:
        job.setdefault("log", []).append(str(line)[:240])
        job["updated_at"] = time.time()


def _check_result_for(
    entry: dict[str, Any],
    git: str,
    env: dict[str, str],
    mirror: str,
) -> dict[str, Any]:
    """单个插件的检查结论。可在多个线程里并发调用（不共享可变状态）。

    刻意**不做结果缓存**：检查的语义是「远端此刻是什么状态」，缓存会让远端刚推的提交
    在 TTL 内看不见（回归脚本里「远端前进一个提交后必须立刻报可更新」当场就能抓到）。
    提速全部来自并发，不靠跳过网络。
    """
    directory = Path(str(entry["path"]))
    name = str(entry.get("name") or directory.name)
    if not (directory / ".git").exists():
        return {"status": "error", "status_text": "非 Git 目录", "message": "该插件不是 git 仓库，无法检查或更新"}
    if name == SELF_PACKAGE:
        return {"status": "self", "status_text": "自身", "message": "不更新正在运行的插件，请用安装器覆盖安装"}
    try:
        return _check_one(directory, entry, git, env, mirror)
    except (RuntimeError, OSError) as error:
        return {"status": "error", "status_text": "检查失败", "message": str(error)[:200]}


def _run_check_batch(
    job: dict[str, Any],
    entries: list[dict[str, Any]],
    git: str,
    env: dict[str, str],
    mirror: str,
) -> None:
    """并发检查一批插件。

    原来是一个 for 循环逐个 ``git fetch``：一次 fetch 0.4~3s，全程几乎都耗在等网络，
    138 个插件排队就是 5 分钟。这里换成固定大小线程池，每条命令仍在自己的子进程里跑，
    互不共享状态；进度、结果、日志的写入统一走 ``_JOBS_LOCK``，与 ``get_job`` 的快照互斥。
    """
    total = len(entries) or 1
    done = 0

    def _work(entry: dict[str, Any]) -> None:
        nonlocal done
        name = str(entry.get("name") or Path(str(entry["path"])).name)
        try:
            result = _check_result_for(entry, git, env, mirror)
        except Exception as error:  # noqa: BLE001 - 单行失败不能带崩整批
            result = {"status": "error", "status_text": "检查失败", "message": str(error)[:200]}
        with _JOBS_LOCK:
            job["results"][str(entry.get("directory") or name)] = dict(result)
            done += 1
            job.update(
                done=done,
                progress=round(100 * done / total),
                message=f"{name}（{done}/{total}）",
                updated_at=time.time(),
            )
            job.setdefault("log", []).append(
                f"{name}: {result.get('status_text', '')} {result.get('message', '')}".strip()[:240]
            )

    workers = max(1, min(CHECK_CONCURRENCY, len(entries)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fm-check") as pool:
        for _ in pool.map(_work, entries):
            pass


def _blocked_note(blocked_rows: list[dict[str, Any]]) -> str:
    """底部提示：凡是被挡住，一律只回「未知」，不再回放原因、计数与文件名。

    1.49.3 这里按 ``blocked_reason`` 分桶，报出「4 个有本地改动、1 个有同名未跟踪
    文件、1 个两者都有」。数字勉强自洽，但结论本身不可靠，界面也不该替用户下判断：

    * 同一行既可能有本地改动、又可能有同名未跟踪文件（``mixed``），归到哪一类都是猜；
    * 「自动 stash 保留本地改动」会在下一次更新时把这些文件搬走，屏幕上写的原因
      往往已经过期，用户照着提示去清理会发现自己什么都清不到；
    * 这句话长 40 多字，而状态栏右侧只有一块固定宽度，长句会溢出面板被裁掉
      （``.fm-pu-git`` 原来 ``flex: 0 0 auto``），用户连「为什么」都读不全。

    所以按统一规则收敛成两个字：未知。真正的明细仍然逐条写进 ``result["message"]``
    与任务日志（``job["log"]``），要排查时去那里看，不再占用界面位置。
    """
    if not blocked_rows:
        return ""
    return UNKNOWN_TEXT


def start_job(
    folder_paths_module: Any,
    kind: str,
    directory_names: list[str],
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """创建并在后台线程里跑一个插件维护任务，立刻返回任务快照。"""
    _purge_jobs()
    if kind not in {"check", "update", "switch", "uninstall", "purge"}:
        raise ValueError(f"不支持的任务类型：{kind}")
    options = dict(options or {})
    root = _comfy_root(folder_paths_module)
    custom_nodes = root / "custom_nodes"
    entries: list[dict[str, Any]] = []
    for name in directory_names:
        directory = resolve_plugin_dir(folder_paths_module, name)
        entry = _local_entry(directory) or {
            "name": directory.name,
            "directory": directory.name,
            "path": str(directory),
            "version": "",
            "remote": _git_origin_url(directory),
        }
        entries.append(entry)
    if not entries:
        raise ValueError("没有选中任何插件")

    job_id = uuid.uuid4().hex
    now = time.time()
    job: dict[str, Any] = {
        "id": job_id,
        "kind": kind,
        "status": "queued",
        "progress": 0,
        "message": "已加入队列",
        "note": "",
        "total": len(entries),
        "done": 0,
        "results": {},
        "log": [],
        "created_at": now,
        "updated_at": now,
    }
    with _JOBS_LOCK:
        _JOBS[job_id] = job

    def _run_job() -> None:
        _set(job, status="running", message="正在准备…")
        try:
            python, git, env = _install_environment(root)
            mirror = str(options.get("mirror") or "github")
            install_dependencies = bool(options.get("install_dependencies", True))
            # 默认开启：本地改动与上游撞车时先 stash 再快进，代码到最新且改动可恢复。
            preserve_local = bool(options.get("preserve_local", True))
            ref = str(options.get("ref") or "")
            if kind == "check":
                # 检查是纯网络等待，走并发；更新/切换/停用会写盘、装依赖、合并，
                # 一旦并发就会互相抢同一目录的 index.lock，必须保持串行。
                _run_check_batch(job, entries, git, env, mirror)
            else:
                for index, entry in enumerate(entries, start=1):
                    directory = Path(str(entry["path"]))
                    name = str(entry.get("name") or directory.name)
                    _set(job, message=f"{name}（{index}/{len(entries)}）")
                    if kind != "uninstall" and not (directory / ".git").exists():
                        result = {"status": "error", "status_text": "非 Git 目录", "message": "该插件不是 git 仓库，无法检查或更新"}
                    elif kind == "uninstall":
                        result = _disable_one(directory)
                    elif kind == "purge":
                        result = _purge_one(directory)
                    elif str(entry.get("name")) == SELF_PACKAGE:
                        result = {"status": "self", "status_text": "自身", "message": "不更新正在运行的插件，请用安装器覆盖安装"}
                    elif kind == "switch":
                        result = _switch_one(directory, entry, git, env, ref)
                    else:
                        try:
                            result = _update_one(
                                directory,
                                entry,
                                git,
                                env,
                                mirror,
                                install_dependencies,
                                python,
                                preserve_local,
                            )
                        except (RuntimeError, OSError) as error:
                            result = {"status": "error", "status_text": "更新失败", "message": str(error)[:200]}
                    with _JOBS_LOCK:
                        job["results"][str(entry.get("directory") or name)] = dict(result)
                    _log(job, f"{name}: {result.get('status_text', '')} {result.get('message', '')}".strip())
                    _set(job, done=index, progress=round(100 * index / len(entries)))
            # 结束语按任务类型给一句能被用户直接看懂的结论
            results = job.get("results", {})
            updated = sum(
                1
                for value in results.values()
                if "已更新" in str(value.get("status_text", ""))
            )
            blocked_rows = [value for value in results.values() if value.get("status") == "blocked"]
            blocked = len(blocked_rows)
            failed = sum(1 for value in results.values() if value.get("status") == "error")
            if kind == "update":
                if updated and not blocked and not failed:
                    note = "Git拉取成功（最新）"
                elif blocked:
                    note = _blocked_note(blocked_rows)
                elif failed:
                    note = "部分插件更新失败"
                else:
                    note = "没有需要更新的插件"
                parts = [f"成功 {updated} 个"]
                if blocked:
                    parts.append(f"受阻 {blocked} 个")
                if failed:
                    parts.append(f"失败 {failed} 个")
                message = "更新完成：" + "，".join(parts)
            elif kind == "check":
                pending = sum(1 for value in results.values() if value.get("status") == "update")
                if len(results) == 1:
                    # 单插件检查不能说「全部已是最新」——表里可能还有别的可更新行，
                    # 那句话会跟屏幕上的红字自相矛盾。只报这一个插件的结论。
                    only_name, only = next(iter(results.items()))
                    if only.get("status") == "update":
                        note = f"有更新：落后 {only.get('behind')} 个提交"
                        message = f"{only_name}：有更新"
                    else:
                        note = "已是最新"
                        message = f"{only_name}：{only.get('status_text') or '已是最新'}"
                else:
                    note = f"共 {pending} 个可更新" if pending else "全部已是最新"
                    message = f"检查完成：{pending} 个可更新"
            elif kind == "uninstall":
                already = sum(1 for value in results.values() if value.get("already"))
                renamed = sum(
                    1
                    for value in results.values()
                    if value.get("status") == "disabled" and not value.get("already")
                )
                if already and not renamed and not failed:
                    note = "此前已停用"
                    message = f"卸载完成：{already} 个插件此前已是停用状态，文件原样保留"
                elif renamed:
                    parts = [f"已改名停用 {renamed} 个"]
                    if already:
                        parts.append(f"此前已停用 {already} 个")
                    if failed:
                        parts.append(f"失败 {failed} 个")
                    note = "已停用（文件保留）"
                    message = "卸载完成：" + "，".join(parts)
                else:
                    note = "卸载失败"
                    message = "卸载失败：没有目录被改名，详情见任务日志"
            elif kind == "purge":
                purged = [value for value in results.values() if value.get("status") == "purged"]
                if purged and not failed:
                    files = sum(int(value.get("files") or 0) for value in purged)
                    freed = _size_text(sum(int(value.get("bytes") or 0) for value in purged))
                    note = "已彻底删除"
                    message = (
                        f"彻底删除完成：{len(purged)} 个插件，共 {files} 个文件，"
                        f"释放 {freed}"
                    )
                elif purged:
                    note = "部分删除"
                    message = f"部分删除：成功 {len(purged)} 个，失败 {failed} 个，详情见任务日志"
                else:
                    note = "删除失败"
                    message = "彻底删除失败：没有目录被删除，详情见任务日志"
            else:
                note = f"已切换：{ref}"
                message = f"切换完成：{ref}"
            _set(job, status="done", progress=100, message=message, note=note)
        except Exception as error:  # noqa: BLE001 - 任务异常必须落成可见的失败结论
            _set(job, status="failed", message=str(error)[:240], note="任务失败")

    threading.Thread(target=_run_job, name=f"findmodels-plugin-{kind}", daemon=True).start()
    return _snapshot(job)
