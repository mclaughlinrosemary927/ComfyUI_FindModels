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
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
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
JOB_TTL_SECONDS = 1800
JOB_ACTIVE_STATUSES = {"queued", "running"}
GIT_TIMEOUT = 180
PIP_TIMEOUT = 900
SELF_PACKAGE = "ComfyUI_FindModels"
# status 取值与界面文案的对应关系（界面按 code 决定颜色，文案由后端给，避免两边各写一套）
STATUS_LABELS = {
    "unknown": "未知",
    "latest": "最新",
    "update": "可更新",
    "ahead": "本地领先",
    "dirty": "有改动",
    "error": "失败",
    "disabled": "已停用",
    "self": "自身",
    "busy": "进行中",
}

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
        "message": "",
    }


def list_plugins(folder_paths_module: Any) -> dict[str, Any]:
    """列出 custom_nodes 下全部插件目录及本地 Git 信息（首屏用，纯文件读取）。"""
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
    for plugin in plugins:
        if plugin["self"]:
            plugin["status"] = "self"
            plugin["status_text"] = "自身"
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


def _is_dirty(directory: Path, git: str, env: dict[str, str]) -> bool:
    output = _run(
        [git, *GIT_SAFE_OPTIONS, "status", "--porcelain", "--untracked-files=no"],
        directory,
        env,
        timeout=60,
        allow_failure=True,
    )
    return bool(output.strip())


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
    """查这一个插件的远端状态。返回可直接合并进列表的字段。"""
    remote = str(entry.get("remote") or "")
    if not remote:
        return {"status": "error", "status_text": "无远端", "message": "该目录没有 origin 远端地址"}
    explicit = _fetch(directory, git, env, mirror, remote, str(entry.get("branch") or ""))
    branch = str(entry.get("branch") or "")
    upstream = explicit or _upstream_ref(directory, git, env, branch)
    ahead, behind = _counts(directory, git, env, upstream)
    short, date = _commit_meta(directory, git, env)
    dirty = _is_dirty(directory, git, env)
    if behind > 0:
        status, text = "update", f"可更新（落后 {behind}）"
    elif ahead > 0:
        status, text = "ahead", f"本地领先 {ahead}"
    else:
        status, text = "latest", "最新"
    if dirty:
        text = f"{text} · 本地有改动"
    return {
        "status": status,
        "status_text": text,
        "version": short or entry.get("version", ""),
        "date": date,
        "behind": behind,
        "ahead": ahead,
        "message": "",
        "upstream": upstream,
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


def _update_one(
    directory: Path,
    entry: dict[str, Any],
    git: str,
    env: dict[str, str],
    mirror: str,
    install_dependencies: bool,
    python: str,
) -> dict[str, Any]:
    if _is_dirty(directory, git, env):
        return {
            "status": "dirty",
            "status_text": "已跳过（本地有改动）",
            "message": "插件目录里有未提交的修改，快进更新会覆盖它们，已跳过",
        }
    remote = str(entry.get("remote") or "")
    if not remote:
        return {"status": "error", "status_text": "无远端", "message": "该目录没有 origin 远端地址"}
    explicit = _fetch(directory, git, env, mirror, remote, str(entry.get("branch") or ""))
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
        }
    if not branch:
        return {
            "status": "error",
            "status_text": "分离 HEAD",
            "message": f"当前处于分离 HEAD（{upstream}），请先切回分支再更新",
        }
    try:
        _run(
            [git, *GIT_SAFE_OPTIONS, "merge", "--ff-only", upstream],
            directory,
            env,
            timeout=GIT_TIMEOUT,
            allow_failure=False,
        )
    except RuntimeError as error:
        return {
            "status": "error",
            "status_text": "快进失败",
            "message": str(error).strip().splitlines()[-1][:200] if str(error).strip() else "git merge 失败",
        }
    short, date = _commit_meta(directory, git, env)
    message = f"已从 {_short(str(entry.get('version') or '')) or '旧版本'} 快进到 {short}"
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
            "status": "dirty",
            "status_text": "已跳过（本地有改动）",
            "message": "插件目录里有未提交的修改，切换版本前请先提交或还原",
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
    """改名停用：不删任何文件，改回原名即可恢复。"""
    if directory.name.lower().endswith(".disabled"):
        return {"status": "disabled", "status_text": "已停用", "message": "这个目录本来就是停用状态"}
    target = directory.with_name(f"{directory.name}.disabled")
    if target.exists():
        target = directory.with_name(f"{directory.name}.disabled-{int(time.time())}")
    try:
        os.rename(directory, target)
    except OSError as error:
        return {"status": "error", "status_text": "卸载失败", "message": f"改名失败：{error}"}
    return {
        "status": "disabled",
        "status_text": "已停用",
        "directory": target.name,
        "path": str(target),
        "message": f"已改名为 {target.name}（重启 ComfyUI 后不再加载，改回原名即可恢复）",
    }


def plugin_refs(folder_paths_module: Any, directory_name: str) -> dict[str, Any]:
    """列出可切换的版本：标签 + 远端分支 + 当前分支。"""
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
    return {
        "directory": directory.name,
        "branch": branch,
        "version": _short(head),
        "tags": tags,
        "branches": sorted(set(branches)),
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


def start_job(
    folder_paths_module: Any,
    kind: str,
    directory_names: list[str],
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """创建并在后台线程里跑一个插件维护任务，立刻返回任务快照。"""
    _purge_jobs()
    if kind not in {"check", "update", "switch", "uninstall"}:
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
            ref = str(options.get("ref") or "")
            for index, entry in enumerate(entries, start=1):
                directory = Path(str(entry["path"]))
                name = str(entry.get("name") or directory.name)
                _set(job, message=f"{name}（{index}/{len(entries)}）")
                if kind != "uninstall" and not (directory / ".git").exists():
                    result = {"status": "error", "status_text": "非 Git 目录", "message": "该插件不是 git 仓库，无法检查或更新"}
                elif kind == "uninstall":
                    result = _disable_one(directory)
                elif str(entry.get("name")) == SELF_PACKAGE:
                    result = {"status": "self", "status_text": "自身", "message": "不更新正在运行的插件，请用安装器覆盖安装"}
                elif kind == "check":
                    try:
                        result = _check_one(directory, entry, git, env, mirror)
                    except (RuntimeError, OSError) as error:
                        result = {"status": "error", "status_text": "检查失败", "message": str(error)[:200]}
                elif kind == "switch":
                    result = _switch_one(directory, entry, git, env, ref)
                else:
                    try:
                        result = _update_one(
                            directory, entry, git, env, mirror, install_dependencies, python
                        )
                    except (RuntimeError, OSError) as error:
                        result = {"status": "error", "status_text": "更新失败", "message": str(error)[:200]}
                with _JOBS_LOCK:
                    job["results"][str(entry.get("directory") or name)] = dict(result)
                _log(job, f"{name}: {result.get('status_text', '')} {result.get('message', '')}".strip())
                _set(job, done=index, progress=round(100 * index / len(entries)))
            # 结束语按任务类型给一句能被用户直接看懂的结论
            results = job.get("results", {})
            updated = sum(1 for value in results.values() if value.get("status") == "latest" and "已更新" in str(value.get("status_text")))
            failed = sum(1 for value in results.values() if value.get("status") in {"error", "dirty"})
            if kind == "update":
                note = "Git拉取成功（最新）" if updated and not failed else ("部分插件未更新" if failed else "没有需要更新的插件")
                message = f"更新完成：成功 {updated} 个，跳过/失败 {failed} 个"
            elif kind == "check":
                pending = sum(1 for value in results.values() if value.get("status") == "update")
                note = f"共 {pending} 个可更新" if pending else "全部已是最新"
                message = f"检查完成：{pending} 个可更新"
            elif kind == "uninstall":
                note = "已停用（文件保留）"
                message = "卸载完成：目录已改名为 .disabled"
            else:
                note = f"已切换：{ref}"
                message = f"切换完成：{ref}"
            _set(job, status="done", progress=100, message=message, note=note)
        except Exception as error:  # noqa: BLE001 - 任务异常必须落成可见的失败结论
            _set(job, status="failed", message=str(error)[:240], note="任务失败")

    threading.Thread(target=_run_job, name=f"findmodels-plugin-{kind}", daemon=True).start()
    return _snapshot(job)
