from __future__ import annotations

import asyncio
import contextvars
import hashlib
import importlib
import inspect
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
from aiohttp import web

import folder_paths
from server import PromptServer

from . import plugin_market
from .model_finder import MODEL_EXTENSIONS, analyze, basename, is_model_name, normalize_path, normalized_stem
from .node_installer import (
    COMFY_MANAGER_NODE_MAP_URL,
    GITHUB_SEARCH_URL,
    MIRROR_CLONE_PREFIXES,
    STAGE_LABELS,
    allowed_repo_url,
    github_fallback_candidates,
    install_conflicts,
    install_plugin,
    installed_plugins,
    missing_workflow_node_packages,
    missing_workflow_node_types,
    node_search_terms,
    rank_github_repos,
    resolve_activation_target,
)
from .quark_library_index import LibraryIndexError, QuarkLibraryIndex
from .workflow_files import (
    WorkflowError,
    list_workflow_files,
    parse_workflow,
    read_workflow_json,
    workflow_roots,
)
from . import plugin_updater, quark_auth_crypto


SOURCE_TIMEOUT = aiohttp.ClientTimeout(total=120, connect=20, sock_read=30)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=30, sock_read=600)
ALLOWED_DOWNLOAD_HOSTS = {
    "civitai.com",
    "huggingface.co",
    "cdn-lfs.hf.co",
    "cdn-lfs-us-1.hf.co",
    "cdn-lfs-eu-1.hf.co",
    "cas-bridge.xethub.hf.co",
}
# 默认不内置任何模型库：插件不再替用户预置分享链接，列表完全由用户在本机添加。
# 配置落盘在 quark_libraries.json（.gitignore 已排除），不会随仓库提交或上传。
QUARK_MODEL_LIBRARIES: tuple[dict[str, str], ...] = ()
QUARK_API = "https://drive-pc.quark.cn/1/clouddrive"
QUARK_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
QUARK_CATEGORY_FOLDERS = {
    "LLM": {"LLM", "llm"},
    "instantid": {"instantid"},
    "ipadapter": {"ipadapter", "ip_adapter"},
    "sams": {"sams"},
    "ultralytics_bbox": {"ultralytics_bbox", "bbox"},
    "ultralytics_segm": {"ultralytics_segm", "segm"},
    "checkpoints": {"checkpoints"},
    "loras": {"loras", "lora"},
    "vae": {"vae"},
    "controlnet": {"controlnet"},
    "clip_vision": {"clip_vision"},
    "text_encoders": {"text_encoders", "clip"},
    "diffusion_models": {"diffusion_models", "unet"},
    "upscale_models": {"upscale_models"},
    "embeddings": {"embeddings"},
}
DOWNLOAD_CATEGORY_ALIASES = {
    "LLM": ("LLM",),
    "instantid": ("instantid",),
    "ipadapter": ("ipadapter",),
    "sams": ("sams",),
    "ultralytics_bbox": ("ultralytics_bbox",),
    "ultralytics_segm": ("ultralytics_segm",),
    "checkpoints": ("checkpoints",),
    "loras": ("loras",),
    "vae": ("vae",),
    "controlnet": ("controlnet",),
    "clip_vision": ("clip_vision",),
    "text_encoders": ("text_encoders", "clip"),
    "diffusion_models": ("diffusion_models", "unet"),
    "upscale_models": ("upscale_models",),
    "embeddings": ("embeddings",),
    "detection": ("detection",),
    "frame_interpolation": ("frame_interpolation",),
    "audio_encoders": ("audio_encoders",),
    "background_removal": ("background_removal",),
    "geometry_estimation": ("geometry_estimation",),
    "optical_flow": ("optical_flow",),
}
KNOWN_MODEL_SOURCES = {
    "qwen_3_06b_base.safetensors": {
        "provider": "Hugging Face · circlestone-labs/Anima",
        "name": "qwen_3_06b_base.safetensors",
        "url": "https://huggingface.co/circlestone-labs/Anima/resolve/main/split_files/text_encoders/qwen_3_06b_base.safetensors?download=true",
        "size": 1192135096,
        "confidence": 1.0,
    },
    "anima-base-v1.0.safetensors": {
        "provider": "Hugging Face · circlestone-labs/Anima",
        "name": "anima-base-v1.0.safetensors",
        "url": "https://huggingface.co/circlestone-labs/Anima/resolve/main/split_files/diffusion_models/anima-base-v1.0.safetensors?download=true",
        "size": 4182218328,
        "confidence": 1.0,
    },
    "fantasytalking_fp16.safetensors": {
        "provider": "Hugging Face · Kijai/WanVideo_comfy",
        "name": "fantasytalking_fp16.safetensors",
        "url": "https://huggingface.co/Kijai/WanVideo_comfy/resolve/main/fantasytalking_fp16.safetensors",
        "size": 1684038568,
        "confidence": 1.0,
    },
}
DOWNLOAD_JOBS: dict[str, dict[str, Any]] = {}
DOWNLOAD_TASKS: dict[str, asyncio.Task[Any]] = {}
# 节点插件安装任务：克隆 + pip 装依赖动辄几分钟，远超前端 fetch 的 60 秒超时，
# 因此安装改为后台任务，由界面轮询拿真实进度（阶段 + 百分比 + 当前包名）。
INSTALL_JOBS: dict[str, dict[str, Any]] = {}
INSTALL_TASKS: dict[str, asyncio.Task[Any]] = {}
INSTALL_JOB_KEEP_SECONDS = 1800.0
INSTALL_ACTIVE_STATUSES = {"queued", "running"}
INSTALL_FINISHED_STATUSES = {"completed", "failed"}
EXTERNAL_FOLDER_CONFIG = Path(__file__).with_name("external_model_folder.json")
# 外部模型库支持任意多个目录：配置里存 {"version": 2, "paths": [...]}，
# 旧版单目录 {"path": "..."} 读取时自动兼容（不改用户已有配置）。
EXTERNAL_FOLDER_LIMIT = 32
LOCAL_SCAN_ROOTS_CONFIG = Path(__file__).with_name("local_scan_roots.json")
# 夸克登录态：多用户隔离。
# - QUARK_AUTH_DIR 下每个访问者一份文件，文件名是身份哈希（不含账号信息）；
# - QUARK_AUTH_CONFIG 是旧版单文件，只作为本机默认身份的一次性迁移来源，不再写入；
# - Cookie 明文永不经过任何接口返回，也不进日志。
QUARK_AUTH_DIR = Path(__file__).with_name("quark_auth")
QUARK_AUTH_CONFIG = Path(__file__).with_name("quark_auth.json")
CLIENT_ID_HEADER = "X-FindModels-Client"
LOCAL_USER_KEY = "local"
_CURRENT_USER: contextvars.ContextVar[str] = contextvars.ContextVar("findmodels_user_key", default="")
QUARK_INDEX_CONFIG = Path(__file__).with_name("quark_library_index.json")
# 模型库分享链接（用户可增删）：只落盘在用户本机，缺省为空，不内置任何默认库
QUARK_LIBRARIES_CONFIG = Path(__file__).with_name("quark_libraries.json")
# 模型库链接可达性检测结果：启动时自动检测一次，结果落盘供界面显示上次结论
QUARK_LIBRARY_CHECK_CONFIG = Path(__file__).with_name("quark_library_check.json")
# 分享提取码：既用于把 ?pwd= 拼进浏览器跳转地址，也用于 share_token 的联网校验
# （1.53.0 起）。校验时机：插件启动自动检测、手动「检测全部链接」、保存/更换提取码。
# 落盘在本机插件目录，和 quark_libraries.json 同级、同样不入库；码本身不回传前端以外
# 的任何地方，也不写日志。
QUARK_PASSCODES_CONFIG = Path(__file__).with_name("quark_passcodes.json")
# 检测的瞬时状态（是否正在跑、最近一次异常）；持久结论落在上面的 JSON 里
LIBRARY_CHECK_STATE: dict[str, Any] = {"running": False, "started_at": 0.0, "error": ""}
LIBRARY_CHECK_STARTUP_DELAY = 8.0
# 「链接需要提取码」不是「链接失效」：前者等用户填码/换码，后者才是真挂了。
# 带码探测被夸克拒绝时也落在这条结论上（码错），界面靠本地 verified 字段区分
# 「还没填」「填了但没通过」「已通过」三种状态。
LIBRARY_PASSCODE_REASON = "需要提取码，无法自动读取"
# 单条提取码校验的超时：保存按钮要等这个结论，不能按整批检测的 120s 来。
PASSCODE_VERIFY_TIMEOUT = aiohttp.ClientTimeout(total=25, connect=8, sock_read=18)
EXTERNAL_INDEX_CACHE: dict[str, list[dict[str, Any]]] = {}
EXTERNAL_INDEX_KEY: tuple[str, ...] | None = None
EXTERNAL_INDEX_TASK: asyncio.Task[Any] | None = None
EXTERNAL_INDEX_BUILT_AT = 0.0
EXTERNAL_INDEX_MAX_AGE = 120.0
LOCAL_SCAN_CACHE: dict[str, Any] = {"key": None, "index": {}, "built_at": 0.0, "seconds": 0.0}
# ComfyUI 把 custom_nodes 也注册成一个「文件夹」，它下面全是插件源码（本机 4.4 万个文件），
# 与模型匹配毫无关系。每次扫描都去读它，冷态要 1.5 秒、热态也要 0.3 秒 —— 这是
# 「打开工作流后要等好几秒才出缺失模型」的主要成本之一，直接从模型目录列表里摘掉。
LISTING_SKIP_CATEGORIES = frozenset({"custom_nodes"})
# 全盘同名索引只用于“本地别处也有这个文件”的提示，属于锦上添花。
# 扫描根目录常常是整个 ComfyUI 便携包（实测 16 万文件、约 2 秒），5 秒 TTL 等于每次扫描都重建，
# 所以这里把 TTL 拉到 5 分钟，只有显式「重新扫描」（fresh=true）或目录变更才失效。
LOCAL_SCAN_TTL_SECONDS = 300.0
# 遍历时整棵跳过的目录：这些位置不可能放 ComfyUI 模型，却往往是文件数最多的部分
# （python_embeded 一个目录就占 16 万文件里的绝大部分）。
LOCAL_SCAN_SKIP_DIRS = frozenset({
    "python_embeded",
    "__pycache__",
    "site-packages",
    "node_modules",
    ".git",
    ".venv",
    "venv",
})
# 节点控件 → 模型分类 的解析结果缓存：(确定分类, 候选分类列表, 时间)
# 解析一次要遍历全部已注册模型目录，单个控件可达数百毫秒
_NODE_CATEGORY_CACHE: dict[tuple[str, str, str], tuple[str | None, list[str], float]] = {}
_NODE_CATEGORY_NEGATIVE_TTL = 30.0
_LISTING_SET_CACHE: dict[str, tuple[int, frozenset[str]]] = {}
_LISTING_GENERATION = 0
_QUARK_INDEX: QuarkLibraryIndex | None = None


def _safe_query(name: str) -> str:
    return re.sub(r"[_\-.]+", " ", basename(name).rsplit(".", 1)[0]).strip()


def _exact_model_name(wanted: str, candidate: str) -> bool:
    return basename(wanted).lower() == basename(candidate).lower()


def _is_https_url(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("https://")


def _allowed_download_url(value: Any) -> bool:
    if not _is_https_url(value):
        return False
    host = (urlparse(value).hostname or "").lower()
    return (
        host in ALLOWED_DOWNLOAD_HOSTS
        or host.endswith(".civitai.com")
        or host.endswith(".hf.co")
        or host.endswith(".xethub.hf.co")
    )


def _allowed_quark_download_url(value: Any) -> bool:
    if not _is_https_url(value):
        return False
    host = (urlparse(value).hostname or "").lower()
    return host.endswith((".quark.cn", ".uc.cn", ".alicdn.com", ".aliyuncs.com"))


def _identity_seed(request: Any) -> str:
    """从请求推导访问者身份种子（只用于派生存储键，绝不回传前端）。

    优先级：ComfyUI 自带用户标识 → 前端为本站点生成的客户端 ID → 本机默认身份。
    最后一级保证单用户场景行为与改造前一致。
    """
    headers = getattr(request, "headers", None)
    if headers is not None:
        comfy_user = str(headers.get("Comfy-User") or "").strip()
        if comfy_user:
            try:
                data = json.loads(comfy_user)
            except (ValueError, TypeError):
                data = None
            if isinstance(data, dict):
                for key in ("id", "user_id", "userId", "username", "name"):
                    value = data.get(key)
                    if value:
                        return f"comfy:{value}"
            return f"comfy:{comfy_user}"
        client_id = str(headers.get(CLIENT_ID_HEADER) or "").strip()
        if client_id:
            return f"client:{client_id}"
    query = getattr(request, "query", None)
    if query is not None:
        try:
            query_user = str(query.get("user") or "").strip()
        except (AttributeError, TypeError):
            query_user = ""
        if query_user:
            return f"comfy:{query_user}"
    return LOCAL_USER_KEY


def _storage_key(seed: str) -> str:
    """身份 → 存储键。非默认身份用哈希，文件名不暴露账号或客户端 ID。"""
    if seed == LOCAL_USER_KEY:
        return LOCAL_USER_KEY
    return "u_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def _current_user_key() -> str:
    return _CURRENT_USER.get() or LOCAL_USER_KEY


def _bind_request_user(request: Any) -> str:
    """绑定当前请求的访问者身份；contextvar 在同协程与其派生的任务内生效。"""
    key = _storage_key(_identity_seed(request))
    _CURRENT_USER.set(key)
    return key


async def _json_body(request: Any) -> dict[str, Any]:
    """读取 JSON 请求体；空体 / 非法 JSON / 非对象一律回 400。

    直接 ``await request.json()`` 时，空请求体会让 aiohttp 抛 JSONDecodeError，
    日志里留下一整页 500 堆栈，而实际原因只是「客户端没带 body」。这类属于请求
    本身不合法，按 400 回一句能看懂的话，日志也干净。
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError) as error:  # JSONDecodeError / UnicodeDecodeError 都是 ValueError
        raise web.HTTPBadRequest(text="请求体不是合法的 JSON（body 为空或格式错误）") from error
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="请求体必须是 JSON 对象")
    return payload


def _quark_cookie_path(user_key: str) -> Path:
    return QUARK_AUTH_DIR / f"{user_key}.json"


# 最近一次读取失败的原因（user_key → 文案）。解密失败时 _load_quark_cookie 只能返回空串
# 以免打断下载流程，界面靠这个字典如实说明“已保存但解不开”，而不是显示成“未配置”。
_AUTH_READ_ERRORS: dict[str, str] = {}
_AUTH_LOCK = threading.Lock()


def _cookie_fingerprint(cookie: str) -> str:
    """Cookie 指纹：只用于界面上区分多份登录态，不可逆推原文。"""
    return hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:12]


def _write_auth_record(path: Path, record: dict[str, Any]) -> str:
    """加密后原子落盘。任何情况下都不写明文。返回实际使用的加密方案。"""
    payload = {
        "cookie": str(record.get("cookie") or ""),
        "nickname": str(record.get("nickname") or ""),
        "member_type": str(record.get("member_type") or ""),
        "valid": record.get("valid"),
        "reason": str(record.get("reason") or ""),
        "checked_at": _float_value(record.get("checked_at")) or 0.0,
        "saved_at": _float_value(record.get("saved_at")) or time.time(),
    }
    blob = quark_auth_crypto.encrypt_payload(payload, QUARK_AUTH_DIR)
    QUARK_AUTH_DIR.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with _AUTH_LOCK:
        temp.write_text(json.dumps(blob, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(temp, 0o600)  # POSIX 生效；Windows 只影响只读位，不会报错
        except OSError:
            pass
        temp.replace(path)
    return str(blob.get("scheme") or "")


def _read_auth_record(path: Path) -> dict[str, Any] | None:
    """读一份登录态。

    - 不存在 → ``None``
    - v2 加密格式 → 解密后返回载荷（附 ``scheme``）
    - 旧版明文 ``{"cookie": ...}`` → 返回明文内容并**就地加密升级**，不再留明文
    - 结构损坏 / 解密失败 → 抛 :class:`quark_auth_crypto.AuthCryptoError`
    """
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise quark_auth_crypto.AuthCryptoError(f"登录态文件读取失败：{error}") from error
    try:
        raw = json.loads(raw_text)
    except (ValueError, TypeError) as error:
        raise quark_auth_crypto.AuthCryptoError(f"登录态文件不是合法 JSON：{error}") from error
    if not isinstance(raw, dict):
        raise quark_auth_crypto.AuthCryptoError("登录态文件结构异常")
    if quark_auth_crypto.is_encrypted(raw):
        payload = quark_auth_crypto.decrypt_payload(raw, QUARK_AUTH_DIR)
        payload["scheme"] = str(raw.get("scheme") or "")
        payload["legacy"] = False
        return payload
    cookie = str(raw.get("cookie") or "").strip()
    record: dict[str, Any] = {
        "cookie": cookie,
        "saved_at": _float_value(raw.get("updated_at")) or time.time(),
        "scheme": "",
        "legacy": True,
    }
    if cookie:
        try:
            record["scheme"] = _write_auth_record(path, record)
            record["legacy"] = False
        except (OSError, quark_auth_crypto.AuthCryptoError):
            # 升级失败不影响本次使用，但下次读取会再试一次
            pass
    return record


def _load_auth_record(user_key: str) -> dict[str, Any]:
    """按用户取登录态记录；读取失败时返回带 ``error`` 的空记录，不抛异常。"""
    path = _quark_cookie_path(user_key)
    if path.is_file():
        try:
            record = _read_auth_record(path)
            if record is not None:
                _AUTH_READ_ERRORS.pop(user_key, None)
                record.setdefault("user_key", user_key)
                return record
        except quark_auth_crypto.AuthCryptoError as error:
            _AUTH_READ_ERRORS[user_key] = str(error)
            return {"cookie": "", "error": str(error), "configured_file": True, "user_key": user_key}
    if user_key == LOCAL_USER_KEY and QUARK_AUTH_CONFIG.is_file():
        # 旧版单文件：只归属本机默认身份，不把已有登录态散布给其他访问者。
        # 首次读到就迁进统一目录（quark_auth/local.json，加密），迁移成功后移除旧文件，
        # 避免同一份登录态长期存在两个副本。
        legacy_path = QUARK_AUTH_CONFIG
        try:
            record = _read_auth_record(legacy_path)
            if record is not None:
                record.setdefault("user_key", user_key)
                if record.get("cookie"):
                    try:
                        _write_auth_record(path, record)
                        legacy_path.unlink()
                    except (OSError, quark_auth_crypto.AuthCryptoError):
                        pass  # 迁移失败就继续读旧文件，数据不丢
                _AUTH_READ_ERRORS.pop(user_key, None)
                return record
        except quark_auth_crypto.AuthCryptoError as error:
            _AUTH_READ_ERRORS[user_key] = str(error)
            return {"cookie": "", "error": str(error), "configured_file": True, "user_key": user_key}
    _AUTH_READ_ERRORS.pop(user_key, None)
    return {"cookie": "", "user_key": user_key}


def _load_quark_cookie(user_key: str | None = None) -> str:
    key = user_key or _current_user_key()
    return str(_load_auth_record(key).get("cookie") or "")


def _quark_auth_state(user_key: str) -> dict[str, Any]:
    """界面用的登录态摘要：只有状态与元信息，绝不含 Cookie 原文。"""
    record = _load_auth_record(user_key)
    cookie = str(record.get("cookie") or "")
    error = str(record.get("error") or "")
    scheme = str(record.get("scheme") or "")
    return {
        "configured": bool(cookie) or bool(error),
        "readable": not error,
        "valid": record.get("valid"),
        "nickname": str(record.get("nickname") or ""),
        "member_type": str(record.get("member_type") or ""),
        "reason": error or str(record.get("reason") or ""),
        "fingerprint": _cookie_fingerprint(cookie) if cookie else "",
        "updated_at": _float_value(record.get("saved_at")) or 0.0,
        "checked_at": _float_value(record.get("checked_at")) or 0.0,
        "isolated": user_key != LOCAL_USER_KEY,
        "encryption": quark_auth_crypto.describe_scheme(scheme) if scheme else "",
        "legacy": bool(record.get("legacy")),
        "error": error,
    }


def _update_auth_record(user_key: str, **fields: Any) -> dict[str, Any]:
    """合并字段后加密写回（用于保存与校验结果回写）。"""
    record = _load_auth_record(user_key)
    if record.get("error"):
        record = {"cookie": "", "user_key": user_key}
    merged = dict(record)
    merged.update(fields)
    merged.setdefault("saved_at", time.time())
    _write_auth_record(_quark_cookie_path(user_key), merged)
    _AUTH_READ_ERRORS.pop(user_key, None)
    return merged


async def _quark_member_state(cookie: str) -> dict:
    """在线校验夸克 Cookie：有效返回 valid=True 及会员信息；失效返回 valid=False；网络异常返回 valid=None。"""
    headers = {
        "Cookie": cookie,
        "User-Agent": QUARK_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://pan.quark.cn",
        "Referer": "https://pan.quark.cn/",
    }
    url = "https://drive-pc.quark.cn/1/clouddrive/member?pr=ucpro&fr=pc&uc_param_str="
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async with session.get(url, headers=headers) as response:
                data = await response.json(content_type=None)
                code = data.get("code")
                if response.status == 200 and code == 0:
                    payload = data.get("data") or {}
                    return {
                        "valid": True,
                        "nickname": payload.get("nickname") or payload.get("nick_name") or "",
                        "member_type": payload.get("member_type") or "NORMAL",
                    }
                return {
                    "valid": False,
                    "reason": f"HTTP {response.status} code={code} {data.get('message', '')}".strip(),
                }
    except Exception as error:  # 网络异常时不判死刑，只标记“暂时无法验证”
        return {"valid": None, "reason": f"{type(error).__name__}: {error}"}


def _quark_token(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return next((_quark_token(item) for item in value if _quark_token(item)), "")
    if isinstance(value, dict):
        for key in ("share_fid_token", "fid_token", "token"):
            token = _quark_token(value.get(key))
            if token:
                return token
    return ""


def _save_quark_cookie(cookie: str, user_key: str | None = None) -> None:
    """保存/清除登录态。落盘内容始终加密；空字符串表示清除当前用户这一份。"""
    key = user_key or _current_user_key()
    path = _quark_cookie_path(key)
    value = str(cookie or "").strip()
    if not value:
        if path.exists():
            path.unlink()
        _AUTH_READ_ERRORS.pop(key, None)
        return
    _update_auth_record(key, cookie=value, saved_at=time.time())


def _safe_filename(value: str) -> str:
    name = basename(value).strip()
    if not name or not name.lower().endswith(tuple(MODEL_EXTENSIONS)):
        raise web.HTTPBadRequest(text="Invalid model filename")
    return name


def _official_relative_model_name(value: str, category: str) -> Path:
    normalized = normalize_path(value)
    if category == "ultralytics_bbox" and normalized.lower().startswith("bbox/"):
        normalized = normalized.split("/", 1)[1]
    elif category == "ultralytics_segm" and normalized.lower().startswith("segm/"):
        normalized = normalized.split("/", 1)[1]
    return Path(_safe_filename(normalized))


def _size_value(value: Any, multiplier: int = 1) -> int | None:
    try:
        size = int(float(value) * multiplier)
        return size if size > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _float_value(value: Any, default: float = 0.0) -> float:
    """把外部可能传来的任意值安全转成有限浮点数；非法值返回 default。

    任务字段由多处写入（客户端线程、接口入参、旧版本的任务字典），
    直接 float() 会在遇到 "45 MB/s"、None、"inf" 这类值时抛异常，把整个任务列表接口打成 500。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):  # NaN / ±Inf
        return default
    return number


def _content_range_total(value: Any) -> int | None:
    match = re.search(r"/(\d+)$", str(value or ""))
    return _size_value(match.group(1)) if match else None


def _is_model_payload(path: Path) -> bool:
    if path.stat().st_size < 1024:
        return False
    with path.open("rb") as file:
        prefix = file.read(256).lower()
    return b"git-lfs.github.com/spec" not in prefix and not prefix.lstrip().startswith((b"<html", b"<!doctype", b"{\"error"))


def _local_model_ready(path: Path, expected_size: int | None) -> bool:
    """本地同名文件是否已是完整可用的模型。

    判定标准（全部满足才算就绪，避免把残缺文件误判成已下载）：
    1. 能读到文件大小，且通过 `_is_model_payload`（不是网页 / 错误信息 / LFS 指针）；
    2. 已知来源大小时，本地大小与来源一致（容差同下载校验）。
    无法确认时一律返回 False，让调用方保持原状态。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if not _is_model_payload(path):
        return False
    if expected_size:
        tolerance = max(1024 * 1024, int(expected_size * 0.001))
        return abs(size - expected_size) <= tolerance
    return size > 0


def _target_directory(category: str) -> Path:
    aliases = DOWNLOAD_CATEGORY_ALIASES.get(category, (category,))
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if category not in DOWNLOAD_CATEGORY_ALIASES and isinstance(registered, dict) and category not in registered:
        raise web.HTTPBadRequest(text=f"No registered model folder for category: {category}")
    for candidate in aliases:
        try:
            paths = folder_paths.get_folder_paths(candidate)
        except Exception:
            continue
        if paths:
            resolved = [Path(path).resolve() for path in paths]
            target = next(
                (path for path in resolved if path.name.lower() == category.lower()),
                next((path for path in resolved if path.name.lower() == candidate.lower()), resolved[0]),
            )
            target.mkdir(parents=True, exist_ok=True)
            return target
    raise web.HTTPBadRequest(text=f"No configured model folder for category: {category}")


def _registered_model_extensions() -> set[str]:
    extensions = {extension.lower() for extension in MODEL_EXTENSIONS}
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if not isinstance(registered, dict):
        return extensions
    for _, value in registered.items():
        if not isinstance(value, (tuple, list)) or len(value) < 2:
            continue
        accepted = value[1]
        if not isinstance(accepted, (set, tuple, list)):
            continue
        extensions.update(
            str(extension).lower()
            for extension in accepted
            if isinstance(extension, str) and extension.startswith(".")
        )
    return extensions


def _registered_category_roots() -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if not isinstance(registered, dict):
        return roots
    for category, value in registered.items():
        if not isinstance(value, (tuple, list)) or not value:
            continue
        paths = value[0]
        if not isinstance(paths, (tuple, list)):
            continue
        for path in paths:
            try:
                roots.append((str(category), Path(path).resolve()))
            except (OSError, TypeError, ValueError):
                continue
    return roots


def _registered_category(value: Any) -> str | None:
    name = str(value or "").strip()
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if not name or not isinstance(registered, dict):
        return None
    return next((str(category) for category in registered if str(category).lower() == name.lower()), None)


def _new_listing_generation() -> None:
    """每次扫描开始时调用：本轮扫描内各模型目录的列表只读取一次。"""
    global _LISTING_GENERATION
    _LISTING_GENERATION += 1


def _category_listing_set(category: str) -> frozenset[str]:
    """已注册模型目录的归一化文件列表（按扫描轮次缓存）。

    ComfyUI 的 get_filename_list 每次调用都会逐个目录检查修改时间，
    而解析一个控件要遍历全部几百个模型目录；本机实测单个控件约 0.75 秒，
    一个几十个模型控件的工作流就会超过前端 60 秒超时 —— 这正是“扫描失败：Fetch timeout”的根因。
    同一轮扫描内只读取一次，之后全部是字典查找。
    """
    cached = _LISTING_SET_CACHE.get(category)
    if cached is not None and cached[0] == _LISTING_GENERATION:
        return cached[1]
    if category in LISTING_SKIP_CATEGORIES:
        normalized = frozenset()
        _LISTING_SET_CACHE[category] = (_LISTING_GENERATION, normalized)
        return normalized
    try:
        listing = folder_paths.get_filename_list(category)
    except Exception:
        normalized = frozenset()
    else:
        normalized = frozenset(normalize_path(str(item)).lower() for item in listing if isinstance(item, str))
    if len(_LISTING_SET_CACHE) > 4096:
        _LISTING_SET_CACHE.clear()
    _LISTING_SET_CACHE[category] = (_LISTING_GENERATION, normalized)
    return normalized


def _node_category_cache_entry(node_type: Any, widget_name: Any, widget_value: Any = None) -> tuple[str | None, list[str]]:
    """解析并缓存 (唯一确定的分类, 候选分类列表)。

    正结果长期缓存；无法确定唯一分类的负结果只缓存 30 秒，
    以免模型目录从空变为有文件后仍然解析不到。
    """
    cache_key = (str(node_type or ""), str(widget_name or ""), widget_value if isinstance(widget_value, str) else "")
    cached = _NODE_CATEGORY_CACHE.get(cache_key)
    if cached is not None and (cached[0] is not None or time.time() - cached[2] < _NODE_CATEGORY_NEGATIVE_TTL):
        return cached[0], cached[1]
    resolved, candidates = _resolve_node_registered_categories(node_type, widget_name, widget_value)
    if len(_NODE_CATEGORY_CACHE) > 8192:
        _NODE_CATEGORY_CACHE.clear()
    _NODE_CATEGORY_CACHE[cache_key] = (resolved, candidates, time.time())
    return resolved, candidates


def _node_registered_category(node_type: Any, widget_name: Any, widget_value: Any = None) -> str | None:
    """节点控件对应的模型分类（带缓存）；无法唯一确定时返回 None。"""
    return _node_category_cache_entry(node_type, widget_name, widget_value)[0]


def _node_category_candidates(node_type: Any, widget_name: Any, widget_value: Any = None) -> list[str]:
    """控件下拉选项对应的模型目录候选（可能多个）。

    例如 VAELoader 被插件扩展为 vae + vae_approx：选项横跨两个目录，单看选项无法唯一确定分类，
    但本地模型识别可以在每个候选目录里分别确认文件是否真实可加载。
    """
    return _node_category_cache_entry(node_type, widget_name, widget_value)[1]


def _spec_option_values(spec: Any) -> list[str] | None:
    """控件规格里的下拉选项。

    ComfyUI 有两套写法：
    - 旧式：``[[option, ...], {"default": ...}]``
    - V3（io.Combo.Input）：``["COMBO", {"options": [...], ...}]``
    只解析出字符串选项，动态选项（函数）不在此处理。
    """
    if not isinstance(spec, (tuple, list)) or not spec:
        return None
    head = spec[0]
    if isinstance(head, (tuple, list)):
        return [item for item in head if isinstance(item, str)]
    if isinstance(head, str) and head.upper() == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
        options = spec[1].get("options")
        if isinstance(options, (tuple, list)):
            return [item for item in options if isinstance(item, str)]
    return None


def _model_categories_from_schema_source(node_class: Any) -> set[str]:
    """从节点类的方法源码里找出它读取的模型目录。

    V3 节点（``io.ComfyNode`` + ``define_schema``）没有 v1 ``INPUT_TYPES`` 的选项列表，
    下拉内容只写在 schema 定义里（``io.Combo.Input(..., options=folder_paths.get_filename_list("vae_approx"))``），
    对这类节点只能读源码；否则分类会退化成按控件名猜，把 vae 目录里的同名文件当成已安装。
    """
    categories: set[str] = set()
    for attribute in ("INPUT_TYPES", "define_schema", "get_schema"):
        method = getattr(node_class, attribute, None)
        if method is None:
            continue
        try:
            source = inspect.getsource(method)
        except (OSError, TypeError):
            continue
        for raw in re.findall(r"get_filename_list\(\s*['\"]([^'\"]+)['\"]", source):
            category = _registered_category(raw)
            if category:
                categories.add(category)
    return categories


def _resolve_node_registered_categories(node_type: Any, widget_name: Any, widget_value: Any = None) -> tuple[str | None, list[str]]:
    """Resolve model categories from the installed node's actual INPUT_TYPES registration."""
    candidates: list[str] = []
    try:
        import nodes

        node_class = nodes.NODE_CLASS_MAPPINGS.get(str(node_type or ""))
    except Exception:
        return None, []
    if node_class is None:
        return None, []
    try:
        # V3 节点（io.ComfyNode）可能没有 v1 的 INPUT_TYPES，不能因此提前放弃
        input_types = node_class.INPUT_TYPES()
    except Exception:
        input_types = {}
    if not isinstance(input_types, dict):
        input_types = {}
    widget = str(widget_name or "")
    sections = tuple(
        section
        for section in (input_types.get("required", {}), input_types.get("optional", {}))
        if isinstance(section, dict)
    )
    spec = next((section.get(widget) for section in sections if widget in section), None)
    if spec is None and isinstance(widget_value, str):
        normalized_value = normalize_path(widget_value).lower()
        spec = next(
            (
                candidate
                for section in sections
                for candidate in section.values()
                if isinstance(candidate, (tuple, list))
                and candidate
                and isinstance(candidate[0], (tuple, list))
                and normalized_value in {
                    normalize_path(str(item)).lower()
                    for item in candidate[0]
                    if isinstance(item, str)
                }
            ),
            None,
        )
    values = _spec_option_values(spec)
    if values:
        normalized = {normalize_path(str(item)).lower() for item in values}
        if normalized:
            registered = getattr(folder_paths, "folder_names_and_paths", {})
            matches = []
            for category in registered if isinstance(registered, dict) else ():
                available = _category_listing_set(str(category))
                if normalized == available or normalized.intersection(available):
                    matches.append(str(category))
            candidates = list(dict.fromkeys(matches))
            if len(candidates) > 1 and isinstance(widget_value, str) and widget_value:
                # 选项横跨多个模型目录：按引用值当前所在的目录收窄
                full = normalize_path(widget_value).lower()
                base = full.rsplit("/", 1)[-1]
                containing = [
                    category
                    for category in candidates
                    if full in _category_listing_set(category)
                    or base in {item.rsplit("/", 1)[-1] for item in _category_listing_set(category)}
                ]
                if len(containing) == 1:
                    candidates = containing
            if len(candidates) == 1:
                return candidates[0], candidates
    # V3 节点（io.ComfyNode + define_schema）没有 v1 INPUT_TYPES，选项只存在于 schema 定义里；
    # 对这类节点直接从源码找 folder_paths.get_filename_list("...")，否则分类会退化成按控件名猜。
    categories = _model_categories_from_schema_source(node_class)
    if not categories:
        return None, candidates
    # 源码里显式读取的目录优先于选项推断（例如 unet → diffusion_models）
    if len(categories) == 1:
        resolved = next(iter(categories))
        return resolved, list(dict.fromkeys([resolved, *candidates]))
    return None, candidates


def _widget_holds_model(widget: dict[str, Any]) -> bool:
    """控件值里是否真的出现了模型文件名；没有出现就不必解析其节点模型分类。"""
    value = widget.get("value")
    if isinstance(value, str):
        return is_model_name(value)
    if isinstance(value, (list, dict)):

        def walk(item: Any) -> bool:
            if isinstance(item, str):
                return is_model_name(item)
            if isinstance(item, list):
                return any(walk(entry) for entry in item)
            if isinstance(item, dict):
                return any(walk(entry) for entry in item.values())
            return False

        return walk(value)
    return False


def _annotate_registered_widget_categories(payload: Any) -> Any:
    """Attach actual ComfyUI model folder categories before model_finder analyzes widgets."""
    if not isinstance(payload, dict):
        return payload
    for node in payload.get("nodes", []):
        if not isinstance(node, dict):
            continue
        node_type = node.get("type") or node.get("class_type")
        for widget in node.get("widgets", []):
            if not isinstance(widget, dict) or widget.get("directory"):
                continue
            # 只解析真正引用了模型文件的控件；文本、种子等普通控件直接跳过
            if not _widget_holds_model(widget):
                continue
            category = _node_registered_category(node_type, widget.get("name"), widget.get("value"))
            if category:
                widget["directory"] = category
    return payload


def _resolve_model_category(model: dict[str, Any], candidates: list[dict[str, Any]]) -> str:
    current_value = str(model.get("category") or "unknown")
    node_category = _node_registered_category(model.get("node_type"), model.get("widget"), model.get("name"))
    if node_category:
        return node_category
    current = _registered_category(current_value)
    if current or current_value in DOWNLOAD_CATEGORY_ALIASES:
        return current or current_value
    match_category = _registered_category((model.get("match") or {}).get("category"))
    if match_category:
        return match_category
    candidate_categories = {
        category
        for candidate in candidates
        if (category := _registered_category(candidate.get("category_hint")))
    }
    return next(iter(candidate_categories)) if len(candidate_categories) == 1 else "unknown"


def _external_category_name_map() -> dict[str, str]:
    """分类名 / 目录名 → 官方分类。整轮索引只构造一次。

    过去每遇到一个文件就重算一次（含几十条 ``Path.resolve()``），外部库里模型文件上千时，
    单次扫描会被拖到分钟级 —— 这是「打开工作流后要等很久」的另一个真实成本。
    """
    official_names: dict[str, str] = {
        str(category).lower(): str(category) for category in DOWNLOAD_CATEGORY_ALIASES
    }
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if isinstance(registered, dict):
        official_names.update({str(category).lower(): str(category) for category in registered})
    for category, official_root in _registered_category_roots():
        official_names.setdefault(official_root.name.lower(), category)
    return official_names


def _external_category_hint(
    path: Path,
    root: Path,
    official_names: dict[str, str] | None = None,
) -> str | None:
    if official_names is None:
        official_names = _external_category_name_map()
    try:
        parts = path.resolve().relative_to(root.resolve()).parts[:-1]
    except (OSError, ValueError):
        return None
    for part in reversed(parts):
        category = official_names.get(part.lower())
        if category:
            return category
    return None


def _clear_filename_cache(category: str) -> None:
    cache = getattr(folder_paths, "filename_list_cache", None)
    if isinstance(cache, dict):
        for candidate in DOWNLOAD_CATEGORY_ALIASES.get(category, (category,)):
            cache.pop(candidate, None)
            cache.pop({"unet": "diffusion_models", "clip": "text_encoders"}.get(candidate, ""), None)
    # 新文件已落盘：本地索引与目录列表快照立即失效，下一次扫描马上能匹配到
    _reset_local_scan_cache()
    _new_listing_generation()


def _normalize_folders(value: Any) -> list[Path]:
    """把“单个路径 / 路径列表”统一成去重后的真实目录列表。

    不存在的目录、无法解析的字符串直接丢弃 —— 外部目录是可选的加分项，
    一个路径失效不能连累其余目录的匹配。
    """
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple, set)) else [value]
    folders: list[Path] = []
    seen: set[str] = set()
    for item in items:
        if item is None or str(item).strip() == "":
            continue
        try:
            path = Path(str(item)).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        key = os.path.normcase(str(path))
        if key in seen or not path.is_dir():
            continue
        seen.add(key)
        folders.append(path)
    return folders


def _load_external_folders() -> list[Path]:
    """外部模型库目录列表。

    新版配置 ``{"version": 2, "paths": [...]}``；旧版 ``{"path": "..."}`` 自动兼容，
    下次保存时才写成新格式（不改动用户已有的单目录设置）。
    """
    try:
        data = json.loads(EXTERNAL_FOLDER_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("paths")
    if not isinstance(raw, list):
        raw = [data.get("path")] if data.get("path") else []
    return _normalize_folders(raw)


def _load_external_folder() -> Path | None:
    """第一个外部模型库目录（单目录调用方的兼容入口）。"""
    folders = _load_external_folders()
    return folders[0] if folders else None


def _save_external_folders(values: list[Any]) -> list[Path]:
    """原子写入全部外部模型库目录，并让外部索引缓存失效。"""
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_KEY, EXTERNAL_INDEX_BUILT_AT
    folders = _normalize_folders(values)[:EXTERNAL_FOLDER_LIMIT]
    payload = {"version": 2, "paths": [str(path) for path in folders]}
    try:
        EXTERNAL_FOLDER_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        temp = EXTERNAL_FOLDER_CONFIG.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(EXTERNAL_FOLDER_CONFIG)
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"写入外部模型库配置失败：{error}") from error
    EXTERNAL_INDEX_CACHE = {}
    EXTERNAL_INDEX_KEY = None
    EXTERNAL_INDEX_BUILT_AT = 0.0
    return folders


def _save_external_folder(path: Path) -> list[Path]:
    """兼容旧接口：把单个目录追加进列表（重复的只保留一份）。"""
    return _save_external_folders([*_load_external_folders(), path])


def _choose_external_folder(description: str = "选择外部模型库文件夹") -> Path | None:
    if os.name != "nt":
        raise RuntimeError("Native folder selection is currently supported on Windows only")
    label = str(description or "选择文件夹").replace("'", "’")
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; "
        "$owner.ShowInTaskbar = $false; "
        "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen; "
        "$owner.Size = New-Object System.Drawing.Size(1, 1); "
        "$owner.Opacity = 0; "
        "$owner.Show(); "
        "$owner.Activate(); "
        "$owner.BringToFront(); "
        "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog; "
        f"$dialog.Description = '{label}'; "
        "$dialog.ShowNewFolderButton = $true; "
        "try { "
        "if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) "
        "{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $dialog.SelectedPath } "
        "} finally { $dialog.Dispose(); $owner.Close(); $owner.Dispose(); }"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    selected = completed.stdout.strip().lstrip("\ufeff")
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or "Unable to open the folder selector")
    if not selected:
        return None
    path = Path(selected).resolve()
    if not path.is_dir():
        raise RuntimeError("Selected external model folder does not exist")
    return path


def _external_model_index(roots: Any) -> dict[str, list[dict[str, Any]]]:
    """全部外部目录（每个目录都递归含嵌套子目录）的模型文件索引。"""
    index: dict[str, list[dict[str, Any]]] = {}
    extensions = _registered_model_extensions()
    # 分类映射与根目录解析只做一次：放到内层循环里做，文件一多就是分钟级
    official_names = _external_category_name_map()
    for root in _normalize_folders(roots):
        resolved_root = root.resolve()
        for directory, _, files in os.walk(root, onerror=lambda _: None):
            for filename in files:
                if Path(filename).suffix.lower() not in extensions:
                    continue
                path = (Path(directory) / filename).resolve()
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                index.setdefault(filename.lower(), []).append(
                    {
                        "name": filename,
                        "path": str(path),
                        "size": size,
                        "category_hint": _external_category_hint(path, resolved_root, official_names),
                        "root": str(resolved_root),
                    }
                )
    return index


def _external_model_index_for_names(
    roots: Any,
    wanted_names: set[str],
    category_hints: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Quickly find only the exact model filenames required by the current workflow."""
    index: dict[str, list[dict[str, Any]]] = {}
    wanted = {basename(name).lower() for name in wanted_names if basename(name)}
    folders = _normalize_folders(roots)
    if not folders or not wanted:
        return index
    extensions = _registered_model_extensions()
    remaining = set(wanted)
    # 同上：分类映射只构造一次，别放进逐文件的内层循环
    official_names = _external_category_name_map()

    def scan(search_root: Path, names: set[str], category_root: Path) -> None:
        for directory, _, files in os.walk(search_root, onerror=lambda _: None):
            for filename in files:
                key = filename.lower()
                if key not in names or Path(filename).suffix.lower() not in extensions:
                    continue
                path = (Path(directory) / filename).resolve()
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                index.setdefault(key, []).append(
                    {
                        "name": filename,
                        "path": str(path),
                        "size": size,
                        "category_hint": _external_category_hint(path, category_root, official_names),
                        "root": str(category_root),
                    }
                )

    normalized_hints = {
        basename(name).lower(): str(category)
        for name, category in (category_hints or {}).items()
        if basename(name) and category in DOWNLOAD_CATEGORY_ALIASES
    }
    for category in dict.fromkeys(normalized_hints.get(name) for name in wanted):
        if not category:
            continue
        category_names = {name for name in remaining if normalized_hints.get(name) == category}
        if not category_names:
            continue
        for root in folders:
            category_roots = []
            for alias in DOWNLOAD_CATEGORY_ALIASES[category]:
                category_roots.extend((root / alias, root / "models" / alias, root / "ComfyUI" / "models" / alias))
            for category_root in dict.fromkeys(category_roots):
                if category_root.is_dir() and category_names:
                    scan(category_root, category_names, root)
                    category_names.difference_update(index)
                    remaining.difference_update(index)
            if not remaining:
                return index

    # 命中不了的再按整个目录扫一遍：分类目录不在预期位置时也不至于漏掉（多层嵌套同理）
    for root in folders:
        if not remaining:
            break
        scan(root, remaining, root)
        remaining.difference_update(index)
    return index


async def _refresh_external_index(roots: Any) -> None:
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_KEY, EXTERNAL_INDEX_TASK, EXTERNAL_INDEX_BUILT_AT
    folders = _normalize_folders(roots)
    try:
        fresh_index = await asyncio.to_thread(_external_model_index, folders)
        EXTERNAL_INDEX_CACHE = fresh_index
        EXTERNAL_INDEX_KEY = tuple(str(path) for path in folders)
        EXTERNAL_INDEX_BUILT_AT = time.time()
    finally:
        EXTERNAL_INDEX_TASK = None


def _load_local_scan_roots() -> list[Path]:
    """本地扫描根目录列表（用于“扫描当前工作流”的真实存在性验证）。"""
    roots: list[Path] = []
    try:
        data = json.loads(LOCAL_SCAN_ROOTS_CONFIG.read_text(encoding="utf-8"))
        items = data.get("roots", []) if isinstance(data, dict) else []
        for item in items:
            try:
                path = Path(str(item)).expanduser().resolve()
            except (OSError, ValueError, RuntimeError):
                continue
            if path.is_dir():
                roots.append(path)
    except (OSError, ValueError, TypeError):
        pass
    return roots


def _save_local_scan_roots(values: list[str]) -> list[Path]:
    cleaned: list[Path] = []
    seen: set[str] = set()
    for item in values:
        try:
            path = Path(str(item)).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            continue
        key = str(path).casefold()
        if path.is_dir() and key not in seen:
            seen.add(key)
            cleaned.append(path)
    LOCAL_SCAN_ROOTS_CONFIG.write_text(
        json.dumps({"roots": [str(path) for path in cleaned]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    LOCAL_SCAN_CACHE["key"] = None
    LOCAL_SCAN_CACHE["index"] = {}
    return cleaned


def _model_payload_ok(path: Path) -> bool:
    """魔数级“真实模型文件”校验：防止同名残留、损坏或空文件被误判为可用。"""
    suffix = path.suffix.lower()
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
        size = path.stat().st_size
    except OSError:
        return False
    if size <= 0:
        return False
    if suffix == ".gguf":
        return head[:4] == b"GGUF"
    if suffix == ".safetensors":
        if len(head) < 8:
            return False
        header = int.from_bytes(head[:8], "little")
        return 0 < header < 100_000_000 and header + 8 < size
    return True


def _reset_local_scan_cache() -> None:
    LOCAL_SCAN_CACHE["key"] = None
    LOCAL_SCAN_CACHE["index"] = {}
    LOCAL_SCAN_CACHE["built_at"] = 0.0


def _iter_files(root: Path, budget: list[int]):
    """迭代 root 下（跳过隐藏目录与无关的大目录）的全部文件：yield (绝对路径, 文件名, 大小)。"""
    stack = [str(root)]
    while stack and budget[0] > 0:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        is_directory = entry.is_dir()
                    except OSError:
                        continue
                    if is_directory:
                        if not entry.name.startswith(".") and entry.name.casefold() not in LOCAL_SCAN_SKIP_DIRS:
                            stack.append(entry.path)
                        continue
                    try:
                        # Windows 上 DirEntry.stat() 的 st_size 直接来自目录读取结果，不需要额外系统调用
                        size = entry.stat().st_size
                    except OSError:
                        continue
                    budget[0] -= 1
                    yield entry.path, entry.name, size
        except OSError:
            continue


def _local_scan_index(roots: list[Path]) -> dict[str, list[dict[str, Any]]]:
    """{文件名(小写): [{path, size, rel, root}]}：扫描根目录下任意层级嵌套的全部文件。

    带 5 秒 TTL 缓存；下载完成或手动“重新扫描”时会主动失效，保证新落盘的文件马上可见。
    """
    now = time.time()
    key = tuple(str(root) for root in roots)
    cached = LOCAL_SCAN_CACHE.get("index")
    if cached and LOCAL_SCAN_CACHE.get("key") == key and now - float(LOCAL_SCAN_CACHE.get("built_at") or 0) < LOCAL_SCAN_TTL_SECONDS:
        return cached
    index: dict[str, list[dict[str, Any]]] = {}
    started = time.perf_counter()
    budget = [200_000]
    for root in roots:
        prefix = str(root).rstrip("\\/") + os.sep
        for full, filename, size in _iter_files(root, budget):
            index.setdefault(filename.casefold(), []).append({
                "path": full,
                "size": size,
                "rel": os.path.relpath(full, prefix).replace("\\", "/") if full.startswith(prefix) else filename,
                "root": str(root),
            })
    LOCAL_SCAN_CACHE["key"] = key
    LOCAL_SCAN_CACHE["index"] = index
    LOCAL_SCAN_CACHE["built_at"] = time.time()
    LOCAL_SCAN_CACHE["seconds"] = round(time.perf_counter() - started, 3)
    return index


def _trusted_expected_size(model: dict[str, Any]) -> int:
    """工作流自身声明、可作为“同一个文件”证据的期望大小。

    只采用工作流内嵌元数据的 source_size 和内置已知来源的大小；
    外部库 / 网盘候选的大小可能来自另一份不完整副本，不能用来否决本地文件。
    """
    known = KNOWN_MODEL_SOURCES.get(basename(str(model.get("name") or "")).lower()) or {}
    return _size_value(model.get("source_size")) or _size_value(known.get("size")) or 0


def _loadable_exact_files(
    category: str,
    wanted: str,
    expected: int,
    filename_list: Any = None,
) -> list[tuple[str, str, int]]:
    """在该节点模型分类的注册目录下（含任意层级嵌套子目录）找出文件名完全一致、且真实有效的文件。

    以 ComfyUI 自己的 get_filename_list 为准：能被列出来，节点就一定能加载。
    ``filename_list`` 传入本次扫描共享的目录列表记忆函数：缺失模型多时同一个分类只列一次，
    否则每个引用都会重新递归读盘（模型目录上万文件时这是扫描变慢的主因）。
    返回 [(相对模型目录的路径, 绝对路径, 大小)]。
    """
    lister = filename_list or folder_paths.get_filename_list
    try:
        listing = lister(category)
        folder_roots = [Path(path) for path in folder_paths.get_folder_paths(category)]
    except Exception:
        return []
    found: dict[str, tuple[str, str, int]] = {}
    for raw in listing:
        entry = normalize_path(str(raw))
        if basename(entry).casefold() != wanted:
            continue
        for root in folder_roots:
            path = root / entry
            try:
                if not path.is_file():
                    continue
                size = path.stat().st_size
            except OSError:
                continue
            if size > 0 and (not expected or size == expected) and _model_payload_ok(path):
                # 写回控件的必须是 get_filename_list 给的原样字符串（Windows 上是反斜杠），
                # 它才是下拉选项里的字面值；normalize 后的正斜杠写法过不了组合框校验。
                found[entry.casefold()] = (str(raw), str(path), size)
                break
    return list(found.values())


def _widget_current_value(payload: dict[str, Any], node_id: Any, widget_name: Any) -> Any:
    node = next(
        (
            item
            for item in (payload.get("nodes") or [])
            if isinstance(item, dict) and str(item.get("id")) == str(node_id)
        ),
        None,
    )
    widget = next(
        (
            item
            for item in ((node or {}).get("widgets") or [])
            if isinstance(item, dict) and item.get("name") == widget_name
        ),
        None,
    )
    return (widget or {}).get("value")


def _value_already_targets(value: Any, target: str) -> bool:
    if isinstance(value, str):
        return normalize_path(value).casefold() == normalize_path(target).casefold()
    if isinstance(value, list):
        return any(_value_already_targets(item, target) for item in value)
    if isinstance(value, dict):
        return any(_value_already_targets(item, target) for item in value.values())
    return False


def _match_local_models(
    payload: dict[str, Any],
    models: list[dict[str, Any]],
    roots: list[Path],
    filename_list: Any = None,
) -> dict[str, Any]:
    """在本地识别“已经下载到模型目录、只是嵌套在子目录里”的模型，并给出可直接加载的相对路径。

    确认标准（从严，防止误判；任一条件不满足即保持原状态）：
    1. 文件名与工作流引用完全一致（忽略大小写）；
    2. 文件位于引用它的节点所注册的模型目录下（允许任意层级的嵌套子目录），
       并且能被 ComfyUI 的 get_filename_list 列出 —— 节点一定能加载；
    3. 文件真实存在、非空、魔数校验通过；工作流声明了期望大小时字节数必须完全一致；
    4. 同名候选必须唯一；出现多个不同路径时无法确认，不自动处理。

    返回：
    - ready：所有引用它的节点都已确认可加载的模型（可从缺失列表移出），
      references 里带有每个控件应改成的真实相对路径；
    - relink：已确认可加载的部分引用（模型本身仍留在列表里，等其余引用解决）。
    """
    result: dict[str, Any] = {"ready": [], "relink": []}
    if not models:
        return result
    for model in models:
        wanted = basename(str(model.get("name") or "")).casefold()
        if not wanted:
            continue
        references = [
            reference
            for reference in (
                model.get("referencing_nodes")
                or ({"node_id": model.get("node_id"), "widget": model.get("widget"), "node_type": model.get("node_type")},)
            )
            if isinstance(reference, dict) and reference.get("node_id") is not None and reference.get("widget")
        ]
        if not references:
            continue
        expected = _trusted_expected_size(model)
        # 写法本身就不在下拉选项里（path_spelling）时，即便归一化后指向同一个文件，
        # 也要把控件值改成选项里的字面写法，否则组合框校验依旧判它缺失。
        spelling_hint = (model.get("match") or {}).get("reason") == "path_spelling"
        matched: list[dict[str, Any]] = []
        for reference in references:
            reference_type = reference.get("node_type")
            reference_widget = reference.get("widget")
            categories = list(_node_category_candidates(reference_type, reference_widget, model.get("name")))
            resolved = _node_registered_category(reference_type, reference_widget, model.get("name"))
            if resolved:
                # 已确定的分类排第一：同一个文件在多个候选目录下都列得出时，用它的相对路径
                categories = [resolved, *(category for category in categories if category != resolved)]
            found: dict[str, tuple[str, str, str, int]] = {}
            for category in categories:
                for relative_name, path, size in _loadable_exact_files(category, wanted, expected, filename_list):
                    # 同一个物理文件经多个候选目录列出（如 unet 与 diffusion_models）只算一个候选
                    found.setdefault(os.path.normcase(path), (category, relative_name, path, size))
            if len(found) != 1:
                continue
            category, relative_name, path, size = next(iter(found.values()))
            current = _widget_current_value(payload, reference.get("node_id"), reference.get("widget"))
            matched.append({
                "node_id": str(reference.get("node_id")),
                "widget": str(reference.get("widget")),
                "node_type": reference.get("node_type"),
                "category": category,
                "relative_name": relative_name,
                "current_value": current if isinstance(current, str) else None,
                "needs_relink": spelling_hint or not _value_already_targets(current, relative_name),
                "path": path,
                "size": size,
            })
        if not matched:
            continue
        record = {
            "name": model.get("name"),
            "category": matched[0]["category"],
            "path": matched[0]["path"],
            "size": matched[0]["size"],
            "verified_by": "exact_file_in_node_model_folder",
            "references": matched,
        }
        if len(matched) == len(references):
            result["ready"].append(record)
        else:
            result["relink"].append(record)
    for record in [*result["ready"], *result["relink"]]:
        for reference in record["references"]:
            reference.pop("path", None)
    return result


def _local_elsewhere(
    index: dict[str, list[dict[str, Any]]],
    model: dict[str, Any],
    limit: int = 5,
    validity: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """同名文件存在于扫描根目录的其他位置（节点读不到），只作提示，不自动处理。"""
    wanted = basename(str(model.get("name") or "")).casefold()
    items = []
    for candidate in index.get(wanted, [])[:limit]:
        path = candidate["path"]
        cached = (validity or {}).get(path)
        if cached is None:
            cached = _model_payload_ok(Path(path))
            if validity is not None:
                validity[path] = cached
        items.append({
            "path": path,
            "relative": candidate.get("rel", path),
            "size": candidate.get("size"),
            "valid": cached,
        })
    return items


def _local_elsewhere_many(
    index: dict[str, list[dict[str, Any]]],
    models: list[dict[str, Any]],
    limit: int = 5,
) -> list[list[dict[str, Any]]]:
    """批量算“别处同名”提示：一次线程调度算完，魔数校验结果按路径复用。"""
    validity: dict[str, bool] = {}
    return [_local_elsewhere(index, model, limit, validity) for model in models]


async def _external_candidates_index(
    roots: Any,
    wanted_names: set[str],
    category_hints: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return exact external matches, cache first, single directory walk per request at worst.

    索引热态（页面就绪时已预热）直接命中缓存，单次扫描外部这一步约 1 毫秒；冷态也只走一遍
    目录、按名单挑文件立刻作答，同时在后台把整份索引建好 —— 以前是每次扫描都按名单重走，
    这就是「打开工作流后要等好几秒」的主要成本。目录变更或超过 TTL 时后台刷新，
    当前这次仍用旧索引，不阻塞界面。
    """
    global EXTERNAL_INDEX_TASK
    folders = _normalize_folders(roots)
    if not folders:
        return {}
    key = tuple(str(path) for path in folders)
    if EXTERNAL_INDEX_KEY != key or not EXTERNAL_INDEX_CACHE:
        # 冷启动：先用「按名单遍历」立刻作答（1 秒级），同时后台把整份索引建好。
        # 绝不在请求里等整份索引 —— 那会把界面按在「正在识别」上动不了。
        if EXTERNAL_INDEX_TASK is None or EXTERNAL_INDEX_TASK.done():
            EXTERNAL_INDEX_TASK = asyncio.create_task(_refresh_external_index(folders))
        return await asyncio.to_thread(
            _external_model_index_for_names, folders, wanted_names, category_hints
        )
    if (
        time.time() - EXTERNAL_INDEX_BUILT_AT > EXTERNAL_INDEX_MAX_AGE
        and (EXTERNAL_INDEX_TASK is None or EXTERNAL_INDEX_TASK.done())
    ):
        EXTERNAL_INDEX_TASK = asyncio.create_task(_refresh_external_index(folders))
    wanted = {basename(name).lower() for name in wanted_names if basename(name)}
    # 只取这次点名要的几个文件，并复制一份：调用方会就地排序，不能让它动到共享缓存
    return {
        name: [dict(item) for item in EXTERNAL_INDEX_CACHE[name]]
        for name in wanted
        if EXTERNAL_INDEX_CACHE.get(name)
    }


def _external_source_file(source_value: str, roots: Any) -> tuple[Path, Any]:
    """校验源文件确实落在已配置的外部模型目录内，返回 (源路径, 目录清单)。"""
    folders = _normalize_folders(roots)
    if not folders:
        raise web.HTTPBadRequest(text="External model folder is not configured")
    source = Path(source_value).expanduser().resolve()
    # 允许的源：配置里的任意一个外部目录（含其嵌套子目录）
    inside = False
    for root in folders:
        try:
            source.relative_to(root)
        except ValueError:
            continue
        inside = True
        break
    if not inside:
        raise web.HTTPBadRequest(text="Source file is outside the configured external model folders")
    if not source.is_file():
        raise web.HTTPBadRequest(text="External model file no longer exists")
    return source, folders


def _transfer_external_model(
    source_value: str,
    wanted_name: str,
    category: str,
    roots: Any,
    action: str = "move",
) -> dict[str, Any]:
    """把外部模型库里的文件搬进（或复制进）官方模型目录。

    action="move" 与旧行为完全一致；action="copy" 只复制，源文件留在原处。
    """
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_KEY
    if action not in {"move", "copy"}:
        raise web.HTTPBadRequest(text="Unknown transfer action")
    source, _folders = _external_source_file(source_value, roots)
    if basename(wanted_name).casefold() != source.name.casefold():
        raise web.HTTPBadRequest(text="External model file no longer matches the missing model")
    if not _is_model_payload(source):
        raise web.HTTPBadRequest(text="External file is not a valid model payload")

    target_dir = _target_directory(category)
    relative_name = _official_relative_model_name(source.name, category)
    target = (target_dir / relative_name).resolve()
    try:
        target.relative_to(target_dir)
    except ValueError as error:
        raise web.HTTPBadRequest(text="Invalid target model path") from error
    if target.exists():
        raise web.HTTPConflict(text=f"Model already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    size = source.stat().st_size
    if action == "copy":
        try:
            shutil.copy2(str(source), str(target))
        except OSError:
            # 复制中断时不能留下半截文件，否则下次会被当成“已存在的模型”
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    else:
        shutil.move(str(source), str(target))
    EXTERNAL_INDEX_CACHE = {}
    EXTERNAL_INDEX_KEY = None
    _clear_filename_cache(category)
    return {
        "moved": action == "move",
        "copied": action == "copy",
        "action": action,
        "filename": target.name,
        "relative_name": relative_name.as_posix(),
        "category": category,
        "path": str(target),
        "source_path": str(source),
        "size": size,
    }


def _move_external_model(source_value: str, wanted_name: str, category: str, roots: Any) -> dict[str, Any]:
    return _transfer_external_model(source_value, wanted_name, category, roots, "move")


def _reveal_external_model(source_value: str, roots: Any) -> dict[str, Any]:
    """在资源管理器中定位外部模型文件（不移动、不复制，只打开所在目录并选中）。"""
    source, _folders = _external_source_file(source_value, roots)
    if os.name != "nt":
        raise web.HTTPBadRequest(text="Revealing files in Explorer is only supported on Windows")
    try:
        # explorer 的 /select 必须整体带引号，否则含空格的路径会被截断；它的退出码恒为 1，不能拿来判成败。
        # 这里传字符串命令行走 CreateProcess，路径里的空格不会被 list2cmdline 折成 “/select,” 一起加引号。
        subprocess.Popen(f'explorer /select,"{source}"')
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"Cannot open Explorer: {error}") from error
    return {"ok": True, "path": str(source), "name": source.name}


async def _get_json(session: aiohttp.ClientSession, url: str) -> Any:
    try:
        async with session.get(url, headers={"User-Agent": "ComfyUI_FindModels/1.0"}) as response:
            if response.status == 200:
                return await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    return None


async def _remote_size(session: aiohttp.ClientSession, candidate: dict[str, Any]) -> None:
    url = candidate.get("url")
    if candidate.get("size") or not _allowed_download_url(url):
        return
    try:
        async with session.head(url, allow_redirects=True, headers={"User-Agent": "Mozilla/5.0 ComfyUI_FindModels/1.4.0"}) as response:
            size = _size_value(
                response.headers.get("X-Linked-Size")
                or response.headers.get("X-File-Size")
                or response.headers.get("Content-Length")
            )
            candidate["size"] = size if size and size >= 1024 else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass


async def _validate_web_candidate(session: aiohttp.ClientSession, candidate: dict[str, Any]) -> dict[str, Any] | None:
    url = candidate.get("url")
    if not _allowed_download_url(url):
        return None
    try:
        async with session.head(
            url,
            allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 ComfyUI_FindModels/1.5.0"},
        ) as response:
            if response.status != 200 or not _allowed_download_url(str(response.url)):
                return None
            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" in content_type or "application/json" in content_type:
                return None
            await _remote_size(session, candidate)
            return candidate
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return None


async def _civitai_candidates(session: aiohttp.ClientSession, name: str) -> list[dict[str, Any]]:
    query = quote(_safe_query(name))
    data = await _get_json(session, f"https://civitai.com/api/v1/models?query={query}&limit=4")
    candidates = []
    for model in (data or {}).get("items", []):
        for version in model.get("modelVersions", [])[:2]:
            for file in version.get("files", []):
                file_name = file.get("name", "")
                download_url = file.get("downloadUrl")
                if _is_https_url(download_url) and file_name:
                    candidates.append(
                        {
                            "provider": "Civitai",
                            "model": model.get("name"),
                            "name": file_name,
                            "url": download_url,
                            "size": _size_value(file.get("sizeKB"), 1024),
                            "confidence": round(
                                SequenceMatcher(None, normalized_stem(name), normalized_stem(file_name)).ratio(),
                                3,
                            ),
                        }
                    )
    return candidates


async def _huggingface_candidates(session: aiohttp.ClientSession, name: str) -> list[dict[str, Any]]:
    query = quote(_safe_query(name))
    models = await _get_json(session, f"https://huggingface.co/api/models?search={query}&limit=4&full=true")
    candidates = []
    for model in models or []:
        repo_id = model.get("id")
        if not repo_id:
            continue
        for sibling in model.get("siblings", []):
            file_name = sibling.get("rfilename", "")
            if not file_name or "." + file_name.rsplit(".", 1)[-1].lower() not in MODEL_EXTENSIONS:
                continue
            confidence = SequenceMatcher(None, normalized_stem(name), normalized_stem(file_name)).ratio()
            if confidence >= 0.45:
                candidates.append(
                    {
                        "provider": "Hugging Face",
                        "model": repo_id,
                        "name": basename(file_name),
                        "url": f"https://huggingface.co/{repo_id}/resolve/main/{quote(file_name)}",
                        "size": _size_value(sibling.get("size") or (sibling.get("lfs") or {}).get("size")),
                        "confidence": round(confidence, 3),
                    }
                )
    return candidates


async def _quark_json(
    session: aiohttp.ClientSession, method: str, path: str, *, share_id: str, data: Any = None
) -> Any:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://pan.quark.cn",
        "Referer": f"https://pan.quark.cn/s/{share_id}",
        "User-Agent": QUARK_USER_AGENT,
    }
    cookie = _load_quark_cookie()
    if cookie:
        headers["Cookie"] = cookie
    url = f"{QUARK_API}{path}"
    try:
        async with session.request(method, url, json=data, headers=headers) as response:
            return await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        pass
    return None


async def _quark_candidates_walk(
    session: aiohttp.ClientSession, name: str, category: str, library: dict[str, str]
) -> list[dict[str, Any]]:
    """逐层遍历单个分享库寻找同名 / 高置信相似文件（索引不可用时的兜底，单库可达 1 分钟以上）。"""
    share_id = library["share_id"]
    token_data = await _quark_json(
        session,
        "POST",
        "/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
        share_id=share_id,
        data={"pwd_id": share_id, "passcode": _library_passcode(share_id)},
    )
    stoken = ((token_data or {}).get("data") or {}).get("stoken")
    if not stoken:
        return []

    queue = ["0"]
    visited = set()
    candidates = []
    wanted = normalized_stem(name)
    wanted_filename = basename(name).casefold()
    preferred_folders = QUARK_CATEGORY_FOLDERS.get(category, {category})
    while queue and len(visited) < 2000:
        directory = queue.pop(0)
        if directory in visited:
            continue
        visited.add(directory)
        page = 1
        while page <= 100:
            query = (
                f"/share/sharepage/detail?pr=ucpro&fr=pc&pwd_id={quote(share_id)}"
                f"&stoken={quote(stoken, safe='')}&pdir_fid={quote(directory)}&force=0"
                f"&_page={page}&_size=200&_sort=file_type:asc,file_name:asc"
            )
            detail = await _quark_json(session, "GET", query, share_id=share_id)
            items = ((detail or {}).get("data") or {}).get("list", [])
            if not isinstance(items, list):
                break
            for item in items:
                item_name = str(item.get("file_name", ""))
                if item.get("dir"):
                    if item_name.lower() in preferred_folders:
                        queue.insert(0, item["fid"])
                    else:
                        queue.append(item["fid"])
                    continue
                if not item_name.lower().endswith(tuple(MODEL_EXTENSIONS)):
                    continue
                confidence = SequenceMatcher(None, wanted, normalized_stem(item_name)).ratio()
                if item_name.casefold() == wanted_filename or confidence >= 0.62:
                    browse_url = _quark_share_url(share_id, directory) or library["url"]
                    candidates.append(
                        {
                            "provider": library["name"],
                            "name": item_name,
                            "url": browse_url,
                            "browse_url": browse_url,
                            "confidence": 1.0 if item_name.casefold() == wanted_filename else round(confidence, 3),
                            "size": _size_value(item.get("size")),
                            # 与索引路径保持一致：只带定位信息，访问令牌由后端按当前用户 Cookie 现场刷新
                            "quark": {
                                "share_id": share_id,
                                "fid": item.get("fid"),
                                "filename": item_name,
                                "dir_fid": directory,
                            },
                        }
                    )
                    if item_name.casefold() == wanted_filename:
                        return candidates
            if len(items) < 200:
                break
            page += 1
    return candidates


QUARK_SHARE_HOSTS = {"pan.quark.cn"}
QUARK_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9]{4,64}$")
_QUARK_LIB_CACHE: tuple[float, list[dict[str, str]]] | None = None
_QUARK_PWD_CACHE: tuple[float, dict[str, dict[str, Any]]] | None = None


def _parse_quark_share(value: Any) -> str:
    """从分享链接或裸 share_id 中取出 share_id；无法识别时返回空串。

    接受 `https://pan.quark.cn/s/<id>`、带 `?pwd=`/`?fid=` 的变体、以及直接粘贴的 id。
    只认 pan.quark.cn，避免把任意 URL 当成模型库存下来。
    """
    text = str(value or "").strip().strip("<>\"'")
    if not text:
        return ""
    if "://" in text or "/" in text:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        if parsed.scheme not in {"http", "https"}:
            return ""
        if (parsed.hostname or "").lower() not in QUARK_SHARE_HOSTS:
            return ""
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 2 or parts[0].lower() != "s":
            return ""
        candidate = parts[1]
    else:
        candidate = text
    candidate = candidate.split("?")[0].split("#")[0].strip()
    return candidate if QUARK_SHARE_ID_RE.match(candidate) else ""


def _normalize_quark_library(item: Any, index: int = 0) -> dict[str, str] | None:
    """把一条配置规整成 {name, share_id, url}；share_id 不可解析时返回 None。"""
    if not isinstance(item, dict):
        return None
    share_id = _parse_quark_share(item.get("share_id") or item.get("url") or "")
    if not share_id:
        return None
    name = re.sub(r"\s+", " ", str(item.get("name") or "")).strip()[:40]
    return {
        "name": name or f"夸克模型库 {index + 1}",
        "share_id": share_id,
        # 统一用规范链接，避免把带 pwd/fid 参数、甚至钓鱼域名的地址存成“官方入口”
        "url": f"https://pan.quark.cn/s/{share_id}",
    }


def _quark_libraries() -> list[dict[str, str]]:
    """当前生效的模型库列表：只读用户本机配置，缺省为空（不内置任何库）。"""
    global _QUARK_LIB_CACHE
    try:
        mtime = QUARK_LIBRARIES_CONFIG.stat().st_mtime
    except OSError:
        return []
    cached = _QUARK_LIB_CACHE
    if cached is not None and cached[0] == mtime:
        return [dict(item) for item in cached[1]]
    try:
        raw = json.loads(QUARK_LIBRARIES_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        # 读不出来按“未配置”处理：默认列表本来就是空的，回退不会凭空多出分享链接
        print(f"[ComfyUI_FindModels] 读取模型库配置失败，按未配置处理：{error}", flush=True)
        return []
    items = raw.get("libraries") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    libraries: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        normalized = _normalize_quark_library(item, index)
        if normalized and normalized["share_id"] not in seen:
            seen.add(normalized["share_id"])
            libraries.append(normalized)
    # 读出来就按下标扶正自动名：历史数据可能是错位的（第 8 项叫「夸克模型库 9」），
    # 用户不动列表也要看到正确编号；不在这里落盘，下次增删改时自然写回。
    libraries = _renumber_quark_names(libraries)
    _QUARK_LIB_CACHE = (mtime, [dict(item) for item in libraries])
    return libraries


def _save_quark_libraries(libraries: list[dict[str, str]]) -> None:
    """原子落盘并让索引失效（库变了还查旧索引 = 查不到新库的文件）。"""
    global _QUARK_INDEX, _QUARK_LIB_CACHE
    payload = {
        "version": 1,
        "updated_at": time.time(),
        "libraries": [
            {"name": item["name"], "share_id": item["share_id"], "url": item["url"]}
            for item in libraries
        ],
    }
    try:
        QUARK_LIBRARIES_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        temp = QUARK_LIBRARIES_CONFIG.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(QUARK_LIBRARIES_CONFIG)
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"写入模型库配置失败：{error}") from error
    _QUARK_LIB_CACHE = None
    _QUARK_INDEX = None


def _move_quark_library(
    libraries: list[dict[str, str]], share_id: str, target: Any
) -> tuple[list[dict[str, str]], int, str]:
    """把 `share_id` 那条库挪到 `target` 位置，返回 `(新列表, 新下标, 未移动原因)`。

    纯函数：不落盘、不联网，方便单测锁住边界行为。约定：
    - `target` 按 0 起算；拖到列表顶部就是 0，拖到底部就是最后一位；
    - 超出范围的目标按边界钳制（前端在顶部/底部附近松手时难免会多算一格）；
    - 目标等于原位置、`target` 不是整数、`share_id` 不在列表里，都算「没移动」，
      第三个返回值说明原因，调用方据此给出如实的提示而不是假装成功。
    """
    source = next(
        (position for position, item in enumerate(libraries) if item.get("share_id") == share_id),
        -1,
    )
    if source < 0:
        return list(libraries), -1, "missing"
    try:
        index = int(target)
    except (TypeError, ValueError):
        return list(libraries), -1, "target"
    index = max(0, min(index, len(libraries) - 1))
    if index == source:
        return list(libraries), -1, "same"
    updated = list(libraries)
    # 先摘出再插入：这样 `target` 就是“移动之后的下标”，与界面上看到的第 N 项一致
    updated.insert(index, updated.pop(source))
    return updated, index, ""


QUARK_AUTO_NAME = re.compile(r"^夸克模型库(?:\s*\d+)?$")


def _renumber_quark_names(libraries: list[dict[str, str]]) -> list[dict[str, str]]:
    """把自动命名的库名按下标重写，返回新列表（不改动入参）。

    名字里的数字是「新增那一刻的条数」，移动 / 删除之后就和真实序号对不上了：
    实测出现过第 8 项叫「夸克模型库 9」、第 9 项叫「夸克模型库 8」。
    只有自动名（`夸克模型库` / `夸克模型库 3`）跟位置走，用户自己写的备注名一个字都不动。
    """
    result: list[dict[str, str]] = []
    for position, item in enumerate(libraries):
        entry = dict(item)
        name = str(entry.get("name") or "").strip()
        if not name or QUARK_AUTO_NAME.match(name):
            entry["name"] = f"夸克模型库 {position + 1}"
        result.append(entry)
    return result


def _load_library_check() -> dict[str, Any]:
    """读取上一次模型库链接检测的落盘结论（读不到就当没检测过）。"""
    try:
        raw = json.loads(QUARK_LIBRARY_CHECK_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_library_check(state: dict[str, Any]) -> None:
    try:
        QUARK_LIBRARY_CHECK_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        temp = QUARK_LIBRARY_CHECK_CONFIG.with_suffix(".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(QUARK_LIBRARY_CHECK_CONFIG)
    except OSError as error:
        print(f"[ComfyUI_FindModels] 写入模型库检测结果失败：{error}", flush=True)


def _library_check_snapshot() -> dict[str, Any]:
    """界面用的检测摘要：结论 + 时间 + 是否正在检测 + 上次异常。"""
    saved = _load_library_check()
    results = saved.get("results")
    return {
        "at": float(saved.get("at") or 0),
        "source": str(saved.get("source") or ""),
        "skipped": str(saved.get("skipped") or ""),
        "results": [item for item in results if isinstance(item, dict)] if isinstance(results, list) else [],
        "running": bool(LIBRARY_CHECK_STATE.get("running")),
        "error": str(LIBRARY_CHECK_STATE.get("error") or ""),
    }


QUARK_PASSCODE_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")


def _normalize_passcode(value: Any) -> str:
    """规整提取码：夸克官方是 4 位字母数字，这里放宽到 1-8 位以兼容个别变体。

    这里只做格式校验；能不能用由联网校验决定（见 :func:`_verify_passcode_now`），
    结论落在 ``verified`` 上，不在这里猜。
    """
    text = re.sub(r"\s+", "", str(value or "")).strip()
    return text if QUARK_PASSCODE_RE.match(text) else ""


def _passcode_verified(value: Any) -> bool | None:
    """把落盘/接口里的校验结论归一成 True / False / None（None = 还没校验过）。"""
    if value is True:
        return True
    if value is False:
        return False
    return None


def _quark_passcodes() -> dict[str, dict[str, Any]]:
    """读取本机保存的提取码：{share_id: {code, verified, verified_at, updated_at}}。

    ``verified`` 是唯一状态字段：True = 夸克接受了这组码，False = 被拒绝，
    None = 还没联网校验过。旧版文件里的 ``invalid`` 只作为 False 的迁移来源读入，
    新写入不再产生该字段（两套状态会让界面判据分裂）。
    读不出来按“没有提取码”处理：宁可让用户重填一次，也不凭猜测往地址里拼 pwd。
    """
    global _QUARK_PWD_CACHE
    try:
        mtime = QUARK_PASSCODES_CONFIG.stat().st_mtime
    except OSError:
        return {}
    cached = _QUARK_PWD_CACHE
    if cached is not None and cached[0] == mtime:
        return {key: dict(value) for key, value in cached[1].items()}
    try:
        raw = json.loads(QUARK_PASSCODES_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = raw.get("passcodes") if isinstance(raw, dict) else raw
    if not isinstance(items, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for key, value in items.items():
        share_id = _parse_quark_share(str(key))
        if not share_id or not isinstance(value, dict):
            continue
        code = _normalize_passcode(value.get("code"))
        if not code:
            continue
        verified = _passcode_verified(value.get("verified"))
        if verified is None and value.get("invalid") is True:
            # 1.51/1.52 的旧字段：用户手点过「标记失效」，等价于校验未通过
            verified = False
        cleaned[share_id] = {
            "code": code,
            "verified": verified,
            "verified_at": float(value.get("verified_at") or 0),
            "updated_at": float(value.get("updated_at") or 0),
        }
    _QUARK_PWD_CACHE = (mtime, {key: dict(value) for key, value in cleaned.items()})
    return cleaned


def _save_quark_passcodes(mapping: dict[str, dict[str, Any]]) -> None:
    """原子落盘提取码。只写本机文件，不触发索引重建，也不发任何网络请求。"""
    global _QUARK_PWD_CACHE
    payload = {
        "version": 2,
        "updated_at": time.time(),
        "passcodes": {
            share_id: {
                "code": code,
                "verified": _passcode_verified(item.get("verified")),
                "verified_at": float(item.get("verified_at") or 0),
                "updated_at": float(item.get("updated_at") or time.time()),
            }
            for share_id, item in mapping.items()
            for code in [_normalize_passcode(item.get("code"))]
            if code
        },
    }
    try:
        QUARK_PASSCODES_CONFIG.parent.mkdir(parents=True, exist_ok=True)
        temp = QUARK_PASSCODES_CONFIG.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(QUARK_PASSCODES_CONFIG)
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"写入提取码配置失败：{error}") from error
    _QUARK_PWD_CACHE = None


def _library_passcode(share_id: Any) -> str:
    """给 ``share_token`` 用的提取码；没有就返回空串。

    索引、直链与客户端转存都从这里取码，保证「界面说链接正常」与「真的能列出文件」
    是同一件事。读取失败一律返回空串，绝不因为读配置出错而打断下载链路。
    """
    key = _parse_quark_share(str(share_id or ""))
    if not key:
        return ""
    try:
        return str((_quark_passcodes().get(key) or {}).get("code") or "")
    except Exception:  # noqa: BLE001 - 读配置失败不能影响索引/下载
        return ""


def _prune_passcodes(
    mapping: dict[str, dict[str, Any]], libraries: list[dict[str, str]]
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """只保留仍在模型库列表里的提取码。

    分享链接被替换后 share_id 会变，旧码对新链接毫无意义；留着会让界面误以为
    “已经配好了”，所以这里顺手剔除并回报被剔除的 id，由前端给出“需要重新输入”。
    """
    alive = {item["share_id"] for item in libraries}
    kept = {key: value for key, value in mapping.items() if key in alive}
    dropped = [key for key in mapping if key not in alive]
    return kept, dropped


def _quark_passcode_payload(mapping: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """界面用的提取码载荷：只包含当前列表里仍有效的条目。"""
    libraries = _quark_libraries()
    current = _quark_passcodes() if mapping is None else mapping
    kept, dropped = _prune_passcodes(current, libraries)
    return {
        "ok": True,
        "passcodes": {
            share_id: {
                "code": item.get("code") or "",
                "verified": _passcode_verified(item.get("verified")),
                "verified_at": float(item.get("verified_at") or 0),
                "updated_at": float(item.get("updated_at") or 0),
            }
            for share_id, item in kept.items()
        },
        "pruned": dropped,
    }


def _library_probe_reason(token_data: Any) -> str:
    """把分享 token 的响应翻成一句人话；可达时返回空串。"""
    data = (token_data or {}).get("data") or {}
    if isinstance(data, dict) and data.get("stoken"):
        return ""
    if token_data is None:
        return "请求失败：无法访问夸克接口（网络或代理异常）"
    message = str((token_data or {}).get("message") or "").strip()
    lowered = message.lower()
    if "passcode" in lowered or "提取码" in message:
        return LIBRARY_PASSCODE_REASON
    if message:
        return message[:80]
    return "分享链接不可访问（可能已失效或已取消分享）"


def _library_needs_passcode(reason: Any) -> bool:
    """结论是不是「卡在提取码上」。

    可能是还没填码，也可能是填了但被夸克拒绝 —— 两者都靠本地 ``verified`` 区分，
    调用方不要再自己猜。行状态、告警条、检测反馈三处共用这一条判据。
    """
    text = str(reason or "")
    return LIBRARY_PASSCODE_REASON in text or "passcode" in text.lower()


async def _probe_library_links(
    libraries: list[dict[str, str]],
    passcodes: dict[str, dict[str, Any]] | None = None,
    timeout: aiohttp.ClientTimeout | None = None,
) -> list[dict[str, Any]]:
    """逐个请求分享 token，判断链接是否仍可访问；不读目录、不建索引。

    本机保存过提取码的库会带码请求 —— 这就是「启动时联网校验提取码」的落点。
    返回里三个字段各管一件事，调用方不要互相替代：

    - ``reachable``：链接本身能不能进（带码通过也算）
    - ``needs_passcode``：是不是卡在提取码（没码或被拒）
    - ``passcode_ok``：True = 码被接受；False = 码被拒绝；None = 没带码或无法判定
    """
    codes = _quark_passcodes() if passcodes is None else passcodes
    results: list[dict[str, Any]] = []
    async with aiohttp.ClientSession(timeout=timeout or SOURCE_TIMEOUT, trust_env=True) as session:
        for position, library in enumerate(libraries):
            share_id = library["share_id"]
            code = str((codes.get(share_id) or {}).get("code") or "")
            token_data = await _quark_json(
                session,
                "POST",
                "/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
                share_id=share_id,
                data={"pwd_id": share_id, "passcode": code},
            )
            reason = _library_probe_reason(token_data)
            if not reason:
                passcode_ok: bool | None = True if code else None
            elif code and _library_needs_passcode(reason):
                # 带码仍被判缺码 = 夸克拒绝了这个码。网络异常不走这条，避免误标失效。
                passcode_ok = False
            else:
                passcode_ok = None
            results.append({
                "index": position,
                "name": library["name"],
                "share_id": share_id,
                "url": library["url"],
                "reachable": not reason,
                "reason": reason,
                # 显式分开上报：前端不必再靠 reason 文本猜这一行是「缺码」还是「真失效」
                "needs_passcode": _library_needs_passcode(reason),
                "passcode_used": bool(code),
                "passcode_ok": passcode_ok,
                "checked_at": time.time(),
            })
    return results


def _apply_passcode_verdicts(
    passcodes: dict[str, dict[str, Any]], results: list[dict[str, Any]]
) -> bool:
    """把本轮探测的校验结论写回提取码表；返回是否有变化。

    只有 ``passcode_ok`` 明确为 True/False 才落盘：网络异常时它是 None，此时保留
    上一次的结论，不能因为一次超时就把用户的码标成失效。
    """
    by_share = {str(item.get("share_id") or ""): item for item in results if item.get("share_id")}
    changed = False
    now = time.time()
    for share_id, item in passcodes.items():
        probed = by_share.get(share_id)
        if not probed or not probed.get("passcode_used"):
            continue
        verdict = _passcode_verified(probed.get("passcode_ok"))
        if verdict is None or item.get("verified") is verdict:
            continue
        item["verified"] = verdict
        item["verified_at"] = now
        changed = True
    return changed


async def _verify_passcode_now(share_id: str, code: str) -> bool | None:
    """单条提取码联网校验：True / False / None（网络异常，判定不了）。"""
    library = {"name": "", "share_id": share_id, "url": _quark_share_url(share_id)}
    try:
        results = await _probe_library_links(
            [library], {share_id: {"code": code}}, timeout=PASSCODE_VERIFY_TIMEOUT
        )
    except Exception as error:  # noqa: BLE001 - 校验失败不应影响保存本身
        print(f"[ComfyUI_FindModels] 提取码校验异常：{type(error).__name__}: {error}", flush=True)
        return None
    return _passcode_verified(results[0].get("passcode_ok")) if results else None


async def _run_library_check(source: str) -> dict[str, Any]:
    """检测全部已添加的模型库链接并落盘结论（启动自动检测与「检测全部链接」共用）。

    带码探测的结论会同时回写 ``quark_passcodes.json``，所以启动即完成一次提取码校验。
    """
    if LIBRARY_CHECK_STATE.get("running"):
        return _library_check_snapshot()
    libraries = _quark_libraries()
    passcodes = _quark_passcodes()
    LIBRARY_CHECK_STATE.update({"running": True, "started_at": time.time(), "error": ""})
    try:
        if not libraries:
            state = {"at": time.time(), "source": source, "skipped": "empty", "results": []}
        else:
            results = await _probe_library_links(libraries, passcodes)
            if _apply_passcode_verdicts(passcodes, results):
                await asyncio.to_thread(_save_quark_passcodes, passcodes)
            state = {"at": time.time(), "source": source, "skipped": "", "results": results}
        await asyncio.to_thread(_save_library_check, state)
    except Exception as error:  # noqa: BLE001 - 检测失败不能影响插件启动
        LIBRARY_CHECK_STATE["error"] = f"{type(error).__name__}: {error}"
    finally:
        # 先落 running=False 再取快照，否则界面会一直显示“正在检测”
        LIBRARY_CHECK_STATE["running"] = False
    return _library_check_snapshot()


def _start_library_check_thread(delay: float = LIBRARY_CHECK_STARTUP_DELAY) -> None:
    """ComfyUI 启动后自动检测所有模型库链接（后台线程，不阻塞启动）。"""
    if getattr(sys, "_findmodels_library_check_started", False):
        return
    sys._findmodels_library_check_started = True  # 热重载时避免重复起线程

    def runner() -> None:
        time.sleep(max(0.0, delay))
        try:
            state = asyncio.run(_run_library_check("startup"))
        except Exception as error:  # noqa: BLE001
            print(f"[ComfyUI_FindModels] 启动时模型库检测失败：{type(error).__name__}: {error}", flush=True)
            return
        if state.get("results"):
            # 「需要提取码」不算失效：可能还没填，也可能填了但被拒 —— 后者由 passcode_ok 指出。
            failed = [
                item for item in state["results"]
                if not item.get("reachable") and not _library_needs_passcode(item.get("reason"))
            ]
            waiting = [
                item for item in state["results"]
                if _library_needs_passcode(item.get("reason"))
            ]
            rejected = [item for item in waiting if item.get("passcode_ok") is False]
            scope = f"{len(state['results'])} 个模型库链接，{len(failed)} 个不可访问"
            if failed:
                scope += "：" + "、".join(str(item.get("name") or "") for item in failed)
            if waiting:
                scope += f"；{len(waiting)} 个需要提取码：" + "、".join(
                    str(item.get("name") or "") for item in waiting
                )
            if rejected:
                scope += f"（其中 {len(rejected)} 个提取码校验未通过）"
            print(f"[ComfyUI_FindModels] 启动检测完成：{scope}", flush=True)

    threading.Thread(target=runner, name="findmodels-library-check", daemon=True).start()


def _quark_library_payload(libraries: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """模型库列表的统一响应体。

    所有库（用户添加的、第 3 个之后的）在结构上完全一致：
    只带序号 / 名称 / share_id / 链接，不区分“内置”与“自定义”。
    匹配与下载逻辑只认这个列表的顺序，因此新增库自动获得与库 1、库 2 相同的能力。
    列表里同时带上最近一次链接检测结论（reachable / reason / checked_at）。
    """
    current = libraries if libraries is not None else _quark_libraries()
    check = _library_check_snapshot()
    by_share = {
        str(item.get("share_id") or ""): item for item in check["results"] if item.get("share_id")
    }
    entries: list[dict[str, Any]] = []
    for position, item in enumerate(current):
        entry: dict[str, Any] = {**item, "index": position}
        probed = by_share.get(item["share_id"])
        if probed:
            entry["reachable"] = bool(probed.get("reachable"))
            entry["reason"] = str(probed.get("reason") or "")
            entry["needs_passcode"] = _library_needs_passcode(entry["reason"])
            entry["checked_at"] = float(probed.get("checked_at") or check["at"] or 0)
        entries.append(entry)
    return {
        "libraries": entries,
        "count": len(entries),
        "max": 12,
        "link_check": check,
    }


def _quark_library_scope_text(count: int | None = None) -> str:
    """查库范围的统一文案：数量取自当前配置，不再写死“库 1/2”。"""
    total = len(_quark_libraries()) if count is None else int(count)
    return f"{total} 个夸克模型库" if total else "当前配置的夸克模型库"


def _quark_index() -> QuarkLibraryIndex:
    """夸克模型库文件索引（进程内单例，落盘在 quark_library_index.json）。"""
    global _QUARK_INDEX
    if _QUARK_INDEX is None:
        _QUARK_INDEX = QuarkLibraryIndex(
            QUARK_INDEX_CONFIG,
            _quark_libraries(),
            user_agent=QUARK_USER_AGENT,
            cookie=_load_quark_cookie,
            # 索引与直链共用同一份提取码：否则「界面显示链接正常」却搜不到文件
            passcode=_library_passcode,
            api_base=QUARK_API,
            extensions=tuple(MODEL_EXTENSIONS),
            stem_func=normalized_stem,
        )
    return _QUARK_INDEX


def _quark_share_url(share_id: Any, dir_fid: Any = "") -> str:
    """夸克分享页直达链接。

    分享页根地址是官方稳定入口；目录 fid 作为查询参数附加，夸克网页不识别时会忽略，
    仍能正常打开分享页 —— 属于渐进增强，不会因为参数不被识别而跳转失败。
    """
    share = str(share_id or "").strip()
    if not share:
        return ""
    url = f"https://pan.quark.cn/s/{share}"
    folder = str(dir_fid or "").strip()
    if folder and folder != "0":
        url = f"{url}?fid={quote(folder)}"
    return url


def _quark_candidate(hit: dict[str, Any], confidence: float) -> dict[str, Any]:
    browse_url = _quark_share_url(hit.get("share_id"), hit.get("dir_fid")) or str(hit.get("url") or "")
    return {
        "provider": hit.get("provider") or "夸克模型库",
        "name": hit["file_name"],
        "url": browse_url,
        "browse_url": browse_url,
        "confidence": confidence,
        "size": _size_value(hit.get("size")),
        # 只下发定位所需的最小信息；fid_token / stoken 属于访问令牌，
        # 由后端按当前访问者的 Cookie 现场刷新，绝不经过接口返回。
        "quark": {
            "share_id": hit.get("share_id"),
            "fid": hit.get("fid"),
            "filename": hit["file_name"],
            "dir_fid": hit.get("dir_fid"),
        },
    }


async def _quark_candidates(
    session: aiohttp.ClientSession,
    name: str,
    category: str,
    library: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """夸克模型库候选：完全同名 + 高置信相似文件，按配置里的库顺序排序。

    走持久化文件索引，单次查询毫秒级。旧的逐层遍历在第一个库找不到时要把所有库翻一遍，
    单次 1~2 分钟，超过前端 60 秒请求超时 —— 这正是“自动下载未启动：Fetch timeout”的根因。
    索引不可用时才回退到逐层遍历。
    """
    try:
        index = _quark_index()
        exact = [_quark_candidate(hit, 1.0) for hit in await index.lookup(name)]
        similar = [_quark_candidate(hit, hit["confidence"]) for hit in await index.similar(name)]
    except LibraryIndexError as error:
        if library is None:
            raise
        print(f"[ComfyUI_FindModels] 夸克模型库索引不可用，回退逐层遍历：{error.message}", flush=True)
        return await _quark_candidates_walk(session, name, category, library)
    return [*exact, *similar]


def _memoized_filename_list(ttl: float | None = None):
    """一次扫描内复用各模型目录列表。

    默认（``ttl=None``）在整个请求生命周期内不过期：同一份工作流的缺失模型很多时，
    每个引用都要在某几个分类里找同名文件，重复调 ``get_filename_list`` 会在模型目录
    mtime 变化时反复递归读盘，扫描耗时随缺失模型数量线性膨胀。
    """
    cache: dict[str, list[str]] = {}
    state: dict[str, float] = {"deadline": 0.0 if ttl is None else time.perf_counter() + ttl}

    def get(category: str) -> list[str]:
        if ttl is not None and time.perf_counter() > state["deadline"]:
            cache.clear()
            state["deadline"] = time.perf_counter() + ttl
        if category not in cache:
            # 插件源码目录不是模型目录：读了也是白读，还最费时
            cache[category] = [] if category in LISTING_SKIP_CATEGORIES else folder_paths.get_filename_list(category)
        return cache[category]

    return get


WARM_TASK: asyncio.Task[Any] | None = None
WARM_STATE: dict[str, Any] = {
    "running": False,
    "ok": None,
    "started_at": 0.0,
    "done_at": 0.0,
    "seconds": 0.0,
    "categories": 0,
    "external": 0,
    "local": 0,
    "error": "",
}


async def _warm_model_indexes() -> None:
    """把首次扫描要现算的三份索引提前建好：模型目录列表、外部库索引、全盘同名索引。

    这三份都是「读一次、之后全是字典查找」的结构，代价集中第一次。前端在页面就绪时
    调一次，之后「缺失提示一出现」的那次扫描才是立刻有答案，而不是现读 27 个目录。
    """
    started = time.perf_counter()
    try:
        registered = getattr(folder_paths, "folder_names_and_paths", {})
        categories = [
            str(name)
            for name in (registered if isinstance(registered, dict) else {})
            if str(name) not in LISTING_SKIP_CATEGORIES
        ]

        def _prime() -> int:
            primed = 0
            for category in categories:
                try:
                    folder_paths.get_filename_list(category)
                except Exception:
                    continue
                primed += 1
            return primed

        WARM_STATE["categories"] = await asyncio.to_thread(_prime)
        external_roots = _load_external_folders()
        if external_roots:
            key = tuple(str(path) for path in external_roots)
            running = EXTERNAL_INDEX_TASK
            if running is not None and not running.done():
                # 已经有别的请求在建：等它，不要并发再走一遍目录
                await asyncio.wait([running], timeout=30)
            if EXTERNAL_INDEX_KEY != key:
                await _refresh_external_index(external_roots)
            WARM_STATE["external"] = len(EXTERNAL_INDEX_CACHE)
        local_roots = _load_local_scan_roots()
        if local_roots:
            WARM_STATE["local"] = len(await asyncio.to_thread(_local_scan_index, local_roots))
        WARM_STATE.update({
            "ok": True,
            "error": "",
            "done_at": time.time(),
            "seconds": round(time.perf_counter() - started, 2),
        })
    except Exception as error:  # noqa: BLE001 - 预热失败只影响速度，不能影响使用
        WARM_STATE.update({"ok": False, "error": str(error), "done_at": time.time()})
    finally:
        WARM_STATE["running"] = False


@PromptServer.instance.routes.post("/findmodels/warm")
async def warm_model_indexes(request: web.Request) -> web.Response:
    """预热索引：可重复调用，同一时间只跑一份；只读目录，不改任何配置。"""
    global WARM_TASK
    _bind_request_user(request)
    if WARM_TASK is None or WARM_TASK.done():
        # 刚跑完一分钟内不重跑：前端每次加载都可能问一次，重复建索引没有意义
        recent = WARM_STATE.get("ok") is True and (time.time() - float(WARM_STATE.get("done_at") or 0)) < 60
        if not recent:
            WARM_STATE.update({"running": True, "started_at": time.time()})
            WARM_TASK = asyncio.create_task(_warm_model_indexes())
    return web.json_response({**WARM_STATE})


@PromptServer.instance.routes.post("/findmodels/scan")
async def scan_models(request: web.Request) -> web.Response:
    started = time.perf_counter()
    _bind_request_user(request)
    _new_listing_generation()
    payload = _annotate_registered_widget_categories(await _json_body(request))
    timings: dict[str, float] = {"annotate": round(time.perf_counter() - started, 3)}
    quick = bool(payload.get("quick"))
    if payload.get("fresh"):
        # 手动“重新扫描”：本地文件索引强制重读，刚下载完成的文件立即参与匹配
        _reset_local_scan_cache()
    registered_categories = getattr(folder_paths, "folder_names_and_paths", {})
    filename_list = _memoized_filename_list()
    result = analyze(
        payload,
        filename_list,
        registered_categories.keys() if isinstance(registered_categories, dict) else (),
    )
    timings["analyze"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    external_roots = _load_external_folders()
    external_index = await _external_candidates_index(
        external_roots,
        {str(model.get("name") or "") for model in result["models"]},
        {
            str(model.get("name") or ""): str(model.get("category") or "")
            for model in result["models"]
        },
    )
    for model in result["models"]:
        candidates = external_index.get(basename(model["name"]).lower(), [])
        model["category"] = _resolve_model_category(model, candidates)
        candidates.sort(
            key=lambda item: (
                item.get("category_hint") != model.get("category"),
                len(Path(item["path"]).parts),
            )
        )
        active_job = next(
            (
                job
                for job in DOWNLOAD_JOBS.values()
                if basename(str(job.get("original") or job.get("filename") or "")).lower()
                == basename(model["name"]).lower()
                and job.get("owner", LOCAL_USER_KEY) == _current_user_key()
                and job.get("status") in {"queued", "searching", "downloading", "completed"}
            ),
            None,
        )
        model["external_candidates"] = candidates
        model["size"] = (
            model.get("source_size")
            or (candidates[0]["size"] if candidates else None)
            or (KNOWN_MODEL_SOURCES.get(basename(model["name"]).lower()) or {}).get("size")
            or ((active_job or {}).get("total"))
        )
    timings["external_index"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    # 本地模型识别：已下载到模型目录、只是嵌套在子目录里的同名文件，确认可加载后从缺失列表移出
    local_roots = _load_local_scan_roots()
    local = await asyncio.to_thread(_match_local_models, payload, result["models"], local_roots, filename_list)
    if local["ready"]:
        # 按引用名精确移出（不能用 basename：不同目录下同名但未确认的引用要留在列表里）
        ready_keys = {str(item.get("name") or "").replace("\\", "/").casefold() for item in local["ready"]}
        result["models"] = [
            model
            for model in result["models"]
            if str(model.get("name") or "").replace("\\", "/").casefold() not in ready_keys
        ]
        result["summary"] = {**result.get("summary", {}), "unresolved": len(result["models"])}
    if result["models"] and local_roots and not quick:
        # 同名文件存在于扫描目录的其他位置（该节点读不到）：只提示位置，不自动处理。
        # 这份全盘索引是纯提示，代价却是一次全盘遍历 —— 快速扫描不付这份成本，
        # 等紧随其后的完整扫描再补（构建后的索引有 5 分钟缓存，后续扫描不再遍历）。
        elsewhere_index = await asyncio.to_thread(_local_scan_index, local_roots)
        for model, hints in zip(
            result["models"],
            await asyncio.to_thread(_local_elsewhere_many, elsewhere_index, result["models"]),
        ):
            if hints:
                model["local_elsewhere"] = hints
    timings["local_match"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    result["local_ready"] = local["ready"]
    result["local_relink"] = local["relink"]
    result["local_roots"] = [str(root) for root in local_roots]
    result["external_folders"] = [str(path) for path in external_roots]
    # 兼容字段：只给第一个目录（旧前端 / 旧调用方读这个键）
    result["external_folder"] = str(external_roots[0]) if external_roots else ""
    try:
        import nodes

        registered = nodes.NODE_CLASS_MAPPINGS.keys()
    except (ImportError, AttributeError):
        registered = ()
    result["missing_nodes"] = missing_workflow_node_types(payload.get("nodes", []), registered)
    result["missing_node_packages"] = missing_workflow_node_packages(payload.get("nodes", []), registered)
    result["missing_node_references"] = {
        node_type: [
            str(node.get("id"))
            for node in payload.get("nodes", [])
            if isinstance(node, dict)
            and node.get("type") == node_type
            and node.get("id") is not None
        ]
        for node_type in result["missing_nodes"]
    }
    result["missing_node_candidates"] = (
        {} if quick else await _missing_node_candidates(result["missing_node_packages"])
    )
    result["quick"] = quick
    timings["total"] = round(time.perf_counter() - started, 3)
    result["timings"] = timings
    if timings["total"] > 5:
        print(f"[ComfyUI_FindModels] 扫描耗时 {timings['total']}s（阶段耗时 {timings}）", flush=True)
    return web.json_response(result)


@PromptServer.instance.routes.post("/findmodels/local-scan")
async def local_scan(request: web.Request) -> web.Response:
    """只跑本地目录核查：不做外部库索引、不查缺失节点候选、不发任何网络请求。

    设置页「重新扫描」用它：完整扫描要 4~6 秒（其中大部分花在外部源与节点候选上），
    而用户此刻只关心本机目录里到底有没有这些文件 —— 这里把链路收敛到
    analyze + 本地匹配，实测 1~2 秒返回。
    """
    started = time.perf_counter()
    _bind_request_user(request)
    _new_listing_generation()
    payload = _annotate_registered_widget_categories(await _json_body(request))
    timings: dict[str, float] = {"annotate": round(time.perf_counter() - started, 3)}
    if payload.get("fresh"):
        # 手动「重新扫描」：本地文件索引强制重读，刚下载完成的文件立即参与匹配
        _reset_local_scan_cache()
    registered_categories = getattr(folder_paths, "folder_names_and_paths", {})
    filename_list = _memoized_filename_list()
    result = analyze(
        payload,
        filename_list,
        registered_categories.keys() if isinstance(registered_categories, dict) else (),
    )
    timings["analyze"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    roots = _load_local_scan_roots()
    local = await asyncio.to_thread(_match_local_models, payload, result["models"], roots, filename_list)
    ready_keys = {str(item.get("name") or "").replace("\\", "/").casefold() for item in local["ready"]}
    remaining = [
        model
        for model in result["models"]
        if str(model.get("name") or "").replace("\\", "/").casefold() not in ready_keys
    ]
    timings["total"] = round(time.perf_counter() - started, 3)
    return web.json_response({
        "local_ready": local["ready"],
        "local_relink": local["relink"],
        "local_roots": [str(root) for root in roots],
        # 仍缺失的数量：设置页的计数直接用它，不必再跑一次完整扫描
        "unresolved": len(remaining),
        "models_total": len(result["models"]),
        "timings": timings,
    })


@PromptServer.instance.routes.get("/findmodels/local-roots")
async def get_local_roots(request: web.Request) -> web.Response:
    return web.json_response({"roots": [str(path) for path in _load_local_scan_roots()]})


@PromptServer.instance.routes.post("/findmodels/local-roots")
async def set_local_roots(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    raw = payload.get("roots", [])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise web.HTTPBadRequest(text="roots 必须是目录列表")
    roots = await asyncio.to_thread(_save_local_scan_roots, [str(item) for item in raw])
    return web.json_response({"roots": [str(path) for path in roots], "saved": True})


@PromptServer.instance.routes.get("/findmodels/external-folders")
async def get_external_folders(request: web.Request) -> web.Response:
    """外部模型库目录列表（可多个，扫描时逐个递归遍历嵌套子目录）。"""
    return web.json_response({"folders": [str(path) for path in _load_external_folders()]})


@PromptServer.instance.routes.post("/findmodels/external-folders")
async def set_external_folders(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    raw = payload.get("folders", payload.get("paths", []))
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise web.HTTPBadRequest(text="folders 必须是目录列表")
    folders = await asyncio.to_thread(_save_external_folders, [str(item) for item in raw])
    return web.json_response(
        {"folders": [str(path) for path in folders], "saved": True, "count": len(folders)}
    )


@PromptServer.instance.routes.post("/findmodels/folder/select")
async def select_folder(request: web.Request) -> web.Response:
    """打开系统选目录对话框，只返回路径、不落盘（由前端决定加到哪个列表）。"""
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        payload = {}
    title = str((payload or {}).get("title") or "选择文件夹").strip()[:60]
    try:
        path = await asyncio.to_thread(_choose_external_folder, title)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    if path is None:
        return web.json_response({"path": "", "cancelled": True})
    return web.json_response({"path": str(path), "cancelled": False})


@PromptServer.instance.routes.post("/findmodels/external-folder/select")
async def select_external_folder(request: web.Request) -> web.Response:
    """兼容旧前端：选一个目录并追加进外部模型库列表。"""
    try:
        path = await asyncio.to_thread(_choose_external_folder)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    if path is None:
        return web.json_response({"path": "", "cancelled": True})
    folders = await asyncio.to_thread(_save_external_folder, path)
    return web.json_response(
        {
            "path": str(path),
            "cancelled": False,
            "folders": [str(item) for item in folders],
        }
    )


QUARK_COOKIE_PAGE = "https://pan.quark.cn/"


def _auth_payload(state: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """接口响应体：状态 + 分享库 + 获取 Cookie 的入口，永不含 Cookie 原文。"""
    body = dict(state)
    body["quark_login_url"] = QUARK_COOKIE_PAGE
    body["encryption_available"] = quark_auth_crypto.available_algorithm()
    libraries_payload = _quark_library_payload()
    body["libraries"] = libraries_payload["libraries"]
    # 启动时的自动检测结论：界面不必再发一次请求就能显示“上次检测结果”
    body["link_check"] = libraries_payload["link_check"]
    body.update(extra)  # 允许调用方覆盖 libraries / link_check（如“检测分享链接”的实测结果）
    return body


def _auth_store_error(error: Exception) -> web.Response:
    return web.json_response(
        {
            "saved": False,
            "error": f"{type(error).__name__}: {error}",
            "reason": f"登录态无法安全保存：{error}",
        },
        status=500,
    )


async def _verify_and_store(user_key: str, cookie: str, *, is_new: bool = False) -> dict[str, Any]:
    """在线校验并把结果加密回写。返回写回后的记录字段。

    ``is_new`` 为真表示这是用户刚粘贴的 Cookie，需要刷新“更新于”；单纯重新校验
    不能改动这个时间，否则界面会把“刚校验过”误读成“刚换过 Cookie”。
    """
    check = await _quark_member_state(cookie)
    valid = check.get("valid")
    fields: dict[str, Any] = {
        "cookie": cookie,
        "valid": valid,
        "reason": str(check.get("reason") or ""),
        "checked_at": time.time(),
    }
    if is_new:
        fields["saved_at"] = time.time()
    if valid is True:
        fields["nickname"] = str(check.get("nickname") or "")
        fields["member_type"] = str(check.get("member_type") or "NORMAL")
    await asyncio.to_thread(_update_auth_record, user_key, **fields)
    return fields


async def _quark_auth_dispatch(request: web.Request) -> web.Response:
    """夸克登录态入口（GET 查状态 / POST 保存或清除）。

    多用户隔离：按访问者身份各存一份，互不可见；响应只含状态与会员信息，
    Cookie 原文既不返回前端，也不写日志，磁盘上只有密文。
    """
    user_key = _bind_request_user(request)
    if request.method == "GET":
        # 默认不联网：首屏要快，状态由最近一次校验结果给出；verify=1 才在线复核
        want_verify = False
        try:
            want_verify = str(request.query.get("verify") or "").lower() in {"1", "true", "yes"}
        except (AttributeError, TypeError):
            want_verify = False
        cookie = _load_quark_cookie(user_key)
        if cookie and want_verify:
            try:
                await _verify_and_store(user_key, cookie)
            except (OSError, quark_auth_crypto.AuthCryptoError) as error:
                return _auth_store_error(error)
        return web.json_response(_auth_payload(_quark_auth_state(user_key)))
    try:
        payload = await request.json()
    except (ValueError, TypeError) as error:
        raise web.HTTPBadRequest(text="Invalid JSON body") from error
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="Invalid JSON body")
    cookie = str(payload.get("cookie", "")).strip()
    if len(cookie) > 20000:
        # 正常夸克 Cookie 约 2~4 KB；超长内容只可能是误粘贴或恶意请求
        raise web.HTTPBadRequest(text="Cookie too long")
    if not cookie:
        # 空值 = 清除当前访问者自己的登录态，不影响其他访问者
        await asyncio.to_thread(_save_quark_cookie, "", user_key)
        return web.json_response(
            _auth_payload(_quark_auth_state(user_key), saved=True, cleared=True)
        )
    check = await _quark_member_state(cookie)
    valid = check.get("valid")
    if valid is False:
        # 明确失效（HTTP 401/403 或接口返回错误）：不落盘，避免把过期登录态留成“已配置”。
        # 注意这里不能把 valid=False 盖到整体状态上：被拒的是“这次粘贴的 Cookie”，
        # 用户原来那份可能仍然有效，覆盖会让界面误报“已失效”。
        return web.json_response(
            _auth_payload(
                _quark_auth_state(user_key),
                saved=False,
                rejected=True,
                rejection_reason=str(check.get("reason") or "Cookie 校验未通过"),
            )
        )
    # valid=False 已排除；valid=None 表示校验接口暂时不可达（网络/代理问题）。
    # 此时照样保存用户提供的 Cookie：下载走的是另一套接口，不该因为一次校验失败就把功能锁死，
    # 前端会明确提示“已保存，但暂时无法在线验证”。
    try:
        await _verify_and_store(user_key, cookie, is_new=True)
    except (OSError, quark_auth_crypto.AuthCryptoError) as error:
        return _auth_store_error(error)
    return web.json_response(
        _auth_payload(_quark_auth_state(user_key), saved=True, unverified=valid is None)
    )


async def _quark_auth_verify(request: web.Request) -> web.Response:
    """只校验、不修改 Cookie：用于界面上的“重新校验”。"""
    user_key = _bind_request_user(request)
    cookie = _load_quark_cookie(user_key)
    if not cookie:
        state = _quark_auth_state(user_key)
        return web.json_response(
            _auth_payload(state, verified=False, reason=state.get("error") or "尚未保存 Cookie")
        )
    try:
        await _verify_and_store(user_key, cookie)
    except (OSError, quark_auth_crypto.AuthCryptoError) as error:
        return _auth_store_error(error)
    return web.json_response(_auth_payload(_quark_auth_state(user_key), verified=True))


PromptServer.instance.routes.get("/findmodels/quark-auth")(_quark_auth_dispatch)
PromptServer.instance.routes.post("/findmodels/quark-auth")(_quark_auth_dispatch)
PromptServer.instance.routes.post("/findmodels/quark-auth/verify")(_quark_auth_verify)


@PromptServer.instance.routes.get("/findmodels/quark-libraries")
async def quark_libraries_state(request: web.Request) -> web.Response:
    """模型库链接列表（用户可增删，落盘 quark_libraries.json）。"""
    return web.json_response(_quark_library_payload())


@PromptServer.instance.routes.post("/findmodels/quark-libraries")
async def quark_libraries_update(request: web.Request) -> web.Response:
    """增删与排序模型库链接。

    op=add：`url` 支持完整分享链接或裸 share_id，`name` 可省略（自动编号）；
    op=remove：按 `share_id` 删除；op=move：`share_id` + `to`（0 起算）把该库挪到指定位，
    越界的 `to` 按首尾钳制；op=reset：恢复内置默认库。
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    op = str(payload.get("op") or "add").strip().lower()
    current = _quark_libraries()

    if op == "add":
        share_id = _parse_quark_share(payload.get("url") or payload.get("share_id") or "")
        if not share_id:
            return web.json_response(
                {
                    "ok": False,
                    "message": "无法识别这个链接：请粘贴 https://pan.quark.cn/s/xxxxxxxx 形式的夸克分享链接。",
                    **_quark_library_payload(current),
                }
            )
        if any(item["share_id"] == share_id for item in current):
            return web.json_response(
                {"ok": False, "message": "这个分享链接已经在列表里了。", **_quark_library_payload(current)}
            )
        if len(current) >= 12:
            return web.json_response(
                {"ok": False, "message": "最多支持 12 个模型库链接，请先删除不再使用的。", **_quark_library_payload(current)}
            )
        # 旧数据可能带着错位的自动名（本次之前移动过 / 手改过配置文件）：_quark_libraries()
        # 读取时已按下标扶正，这里直接用，新加的那条才不会和已有的「夸克模型库 9」重名
        name = re.sub(r"\s+", " ", str(payload.get("name") or "")).strip()[:40]
        entry = {"name": name or f"夸克模型库 {len(current) + 1}", "share_id": share_id,
                 "url": f"https://pan.quark.cn/s/{share_id}"}
        await asyncio.to_thread(_save_quark_libraries, current + [entry])
        return web.json_response(
            {
                "ok": True,
                "message": f"已添加「{entry['name']}」；索引会在下次查询时重建（约 40 秒）。",
                **_quark_library_payload(),
            }
        )

    if op == "remove":
        share_id = _parse_quark_share(payload.get("share_id") or payload.get("url") or "")
        if not share_id:
            return web.json_response({"ok": False, "message": "缺少要删除的 share_id。", **_quark_library_payload(current)})
        remaining = [item for item in current if item["share_id"] != share_id]
        if len(remaining) == len(current):
            return web.json_response({"ok": True, "message": "该链接已不在列表中。", **_quark_library_payload(current)})
        # 删掉中间一条后，后面的自动名要整体前移一位，否则名字里的数字比序号大
        remaining = _renumber_quark_names(remaining)
        await asyncio.to_thread(_save_quark_libraries, remaining)
        message = "已删除该链接；索引已失效，下次查询会按当前列表重建。"
        if not remaining:
            message = "已删除全部链接：夸克模型库自动查源已停用，之后可随时手动添加。"
        return web.json_response({"ok": True, "message": message, **_quark_library_payload()})

    if op == "move":
        share_id = _parse_quark_share(payload.get("share_id") or payload.get("url") or "")
        if not share_id:
            return web.json_response(
                {"ok": False, "moved": False, "message": "缺少要移动的 share_id。", **_quark_library_payload(current)}
            )
        updated, position, reason = _move_quark_library(current, share_id, payload.get("to"))
        if position < 0:
            # 没移动也要回完整的当前列表：前端拿它把乐观重排回滚到服务端顺序
            message = {
                "missing": "这条链接已经不在列表里了（可能在别处删掉了），已刷新为最新顺序。",
                "target": "缺少有效的目标位置，顺序没有变化。",
                "same": "起始位置和目标位置相同，顺序没有变化。",
            }.get(reason, "顺序没有变化。")
            return web.json_response(
                {"ok": reason != "missing", "moved": False, "message": message, **_quark_library_payload(current)}
            )
        # 顺序变了，自动名里的数字必须跟着位置走：序号是位置的函数，名字里的数字也是
        updated = _renumber_quark_names(updated)
        await asyncio.to_thread(_save_quark_libraries, updated)
        entry = updated[position]
        return web.json_response(
            {
                "ok": True,
                "moved": True,
                "message": (
                    f"顺序已更新：「{entry['name']}」现在是第 {position + 1} 项；"
                    "模型库索引会在下次查询时按新顺序重建（约 40 秒）。"
                ),
                **_quark_library_payload(),
            }
        )

    if op in {"reset", "clear"}:
        # 默认列表为空，所以“恢复默认”等价于清空；保留 reset 这个操作名兼容旧前端
        await asyncio.to_thread(_save_quark_libraries, [])
        return web.json_response(
            {"ok": True, "message": "已清空模型库列表（不会删除网盘里的文件）。", **_quark_library_payload()}
        )

    return web.json_response({"ok": False, "message": f"不支持的操作：{op}", **_quark_library_payload(current)})


@PromptServer.instance.routes.get("/findmodels/quark-passcodes")
async def quark_passcodes_state(request: web.Request) -> web.Response:
    """分享提取码（存本机；启动检测与保存时会联网校验）。"""
    return web.json_response(_quark_passcode_payload())


@PromptServer.instance.routes.post("/findmodels/quark-passcodes")
async def quark_passcodes_update(request: web.Request) -> web.Response:
    """设置 / 更换 / 删除 / 标记失效提取码。

    op=set：先联网校验再写入（校验结论落在 `verified`），`code` 为空等价于 remove；
    op=remove：删除该库的提取码；op=mark_invalid：把 `verified` 直接置 False，
    界面据此显示“提取码失效，请重新输入”；op=clear：清空全部提取码。

    联网校验只发给夸克官方的 share_token 接口，和浏览器打开分享页等价；码本身
    不回传前端以外的任何地方，也不写日志。
    """
    try:
        payload = await request.json()
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    op = str(payload.get("op") or "set").strip().lower()
    current = _quark_passcodes()

    if op == "clear":
        await asyncio.to_thread(_save_quark_passcodes, {})
        return web.json_response({"ok": True, "message": "已清空全部提取码。", **_quark_passcode_payload({})})

    share_id = _parse_quark_share(payload.get("share_id") or payload.get("url") or "")
    if not share_id:
        return web.json_response(
            {"ok": False, "message": "缺少有效的 share_id，无法定位到具体分享链接。", **_quark_passcode_payload(current)}
        )

    if op == "mark_invalid":
        if share_id not in current:
            return web.json_response(
                {"ok": False, "message": "这个链接还没有保存过提取码。", **_quark_passcode_payload(current)}
            )
        updated = dict(current)
        updated[share_id] = {**current[share_id], "verified": False, "verified_at": time.time()}
        await asyncio.to_thread(_save_quark_passcodes, updated)
        return web.json_response(
            {"ok": True, "message": "已标记为失效：请打开分享页确认后重新输入。", **_quark_passcode_payload(updated)}
        )

    if op == "remove":
        if share_id not in current:
            return web.json_response({"ok": True, "message": "该链接没有保存提取码。", **_quark_passcode_payload(current)})
        updated = {key: value for key, value in current.items() if key != share_id}
        await asyncio.to_thread(_save_quark_passcodes, updated)
        return web.json_response({"ok": True, "message": "已删除该链接的提取码。", **_quark_passcode_payload(updated)})

    if op != "set":
        return web.json_response(
            {"ok": False, "message": f"不支持的操作：{op}", **_quark_passcode_payload(current)}
        )

    raw_code = str(payload.get("code") or "").strip()
    if not raw_code:
        updated = {key: value for key, value in current.items() if key != share_id}
        await asyncio.to_thread(_save_quark_passcodes, updated)
        return web.json_response({"ok": True, "message": "已清除该链接的提取码。", **_quark_passcode_payload(updated)})

    code = _normalize_passcode(raw_code)
    if not code:
        return web.json_response(
            {
                "ok": False,
                "message": "提取码只接受 1-8 位字母或数字，请检查是否粘贴了多余字符。",
                **_quark_passcode_payload(current),
            }
        )
    verdict = await _verify_passcode_now(share_id, code)
    updated = dict(current)
    updated[share_id] = {
        "code": code,
        "verified": verdict,
        "verified_at": time.time() if verdict is not None else 0.0,
        "updated_at": time.time(),
    }
    await asyncio.to_thread(_save_quark_passcodes, updated)
    if verdict is True:
        message = "提取码校验通过：夸克已接受这组提取码，链接可正常访问。"
    elif verdict is False:
        message = "提取码校验未通过：夸克拒绝了这组提取码，请确认后重填。"
    else:
        message = "提取码已保存，但这次没能确认校验结果（请求失败或夸克未给出可判定的返回）；下次启动或检测时会重试。"
    return web.json_response(
        {"ok": True, "message": message, **_quark_passcode_payload(updated)}
    )


@PromptServer.instance.routes.post("/findmodels/quark-libraries/check")
async def check_quark_libraries(request: web.Request) -> web.Response:
    user_key = _bind_request_user(request)
    state = await _run_library_check("manual")
    cookie = _load_quark_cookie(user_key)
    if cookie:
        # 顺手刷新一次登录态并回写，让“检测分享链接”和 Cookie 状态卡保持一致
        try:
            await _verify_and_store(user_key, cookie)
        except (OSError, quark_auth_crypto.AuthCryptoError):
            pass
    return web.json_response(
        _auth_payload(_quark_auth_state(user_key), libraries=state["results"], link_check=state)
    )


@PromptServer.instance.routes.post("/findmodels/external-move")
async def move_external_model(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    result = await asyncio.to_thread(
        _move_external_model,
        str(payload.get("source", "")),
        str(payload.get("name", "")),
        str(payload.get("category", "")),
        _load_external_folders(),
    )
    return web.json_response(result)


@PromptServer.instance.routes.post("/findmodels/external-copy")
async def copy_external_model(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    result = await asyncio.to_thread(
        _transfer_external_model,
        str(payload.get("source", "")),
        str(payload.get("name", "")),
        str(payload.get("category", "")),
        _load_external_folders(),
        "copy",
    )
    return web.json_response(result)


@PromptServer.instance.routes.post("/findmodels/external-reveal")
async def reveal_external_model(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    result = await asyncio.to_thread(
        _reveal_external_model,
        str(payload.get("source", "")),
        _load_external_folders(),
    )
    return web.json_response(result)


async def _official_node_map(session: aiohttp.ClientSession) -> dict[str, Any]:
    data = await _get_json(session, COMFY_MANAGER_NODE_MAP_URL)
    return data if isinstance(data, dict) else {}


NODE_MAP_CACHE: dict[str, Any] = {"data": None, "at": 0.0}
NODE_MAP_CACHE_TTL = 600.0
GITHUB_SEARCH_TIMEOUT = aiohttp.ClientTimeout(total=9, connect=5, sock_read=7)
_GITHUB_SEARCH_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_GITHUB_SEARCH_OK_TTL = 600.0
_GITHUB_SEARCH_FAIL_TTL = 90.0
_GITHUB_REPO_EXISTS_CACHE: dict[str, tuple[float, bool]] = {}
_NODE_CANDIDATE_BUDGET = 12.0


async def _official_node_map_cached(session: aiohttp.ClientSession) -> dict[str, Any]:
    """ComfyUI-Manager 的节点映射表有几 MB，扫描里不能每次都重新下载。"""
    if NODE_MAP_CACHE["data"] is not None and time.time() - float(NODE_MAP_CACHE["at"]) < NODE_MAP_CACHE_TTL:
        return NODE_MAP_CACHE["data"]
    data = await _official_node_map(session)
    if data:
        NODE_MAP_CACHE["data"] = data
        NODE_MAP_CACHE["at"] = time.time()
    return NODE_MAP_CACHE["data"] or {}


async def _github_search_repos(
    session: aiohttp.ClientSession,
    node_type: str,
    package_id: str = "",
) -> list[dict[str, Any]]:
    """按节点名在 GitHub 搜索仓库（未认证接口 10 次/分钟，结果按节点缓存）。"""
    key = f"{node_type.lower()}|{package_id.lower()}"
    cached = _GITHUB_SEARCH_CACHE.get(key)
    if cached is not None:
        ttl = _GITHUB_SEARCH_OK_TTL if cached[1] else _GITHUB_SEARCH_FAIL_TTL
        if time.time() - cached[0] < ttl:
            return list(cached[1])
    terms = node_search_terms(node_type, package_id)
    found: dict[str, dict[str, Any]] = {}
    if terms:
        for term in terms[:2]:
            url = f"{GITHUB_SEARCH_URL}?q={quote(f'{term} comfyui')}&sort=stars&order=desc&per_page=10"
            data = await _get_json(session, url)
            if not isinstance(data, dict):
                continue
            for candidate in rank_github_repos(data.get("items") or [], term, limit=5):
                found.setdefault(candidate["id"].lower(), candidate)
            if len(found) >= 4:
                break
    ordered = sorted(found.values(), key=lambda item: (-item["confidence"], -item["stars"]))[:4]
    if len(_GITHUB_SEARCH_CACHE) > 512:
        _GITHUB_SEARCH_CACHE.clear()
    _GITHUB_SEARCH_CACHE[key] = (time.time(), ordered)
    return ordered


_CANDIDATE_REASON_ORDER = {
    "github_search": 0,
    "comfy_manager_node_mapping": 0,
    "comfy_manager_github": 1,
    "workflow_package_github": 2,
    "workflow_package_id": 3,
}


async def _github_repo_exists(session: aiohttp.ClientSession, repo_id: str) -> bool | None:
    """工作流里写的 aux_id 不一定是真实仓库（拼错、改名、私有），HEAD 一次给出确定答案。"""
    key = repo_id.strip().strip("/").lower()
    if not key:
        return None
    cached = _GITHUB_REPO_EXISTS_CACHE.get(key)
    if cached is not None and time.time() - cached[0] < _GITHUB_SEARCH_OK_TTL:
        return cached[1]
    url = f"https://api.github.com/repos/{key}"
    exists: bool | None = None
    try:
        async with session.get(
            url,
            headers={"User-Agent": "ComfyUI_FindModels/1.0", "Accept": "application/vnd.github+json"},
        ) as response:
            if response.status == 404:
                exists = False
            elif response.status == 200:
                exists = True
    except (aiohttp.ClientError, asyncio.TimeoutError):
        exists = None
    if exists is not None:
        if len(_GITHUB_REPO_EXISTS_CACHE) > 512:
            _GITHUB_REPO_EXISTS_CACHE.clear()
        _GITHUB_REPO_EXISTS_CACHE[key] = (time.time(), exists)
    return exists


def _order_node_candidates(candidates: list[dict[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    """GitHub 上真实存在的仓库排在只凭工作流字符串推断出来的条目前面。"""
    merged: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        merged.setdefault(str(candidate.get("id", "")).lower(), candidate)
    ordered = sorted(
        merged.values(),
        key=lambda item: (
            0 if item.get("exists") is not False else 1,
            _CANDIDATE_REASON_ORDER.get(str(item.get("reason")), 5),
            -float(item.get("confidence") or 0),
            -int(item.get("stars") or 0),
            str(item.get("id", "")).lower(),
        ),
    )
    return ordered[:limit]


async def _missing_node_candidates(packages: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """为每个缺失节点包找出 GitHub 仓库：官方映射优先，其次按节点名搜索。"""
    if not packages:
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    deadline = time.monotonic() + _NODE_CANDIDATE_BUDGET
    try:
        async with aiohttp.ClientSession(timeout=GITHUB_SEARCH_TIMEOUT, trust_env=True) as session:
            node_map = await _official_node_map_cached(session)
            for package in packages:
                node_types = [str(item) for item in (package.get("node_types") or []) if item]
                if not node_types:
                    continue
                package_id = str(package.get("id") or "")
                if package_id == "__unknown__":
                    package_id = ""
                node_type = node_types[0]
                candidates = github_fallback_candidates(package_id, node_type, node_map)
                precise = [
                    item
                    for item in candidates
                    if item.get("reason") in {"comfy_manager_github", "comfy_manager_node_mapping"}
                ]
                if not precise and time.monotonic() < deadline:
                    candidates = [*(await _github_search_repos(session, node_type, package_id)), *candidates]
                for candidate in candidates:
                    if candidate.get("reason") == "workflow_package_github" and "exists" not in candidate:
                        candidate["exists"] = await _github_repo_exists(session, str(candidate.get("id", "")))
                ordered = _order_node_candidates(candidates)
                for item in node_types:
                    result[item] = ordered
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return result
    return result


@PromptServer.instance.routes.post("/findnodes/candidates")
async def find_node_candidates(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    node_type = str(payload.get("node_type", "")).strip()
    package_id = str(payload.get("package_id", "")).strip()
    if not node_type and not package_id:
        raise web.HTTPBadRequest(text="Missing node type or package id")
    async with aiohttp.ClientSession(timeout=GITHUB_SEARCH_TIMEOUT, trust_env=True) as session:
        node_map = await _official_node_map_cached(session)
        candidates = github_fallback_candidates(package_id, node_type, node_map)
        precise = [
            item
            for item in candidates
            if item.get("reason") in {"comfy_manager_github", "comfy_manager_node_mapping"}
        ]
        if not precise:
            candidates = [*(await _github_search_repos(session, node_type, package_id)), *candidates]
        for candidate in candidates:
            if candidate.get("reason") == "workflow_package_github" and "exists" not in candidate:
                candidate["exists"] = await _github_repo_exists(session, str(candidate.get("id", "")))
    search_term = package_id or node_type
    return web.json_response(
        {
            "node_type": node_type,
            "package_id": package_id,
            "candidates": _order_node_candidates(candidates, limit=8),
            "github_search_url": f"https://github.com/search?q={quote(f'{search_term} ComfyUI')}&type=repositories",
        }
    )


@PromptServer.instance.routes.get("/findnodes/plugins")
async def list_installed_node_plugins(request: web.Request) -> web.Response:
    """已落盘的插件目录清单：界面上的「屏蔽已安装插件」与「刷新插件列表」都读这里。

    只读文件系统（.git/config + 目录名），毫秒级，可以随取随用。
    """
    try:
        state = installed_plugins(folder_paths)
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"读取 custom_nodes 失败：{error}") from error
    return web.json_response(state)


# ---------------------------------------------------------------------------
# 工作流识别安装：读已保存的工作流文件，识别其中缺失的插件（不动当前画布）
# ---------------------------------------------------------------------------

# 「打开其他工作流」选过的文件：接口只读用户亲手点过的路径，不做任意文件读取
_PICKED_WORKFLOW_PATHS: set[str] = set()


def _workflow_roots() -> list[Path]:
    return workflow_roots(folder_paths)


def _workflow_rel(path: Path) -> str:
    for root in _workflow_roots():
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return ""


def _resolve_workflow_path(payload: dict[str, Any]) -> Path:
    """把界面传来的 rel / 绝对路径落成一个真实文件，越界一律拒绝。"""
    rel = str(payload.get("rel") or "").strip()
    absolute = str(payload.get("path") or "").strip()
    if rel:
        for root in _workflow_roots():
            candidate = (root / rel).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.is_file():
                return candidate
        raise WorkflowError("这个工作流已经不在原来的目录里了，请点「刷新插件列表」重新选择")
    if absolute:
        candidate = Path(absolute).resolve()
        if str(candidate) not in _PICKED_WORKFLOW_PATHS:
            raise WorkflowError("请用「打开其他工作流」选择文件后再识别")
        return candidate
    raise WorkflowError("没有指定要识别的工作流")


def _choose_workflow_file() -> Path | None:
    if os.name != "nt":
        raise RuntimeError("当前系统没有内置的文件选择对话框，请把工作流放进 user/default/workflows 后重试")
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$owner = New-Object System.Windows.Forms.Form; "
        "$owner.TopMost = $true; "
        "$owner.ShowInTaskbar = $false; "
        "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen; "
        "$owner.Size = New-Object System.Drawing.Size(1, 1); "
        "$owner.Opacity = 0; "
        "$owner.Show(); "
        "$owner.Activate(); "
        "$owner.BringToFront(); "
        "$dialog = New-Object System.Windows.Forms.OpenFileDialog; "
        "$dialog.Title = '选择工作流文件'; "
        "$dialog.Filter = 'ComfyUI 工作流 (*.json)|*.json|所有文件 (*.*)|*.*'; "
        "$dialog.CheckFileExists = $true; "
        "$dialog.Multiselect = $false; "
        "try { "
        "if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) "
        "{ [Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $dialog.FileName } "
        "} finally { $dialog.Dispose(); $owner.Close(); $owner.Dispose(); }"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    selected = completed.stdout.strip().lstrip("\ufeff")
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr.strip() or "文件选择对话框没有正常返回")
    if not selected:
        return None
    path = Path(selected).resolve()
    if not path.is_file():
        raise RuntimeError("选中的工作流文件不存在")
    return path


def _installed_lookup(state: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """已安装插件的两种索引：目录名（去掉 .disabled）与 git 仓库地址。"""
    by_dir: dict[str, dict[str, Any]] = {}
    by_repo: dict[str, dict[str, Any]] = {}
    for plugin in state.get("plugins") or []:
        if not isinstance(plugin, dict):
            continue
        directory = str(plugin.get("directory") or plugin.get("name") or "")
        base = directory.removesuffix(".disabled").lower()
        if base:
            by_dir.setdefault(base, plugin)
        repo = str(plugin.get("repo") or "").lower()
        if repo:
            by_repo.setdefault(repo, plugin)
    return by_dir, by_repo


def _installed_matches(
    package: dict[str, Any],
    by_dir: dict[str, dict[str, Any]],
    by_repo: dict[str, dict[str, Any]],
) -> list[str]:
    package_id = str(package.get("id") or "").strip()
    if not package_id or package_id == "__unknown__":
        return []
    lower = package_id.lower()
    plugin = by_repo.get(lower) or by_dir.get(lower) or by_dir.get(lower.rsplit("/", 1)[-1])
    if not plugin:
        return []
    return [str(plugin.get("directory") or plugin.get("name") or "")]


def _enrich_workflow_packages(
    packages: list[dict[str, Any]],
    candidates: dict[str, list[dict[str, Any]]],
    installed: dict[str, Any],
) -> list[dict[str, Any]]:
    """给每个缺失包补上：可用候选仓库、已安装匹配、以及界面直接用的状态。"""
    by_dir, by_repo = _installed_lookup(installed)
    for package in packages:
        node_types = [str(item) for item in (package.get("node_types") or []) if item]
        package_id = str(package.get("id") or "")
        package["key"] = (
            package_id.lower()
            if package_id and package_id != "__unknown__"
            else f"__unknown__:{(node_types[0] if node_types else '').lower()}"
        )
        merged: list[dict[str, Any]] = []
        for node_type in node_types:
            merged.extend(candidates.get(node_type) or [])
        ordered = _order_node_candidates(merged)
        package["candidates"] = ordered[:4]
        # 只有「官方映射 / 工作流自带仓库」这类有依据的来源才自动勾选；
        # GitHub 搜索出来的猜测留给用户在界面上自己挑，不默认安装
        precise = [
            item
            for item in ordered
            if item.get("reason") != "github_search" and item.get("exists") is not False
        ]
        chosen = precise[0] if precise else None
        package["repo"] = str(chosen.get("id") or "") if chosen else ""
        package["repo_url"] = str(chosen.get("repo_url") or "") if chosen else ""
        package["source"] = str(chosen.get("reason") or "") if chosen else ""
        package["installed_as"] = _installed_matches(package, by_dir, by_repo)
        package["status"] = (
            "installed" if package["installed_as"] else ("pending" if package["repo"] else "unknown")
        )
        if not node_types:
            package["title"] = package_id or "未知插件"
    return packages


@PromptServer.instance.routes.get("/findnodes/workflows")
async def list_saved_workflows(request: web.Request) -> web.Response:
    """已保存的工作流清单：只读 user/default/workflows 下的 .json。"""
    roots = _workflow_roots()
    items = await asyncio.to_thread(list_workflow_files, roots)
    return web.json_response(
        {"ok": True, "roots": [str(root) for root in roots], "items": items, "count": len(items)}
    )


@PromptServer.instance.routes.post("/findnodes/workflows/pick")
async def pick_saved_workflow(request: web.Request) -> web.Response:
    try:
        path = await asyncio.to_thread(_choose_workflow_file)
    except RuntimeError as error:
        return web.json_response({"ok": False, "message": str(error)}, status=400)
    if path is None:
        return web.json_response({"ok": True, "canceled": True})
    _PICKED_WORKFLOW_PATHS.add(str(path))
    while len(_PICKED_WORKFLOW_PATHS) > 20:
        _PICKED_WORKFLOW_PATHS.pop()
    return web.json_response(
        {"ok": True, "canceled": False, "path": str(path), "name": path.name, "rel": _workflow_rel(path)}
    )


@PromptServer.instance.routes.post("/findnodes/workflow/inspect")
async def inspect_saved_workflow(request: web.Request) -> web.Response:
    """识别一个工作流文件里缺哪些插件：只读文件与插件目录，不安装、不改画布。"""
    _bind_request_user(request)
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return web.json_response({"ok": False, "message": "请求内容不是合法的 JSON"}, status=400)
    try:
        path = _resolve_workflow_path(payload if isinstance(payload, dict) else {})
        data = await asyncio.to_thread(read_workflow_json, path)
        parsed = parse_workflow(data)
    except WorkflowError as error:
        return web.json_response({"ok": False, "message": str(error)}, status=400)
    try:
        import nodes

        registered = list(nodes.NODE_CLASS_MAPPINGS.keys())
    except (ImportError, AttributeError):
        registered = []
    # 子图实例与组节点实例的 type 是本地定义的名字，不是需要安装的插件
    local_types = set(parsed["local_types"])
    node_dicts = [node for node in parsed["nodes"] if node["type"] not in local_types]
    missing_types = missing_workflow_node_types(node_dicts, registered)
    packages = missing_workflow_node_packages(node_dicts, registered)
    candidates = await _missing_node_candidates(packages)
    try:
        installed = await asyncio.to_thread(installed_plugins, folder_paths)
    except OSError:
        installed = {"plugins": []}
    _enrich_workflow_packages(packages, candidates, installed)
    return web.json_response(
        {
            "ok": True,
            "file": {"name": path.name, "path": str(path), "rel": _workflow_rel(path)},
            "format": parsed["format"],
            "node_count": parsed["node_count"],
            "type_count": parsed["type_count"],
            "missing_nodes": missing_types,
            "packages": packages,
            "installed_count": len(installed.get("plugins") or []),
        }
    )


def _purge_install_jobs() -> None:
    """清掉结束超过半小时的安装任务，避免长期占用内存。"""
    now = time.time()
    for job_id, job in list(INSTALL_JOBS.items()):
        if job.get("status") not in INSTALL_FINISHED_STATUSES:
            continue
        if now - _float_value(job.get("updated_at"), now) > INSTALL_JOB_KEEP_SECONDS:
            INSTALL_JOBS.pop(job_id, None)


def _public_install_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in job.items()
        if key not in {"owner", "dedupe"} and not key.startswith("_")
    }


def _install_candidate(payload: dict[str, Any], node_map: dict[str, Any]) -> dict[str, Any] | None:
    custom_url = str(payload.get("repo_url") or "").strip().rstrip("/")
    if custom_url:
        parts = [part for part in urlparse(custom_url).path.strip("/").split("/") if part]
        if len(parts) < 2:
            return None
        owner, repo = parts[0], parts[1]
        # 用户经常直接粘贴 …/repo.git：展示名与目录名都按去掉后缀的仓库名走
        if repo.lower().endswith(".git"):
            repo = repo[:-4]
        repo_id = f"{owner}/{repo}"
        return {
            "id": repo_id,
            "title": repo_id,
            "repo_url": custom_url,
            "installable": True,
            "pip": [],
            "apt_dependency": [],
        }
    candidates = github_fallback_candidates(
        str(payload.get("package_id") or ""), str(payload.get("node_type") or ""), node_map
    )
    plugin_id = str(payload.get("plugin_id") or "")
    return next((item for item in candidates if item["id"] == plugin_id), None)


async def _run_install_job(job_id: str, payload: dict[str, Any]) -> None:
    job = INSTALL_JOBS.get(job_id)
    if job is None:
        return

    def report(percent: int, message: str) -> None:
        # 工作线程直接写 job 字典：轮询接口只读这几个字段，够用且不必加锁
        job["progress"] = max(0, min(100, int(percent)))
        job["message"] = str(message)
        job["updated_at"] = time.time()

    def stage_hook(stage: str) -> None:
        job["stage"] = str(stage)
        job["stage_label"] = STAGE_LABELS.get(str(stage), str(stage))
        job["updated_at"] = time.time()

    try:
        job["status"] = "running"
        if payload.get("repo_url"):
            report(1, "正在校验自定义仓库地址")
            candidate = _install_candidate(payload, {})
        else:
            report(1, "正在查询 ComfyUI-Manager 官方节点映射")
            async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
                node_map = await _official_node_map(session)
            report(3, "正在匹配可信插件来源")
            candidate = _install_candidate(payload, node_map)
            if not candidate:
                raise RuntimeError("插件不在工作流 aux_id 或 ComfyUI-Manager 官方映射的可信结果中")
        job["title"] = str(candidate.get("title") or job.get("title") or "")
        job["repo_url"] = str(candidate.get("repo_url") or payload.get("repo_url") or "")
        result = await asyncio.to_thread(
            install_plugin,
            folder_paths,
            candidate,
            bool(payload.get("install_dependencies", True)),
            report,
            mirror=str(payload.get("mirror") or ""),
            rescue=bool(payload.get("rescue")),
            stage_hook=stage_hook,
            # 只有前端在「确认安装」弹窗里点过「覆盖安装」才会带这一位；
            # 没带就代表用户没同意，后端直接拒绝再造一份重复节点
            overwrite=bool(payload.get("overwrite")),
        )
        job["result"] = result
        job["title"] = str(result.get("title") or job.get("title") or "")
        job["path"] = result.get("path")
        job["dir_name"] = result.get("dir_name")
        job["progress"] = 100
        job["status"] = "completed"
        job["stage"] = "done"
        job["stage_label"] = STAGE_LABELS["done"]
        # 结果文案固定成一条：<名> 安装完成 · 耗时 · 依赖 —— 界面不再自己拼句子
        job["message"] = _install_success_text(job, result)
    except asyncio.CancelledError:
        job["status"] = "failed"
        job["error"] = "安装任务被中断"
        job["stage"] = job.get("stage") or "resolve"
        job["message"] = f"{job.get('title') or '插件'} 安装失败 · 阶段：{job.get('stage_label') or '解析仓库'} · 任务被中断"
        raise
    except Exception as error:  # noqa: BLE001 - 安装失败原因必须原样回到界面
        stage = str(getattr(error, "stage", "") or job.get("stage") or "resolve")
        reason = str(error)
        job["status"] = "failed"
        job["stage"] = stage
        job["stage_label"] = STAGE_LABELS.get(stage, stage)
        job["error"] = reason
        job["log_tail"] = str(getattr(error, "log_tail", "") or "")[:4000]
        job["message"] = (
            f"{job.get('title') or '插件'} 安装失败 · 阶段：{job['stage_label']} · {_first_line(reason)}"
        )
    finally:
        job["updated_at"] = time.time()
        INSTALL_TASKS.pop(job_id, None)


_ERROR_MARKERS = (
    "fatal:", "error:", "error ", "traceback", "exception", "cannot", "could not",
    "not found", "denied", "timed out", "失败", "超时",
)


def _first_line(text: str, limit: int = 160) -> str:
    """失败原因取“最像错误”的那一行：git/pip 的第一行经常只是 `Cloning into …` 这类噪声。"""
    lines = [str(part).strip() for part in str(text or "").splitlines() if str(part).strip()]
    if not lines:
        return "未知错误"
    for line in lines:
        lowered = line.lower()
        if any(marker in lowered for marker in _ERROR_MARKERS):
            return line[:limit]
    return lines[-1][:limit]


def _install_success_text(job: dict[str, Any], result: dict[str, Any]) -> str:
    title = str(result.get("title") or job.get("title") or "插件")
    if result.get("rescue"):
        text = f"{title} 安装完成（救援模式）· 插件以 .disabled 落盘，未安装依赖"
    else:
        action = "更新" if result.get("action") == "updated" else "安装"
        parts = [f"{title} {action}完成"]
        if result.get("duration") is not None:
            parts.append(f"耗时 {result['duration']}s")
        parts.append(f"依赖 {result.get('dependencies', 0)} 个")
        if result.get("install_py"):
            parts.append("已执行 install.py")
        if result.get("renamed_from"):
            parts.append(f"目录已从 {result['renamed_from']} 改名")
        if result.get("replaced_from"):
            parts.append(f"旧目录已备份为 {result['replaced_from']}")
        text = " · ".join(parts)
    leftover = int(result.get("duplicate_left") or 0)
    if leftover > 0:
        # 覆盖安装只收拾了一个目录：其余的仍在注册节点，必须明确告诉用户去清
        text += f" · 另有 {leftover} 个重复目录未处理，请到重复节点提示里清理"
    return text


@PromptServer.instance.routes.post("/findnodes/install/precheck")
async def precheck_node_plugin(request: web.Request) -> web.Response:
    """安装前的重复检查：这次安装会不会在 custom_nodes 里再造一份同一插件。

    只读文件系统，不克隆、不建目录、不改名——前端拿到 ``blocking`` 才弹「确认安装」，
    用户点「取消安装」时磁盘上什么都没发生。预检本身失败时返回 ``blocking: false``，
    让正式安装流程去报具体错误，不能因为预检坏了就装不了插件。
    """
    _bind_request_user(request)
    payload = await _json_body(request)
    node_type = str(payload.get("node_type", "")).strip()
    package_id = str(payload.get("package_id", "")).strip()
    plugin_id = str(payload.get("plugin_id", "")).strip()
    custom_url = str(payload.get("repo_url", "")).strip().rstrip("/")
    if (not node_type and not package_id) or (not plugin_id and not custom_url):
        raise web.HTTPBadRequest(text="Missing node type, package id, or plugin id")
    if custom_url and not allowed_repo_url(custom_url):
        raise web.HTTPBadRequest(text="自定义地址必须是完整的 GitHub 仓库 HTTPS 链接")
    try:
        if custom_url:
            candidate = _install_candidate(payload, {})
        else:
            async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
                node_map = await _official_node_map(session)
            candidate = _install_candidate(payload, node_map)
        if not candidate:
            return web.json_response(
                {"resolved": False, "blocking": False, "conflicts": [], "count": 0}
            )
        check = await asyncio.to_thread(install_conflicts, folder_paths, candidate)
    except (RuntimeError, OSError) as error:
        logging.debug("[ComfyUI_FindModels] 安装预检未完成", exc_info=True)
        return web.json_response(
            {"resolved": False, "blocking": False, "conflicts": [], "count": 0, "error": str(error)}
        )
    return web.json_response(
        {
            "resolved": True,
            "title": candidate.get("title") or "",
            "repo_url": candidate.get("repo_url") or custom_url,
            **check,
        }
    )


@PromptServer.instance.routes.post("/findnodes/install")
async def install_node_plugin(request: web.Request) -> web.Response:
    user_key = _bind_request_user(request)
    payload = await _json_body(request)
    node_type = str(payload.get("node_type", "")).strip()
    package_id = str(payload.get("package_id", "")).strip()
    plugin_id = str(payload.get("plugin_id", "")).strip()
    custom_url = str(payload.get("repo_url", "")).strip().rstrip("/")
    install_dependencies = bool(payload.get("install_dependencies", True))
    mirror = str(payload.get("mirror") or "").strip().lower()
    rescue = bool(payload.get("rescue"))
    overwrite = bool(payload.get("overwrite"))
    if mirror not in MIRROR_CLONE_PREFIXES:
        mirror = "github"
    if rescue:
        install_dependencies = False
    if (not node_type and not package_id) or (not plugin_id and not custom_url):
        raise web.HTTPBadRequest(text="Missing node type, package id, or plugin id")
    if custom_url and not allowed_repo_url(custom_url):
        raise web.HTTPBadRequest(text="自定义地址必须是完整的 GitHub 仓库 HTTPS 链接")
    _purge_install_jobs()
    dedupe = (plugin_id or custom_url).lower()
    existing = next(
        (
            job
            for job in INSTALL_JOBS.values()
            if job.get("dedupe") == dedupe
            and job.get("owner", LOCAL_USER_KEY) == user_key
            and job.get("status") in INSTALL_ACTIVE_STATUSES
        ),
        None,
    )
    if existing:
        return web.json_response({"status": "duplicate", "job": _public_install_job(existing)})

    job_id = uuid.uuid4().hex
    now = time.time()
    INSTALL_JOBS[job_id] = {
        "id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "已加入安装队列",
        "title": package_id or custom_url or plugin_id or node_type,
        "node_type": node_type,
        "package_id": package_id,
        "plugin_id": plugin_id,
        "repo_url": custom_url,
        "install_dependencies": install_dependencies,
        "mirror": mirror,
        "rescue": rescue,
        "overwrite": overwrite,
        "created_at": now,
        "updated_at": now,
        "owner": user_key,
        "dedupe": dedupe,
    }
    job_payload = {
        "node_type": node_type,
        "package_id": package_id,
        "plugin_id": plugin_id,
        "repo_url": custom_url,
        "install_dependencies": install_dependencies,
        "mirror": mirror,
        "rescue": rescue,
        "overwrite": overwrite,
    }
    INSTALL_TASKS[job_id] = asyncio.create_task(_run_install_job(job_id, job_payload))
    return web.json_response({"status": "started", "job": _public_install_job(INSTALL_JOBS[job_id])})


@PromptServer.instance.routes.get("/findnodes/install/jobs")
async def install_node_jobs(request: web.Request) -> web.Response:
    """安装进度轮询：只返回当前访问者自己的任务。"""
    user_key = _bind_request_user(request)
    _purge_install_jobs()
    jobs = sorted(INSTALL_JOBS.values(), key=lambda job: _float_value(job.get("created_at")), reverse=True)
    return web.json_response(
        {"jobs": [_public_install_job(job) for job in jobs if job.get("owner", LOCAL_USER_KEY) == user_key]}
    )


# ---------------------------------------------------------------------------
# 插件节点更新：扫描 custom_nodes 里的 Git 插件，检查更新、切换版本、改名停用
#
# 全部写操作都走「起任务 + 轮询」：`git fetch` 在 100 多个插件上要几分钟，直接同步返回会被
# 前端 60 秒超时掐断，用户只会看到一句 fetch failed。任务在后台线程里跑，前端按 job id 取进度。
# ---------------------------------------------------------------------------


_PLUGIN_NODE_INDEX: dict[str, Any] = {"stamp": None, "data": {}}
PLUGIN_NODE_INDEX_TTL = 120.0


def _plugin_node_index(folder_paths_module: Any) -> dict[str, list[str]]:
    """节点类型 -> 所属 custom_nodes 一级目录名。

    只读内存里的注册表，不跑子进程、不碰磁盘：``NODE_CLASS_MAPPINGS`` 的
    ``__module__`` 反查 ``sys.modules[...].__file__``，再取路径里 ``custom_nodes``
    后面那一段。结果按「注册表条数 + 120 秒」缓存，热装新插件后自动失效。
    """
    try:
        import nodes as comfy_nodes
    except Exception:  # noqa: BLE001 - 拿不到注册表就退化成「不能按节点名搜」
        return {}
    mapping = getattr(comfy_nodes, "NODE_CLASS_MAPPINGS", None) or {}
    stamp = (len(mapping), int(time.time() // PLUGIN_NODE_INDEX_TTL))
    if _PLUGIN_NODE_INDEX["stamp"] == stamp:
        return dict(_PLUGIN_NODE_INDEX["data"])
    index: dict[str, list[str]] = {}
    for node_type, node_class in mapping.items():
        module = sys.modules.get(str(getattr(node_class, "__module__", "") or ""))
        file_path = str(getattr(module, "__file__", "") or "")
        if not file_path:
            continue
        parts = [part for part in re.split(r"[\\/]+", file_path) if part]
        lowered = [part.lower() for part in parts]
        if "custom_nodes" not in lowered:
            continue
        position = lowered.index("custom_nodes") + 1
        if position >= len(parts):
            continue
        directory = parts[position]
        # 隐藏目录 / __pycache__ 不是插件；停用目录里的节点不会注册，自然也不会出现
        if not directory or directory.startswith(".") or directory == "__pycache__":
            continue
        index.setdefault(directory, []).append(str(node_type))
    data = {key: sorted(values)[: plugin_updater.NODE_NAME_LIMIT] for key, values in index.items()}
    _PLUGIN_NODE_INDEX.update(stamp=stamp, data=data)
    return dict(data)


# --------------------------------------------------------------- 官方插件市场
# 检索 / 排序 / 分页的实现在 plugin_market.py（纯文件 + 纯数据，可脱离 ComfyUI 单测），
# 这里只做三件事：拿 user 目录、拿已安装清单、转成 HTTP。
def _market_user_directory(folder_paths_module: Any) -> Path:
    """ComfyUI 的用户目录。

    **不能从 custom_nodes 推**：这里的 custom_nodes 是 ReparsePoint（指向 E 盘），
    它的父目录是数据盘而不是安装目录，Manager 的缓存其实写在安装目录的 ``user/`` 下。
    优先用 folder_paths 自己给的 user 目录。
    """
    getter = getattr(folder_paths_module, "get_user_directory", None)
    if callable(getter):
        try:
            resolved = Path(getter())
            if str(resolved):
                return resolved
        except (OSError, TypeError, ValueError):
            pass
    for name in ("user_directory", "base_path"):
        value = getattr(folder_paths_module, name, None)
        if not value:
            continue
        path = Path(value)
        return path if name == "user_directory" else path / "user"
    return Path(__file__).resolve().parents[2] / "user"


@PromptServer.instance.routes.get("/findmodels/plugin-market")
async def plugin_market_list(request: web.Request) -> web.Response:
    """官方插件市场（ComfyUI-Manager 索引）：分页 + 关键字 + 排序。"""
    _bind_request_user(request)

    def _int(name: str, default: int) -> int:
        try:
            return int(request.query.get(name, "") or default)
        except (TypeError, ValueError):
            return default

    user_dir = await asyncio.to_thread(_market_user_directory, folder_paths)
    installed_state = await asyncio.to_thread(installed_plugins, folder_paths)
    state = await asyncio.to_thread(
        plugin_market.plugin_market,
        user_dir,
        installed_state["plugins"],
        str(request.query.get("q") or ""),
        str(request.query.get("node_search") or "") in {"1", "true", "yes"},
        str(request.query.get("hide_installed") or "") in {"1", "true", "yes"},
        "author" if request.query.get("sort") == "author" else "title",
        "desc" if request.query.get("order") == "desc" else "asc",
        _int("offset", 0),
        _int("limit", 300),
    )
    state["git_ok"] = shutil.which("git") is not None
    return web.json_response(state)


@PromptServer.instance.routes.get("/findmodels/plugin-updates")
async def plugin_update_list(request: web.Request) -> web.Response:
    """首屏清单：只读 .git 里的文本文件，不联网、不跑 git 子进程。"""
    _bind_request_user(request)
    try:
        node_index = await asyncio.to_thread(_plugin_node_index, folder_paths)
        state = await asyncio.to_thread(plugin_updater.list_plugins, folder_paths, node_index)
    except OSError as error:
        raise web.HTTPInternalServerError(text=f"读取 custom_nodes 失败：{error}") from error
    return web.json_response(state)


@PromptServer.instance.routes.post("/findmodels/plugin-updates/start")
async def plugin_update_start(request: web.Request) -> web.Response:
    """起一个检查 / 更新 / 切换版本 / 卸载任务。

    ``kind`` 与参数：
    - ``check``：`git fetch` + 比远端，只读；回包带 ``has_update``，是「仅显示有更新」的唯一判据
    - ``update``：`git merge --ff-only`；本地改动与上游不冲突时照常快进并保留改动，
      只有「同一个文件两边都改」才拒绝，并把具体文件名回给界面
    - ``switch``：`git checkout <ref>`
    - ``uninstall``：目录改名为 ``X.disabled``，不删文件
    """
    _bind_request_user(request)
    payload = await _json_body(request)
    kind = str(payload.get("kind") or "").strip().lower()
    names = [str(item).strip() for item in (payload.get("names") or []) if str(item).strip()]
    if not names:
        raise web.HTTPBadRequest(text="缺少要操作的插件目录名")
    options = {
        "mirror": str(payload.get("mirror") or "github"),
        "install_dependencies": bool(payload.get("install_dependencies", True)),
        # 本地改动与上游撞车时先 stash 再快进：不丢改动，也不再把插件永久卡在「更新受阻」。
        "preserve_local": bool(payload.get("preserve_local", True)),
        "ref": str(payload.get("ref") or ""),
    }
    try:
        job = await asyncio.to_thread(plugin_updater.start_job, folder_paths, kind, names, options)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return web.json_response({"status": "started", "job": job})


@PromptServer.instance.routes.get("/findmodels/plugin-updates/job")
async def plugin_update_job(request: web.Request) -> web.Response:
    job_id = str(request.query.get("id") or "").strip()
    if not job_id:
        raise web.HTTPBadRequest(text="缺少任务 id")
    job = plugin_updater.get_job(job_id)
    if job is None:
        return web.json_response({"status": "missing", "job": None})
    return web.json_response({"status": job["status"], "job": job})


@PromptServer.instance.routes.get("/findmodels/plugin-updates/refs")
async def plugin_update_refs(request: web.Request) -> web.Response:
    """可切换的版本清单（标签 + 远端分支），给「切换版本」弹窗用。"""
    _bind_request_user(request)
    name = str(request.query.get("name") or "").strip()
    if not name:
        raise web.HTTPBadRequest(text="缺少插件目录名")
    try:
        refs = await asyncio.to_thread(plugin_updater.plugin_refs, folder_paths, name)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return web.json_response(refs)


# 热加载新装插件：同一时刻只允许一个插件在进程里 import（导入会把事件循环占住）
_ACTIVATION_LOCK = threading.Lock()
# 已经补挂过 /extensions/<name> 静态目录的插件（启动时只挂一次，新插件要补）
_MOUNTED_EXTENSION_DIRS: set[str] = set()


def _mount_extension_dir(module_name: str, web_dir: Any) -> bool:
    """把热加载插件的 web 目录补挂到 ``/extensions/<name>``。

    ComfyUI 只在启动时遍历 ``nodes.EXTENSION_WEB_DIRS`` 建静态路由，运行期新注册的插件
    默认拿不到自己的前端资源；这里补一条静态路由，前端刷新页面后仍能加载插件的 JS。
    """
    if not web_dir or module_name in _MOUNTED_EXTENSION_DIRS:
        return False
    directory = Path(str(web_dir))
    if not directory.is_dir():
        return False
    try:
        PromptServer.instance.app.add_routes([web.static(f"/extensions/{module_name}", str(directory))])
    except Exception:  # noqa: BLE001 - 路由已存在或名称冲突时保持原状，不影响后端节点注册
        logging.warning("[ComfyUI_FindModels] 无法补挂扩展目录 %s", module_name, exc_info=True)
        return False
    _MOUNTED_EXTENSION_DIRS.add(module_name)
    return True


@PromptServer.instance.routes.post("/findnodes/activate")
async def activate_node_plugin(request: web.Request) -> web.Response:
    """把刚装好的插件加载进当前进程，让新节点不用重启 ComfyUI 就能用。

    ComfyUI 的 ``nodes.load_custom_node`` 本身就是运行期可调用的：它把节点类写进
    ``NODE_CLASS_MAPPINGS``，而 ``/object_info`` 每次请求都重新遍历这张表。所以这里
    直接复用官方加载器，前端随后重新拉一次节点定义即可，不需要重启进程、也不会断 WS。
    """
    _bind_request_user(request)
    payload = await _json_body(request)
    requested = [str(item).strip() for item in (payload.get("node_types") or []) if str(item).strip()]
    target, reason = resolve_activation_target(folder_paths, payload.get("path"))
    if target is None:
        return web.json_response({"status": "rejected", "reason": reason})

    try:
        import nodes as comfy_nodes  # noqa: PLC0415 - 只有 ComfyUI 进程里才有这个模块
    except Exception as error:  # noqa: BLE001
        return web.json_response({"status": "unavailable", "reason": f"无法导入 ComfyUI 节点模块：{error}"})

    module_name = target.name
    before = set(comfy_nodes.NODE_CLASS_MAPPINGS)
    already = getattr(comfy_nodes, "LOADED_MODULE_DIRS", {}).get(module_name)
    if already and Path(str(already)).resolve() == target:
        return web.json_response(
            {
                "status": "already",
                "path": str(target),
                "module": module_name,
                "satisfied": [name for name in requested if name in before],
                "still_missing": [name for name in requested if name not in before],
            }
        )
    if not _ACTIVATION_LOCK.acquire(blocking=False):
        return web.json_response({"status": "busy", "reason": "另一个插件正在加载，请稍后再试"})

    started = time.time()
    try:
        importlib.invalidate_caches()  # pip 刚装进 site-packages 的包要刷新 import 缓存
        loaded = await comfy_nodes.load_custom_node(str(target))
        after = set(comfy_nodes.NODE_CLASS_MAPPINGS)
        web_dir = getattr(comfy_nodes, "EXTENSION_WEB_DIRS", {}).get(module_name)
        mounted = _mount_extension_dir(module_name, web_dir)
    except Exception as error:  # noqa: BLE001 - 插件自身 import 失败必须原样回到界面
        logging.warning("[ComfyUI_FindModels] 热加载插件失败：%s", target, exc_info=True)
        return web.json_response({"status": "failed", "reason": f"插件加载失败：{error}", "path": str(target)})
    finally:
        _ACTIVATION_LOCK.release()

    new_types = sorted(after - before)
    return web.json_response(
        {
            "status": "activated" if loaded else "unsupported",
            "reason": "" if loaded else "插件没有注册任何节点类（可能不是节点包，或依赖缺失）",
            "path": str(target),
            "module": module_name,
            "registered": len(new_types),
            "new_node_types": new_types[:40],
            "satisfied": [name for name in requested if name in after],
            "still_missing": [name for name in requested if name not in after],
            "web_dir": bool(web_dir),
            "web_mounted": mounted,
            "duration_ms": int((time.time() - started) * 1000),
        }
    )


SOURCE_PROVIDER_RANK = {"Hugging Face": 0, "Civitai": 1}
# 夸克模型库统一排在这一档：不按库名枚举，用户新加的第 3、第 4…个库同样处理
QUARK_PROVIDER_RANK = 2


def _provider_rank(candidate: dict[str, Any]) -> int:
    if candidate.get("quark"):
        return QUARK_PROVIDER_RANK
    return SOURCE_PROVIDER_RANK.get(str(candidate.get("provider") or ""), 9)


def _exact_source_sort_key(candidate: dict[str, Any]) -> tuple:
    """精确同名候选的排序：夸克模型库命中排最前，其次才是 Hugging Face / Civitai。

    夸克来源经夸克 PC 客户端下载（会员高速通道，实测 40 MB/s 上下）；Hugging Face / Civitai
    是境外直链，要经过代理出去，实测只有个位数 MB/s。两边置信度都是 1.0 时若按来源顺序排，
    Hugging Face 会排在夸克前面，用户点第一个就走了慢链路 —— 这里把夸克提到最前。
    """
    provider = str(candidate.get("provider") or "")
    return (
        0 if candidate.get("quark") else 1,
        -float(candidate.get("confidence") or 0),
        _provider_rank(candidate),
        provider,
    )


def _similarity_sort_key(candidate: dict[str, Any]) -> tuple:
    return (-float(candidate.get("confidence") or 0), _provider_rank(candidate))


@PromptServer.instance.routes.post("/findmodels/sources")
async def find_sources(request: web.Request) -> web.Response:
    payload = await _json_body(request)
    _bind_request_user(request)
    name = str(payload.get("name", "")).strip()
    category = str(payload.get("category", "unknown")).strip()
    if not name:
        raise web.HTTPBadRequest(text="Missing model name")
    async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
        quark_search = asyncio.create_task(_quark_candidates(session, name, category))
        results = await asyncio.gather(
            _civitai_candidates(session, name),
            _huggingface_candidates(session, name),
            return_exceptions=True,
        )
        quark: list[dict[str, Any]] = []
        quark_error = ""
        try:
            quark = await quark_search
        except LibraryIndexError as error:
            quark_error = error.message
        except Exception as error:  # noqa: BLE001 - 查库失败不影响其他来源
            quark_error = f"{type(error).__name__}: {error}"
    civitai = results[0] if isinstance(results[0], list) else []
    huggingface = results[1] if isinstance(results[1], list) else []
    exact_web = [candidate for candidate in civitai + huggingface if _exact_model_name(name, candidate["name"])]
    known = KNOWN_MODEL_SOURCES.get(basename(name).lower())
    verified_known = []
    if known:
        checked_known = await _validate_web_candidate(session, dict(known))
        if checked_known:
            verified_known.append(checked_known)
    exact_quark = [candidate for candidate in quark if _exact_model_name(name, candidate["name"])]
    checked_web = await asyncio.gather(
        *(_validate_web_candidate(session, candidate) for candidate in exact_web),
        return_exceptions=True,
    )
    exact_candidates = [
        candidate for candidate in [*verified_known, *checked_web, *exact_quark] if isinstance(candidate, dict)
    ]
    for candidate in exact_candidates:
        candidate["exact"] = True
        candidate["downloadable"] = True
    exact_candidates.sort(key=_exact_source_sort_key)
    similar_candidates = sorted(
        [
            {**candidate, "exact": False, "downloadable": False}
            for candidate in [*civitai, *huggingface, *quark]
            if not _exact_model_name(name, candidate.get("name", ""))
            and float(candidate.get("confidence") or 0) >= 0.62
        ],
        key=_similarity_sort_key,
    )
    candidates = [*exact_candidates, *similar_candidates][:12]
    size = next((_size_value(candidate.get("size")) for candidate in candidates if candidate.get("size")), None)
    # 夸克库有同名文件时提示前端：第一个候选是夸克客户端下载，其余是慢速直链
    quark_exact_count = sum(1 for candidate in candidates if candidate.get("exact") and candidate.get("quark"))
    return web.json_response({
        "name": name,
        "size": size,
        "candidates": candidates,
        "exact_count": len(exact_candidates),
        "quark_exact_count": quark_exact_count,
        "quark_error": quark_error,
        "search_urls": {
            "huggingface": f"https://huggingface.co/models?search={quote(_safe_query(name))}",
            "civitai": f"https://civitai.com/search/models?sortBy=models_v9&query={quote(_safe_query(name))}",
        },
    })


async def _quark_download_url(session: aiohttp.ClientSession, payload: dict[str, Any]) -> str:
    share_id = str(payload.get("share_id", ""))
    filename = basename(str(payload.get("filename", "")))
    if filename:
        refreshed = await _quark_candidates(
            session,
            filename,
            "unknown",
            {"share_id": share_id, "name": "Quark", "url": f"https://pan.quark.cn/s/{share_id}"},
        )
        exact = next((item for item in refreshed if _exact_model_name(filename, item.get("name", ""))), None)
        if exact:
            payload = exact["quark"]
    token_data = await _quark_json(
        session,
        "POST",
        "/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
        share_id=share_id,
        data={"pwd_id": share_id, "passcode": _library_passcode(share_id)},
    )
    stoken = ((token_data or {}).get("data") or {}).get("stoken")
    fid = str(payload.get("fid") or "").strip()
    fid_token = _quark_token(payload.get("fid_token") or payload.get("fids_token"))
    if not stoken:
        raise web.HTTPBadGateway(text="夸克分享 token 获取失败，分享链接可能失效或需要重新登录")
    if not fid or not fid_token:
        raise web.HTTPBadGateway(text="夸克文件 token 缺失，正在使用的分享文件信息已经失效")
    request_data = {
        "fids": [fid],
        "pwd_id": share_id,
        "stoken": stoken,
        "fid_token": [fid_token],
    }
    errors = []
    for endpoint in (
        "/file/download?pr=ucpro&fr=pc&uc_param_str=",
        "/file/share/download?pr=ucpro&fr=pc&uc_param_str=",
    ):
        download = await _quark_json(session, "POST", endpoint, share_id=share_id, data=request_data)
        if download and (download.get("message") or download.get("code")):
            errors.append(f"{download.get('code', '')}: {download.get('message', '')}".strip(": "))
        entries = (download or {}).get("data") or []
        url = entries[0].get("download_url") if entries else None
        if _allowed_quark_download_url(url):
            return url
    detail = errors[0] if errors else "需要登录或文件超过公开下载大小限制"
    if detail.startswith("31001"):
        detail = "夸克要求登录。请在设置中保存已登录 pan.quark.cn 的 Cookie 后重试"
    elif detail.startswith("41020") or "token校验" in detail.lower():
        detail = "夸克文件 token 校验失败，插件已重新读取分享目录但服务端仍拒绝"
    elif detail.startswith("23018") or "download file size limit" in detail.lower():
        detail = "夸克限制该大文件通过公开分享直链下载；请在设置中保存有效登录 Cookie 后重试，或使用已验证的同名备用来源"
    raise web.HTTPBadGateway(text=f"夸克拒绝直链下载：{detail}")


async def _direct_web_fallback(session: aiohttp.ClientSession, filename: str) -> dict[str, Any] | None:
    """Find a verified, exact-name direct URL when a cloud-share download fails."""
    known = KNOWN_MODEL_SOURCES.get(basename(filename).lower())
    if known:
        checked = await _validate_web_candidate(session, dict(known))
        if checked:
            return checked
    civitai, huggingface = await asyncio.gather(
        _civitai_candidates(session, filename),
        _huggingface_candidates(session, filename),
    )
    exact = [
        candidate
        for candidate in [*huggingface, *civitai]
        if _exact_model_name(filename, candidate.get("name", ""))
    ]
    checked = await asyncio.gather(
        *(_validate_web_candidate(session, candidate) for candidate in exact),
        return_exceptions=True,
    )
    return next((candidate for candidate in checked if isinstance(candidate, dict)), None)


async def _quark_verified_hit(quark: dict[str, Any]) -> dict[str, Any] | None:
    """下载前按模型库索引回读文件所在目录，刷新 fid_token / stoken（1 次接口调用，约 0.3 秒）。

    成功返回带最新 token 的文件信息，引擎据此直接转存下载，跳过逐层查库；
    任何异常都返回 None，由引擎自行查库（保持旧行为可用）。
    """
    try:
        index = _quark_index()
        filename = str(quark.get("filename") or "")
        entry = {
            "share_id": quark.get("share_id"),
            "fid": quark.get("fid"),
            "file_name": filename or str(quark.get("fid") or ""),
            "fid_token": quark.get("fid_token"),
            "dir_fid": quark.get("dir_fid"),
            "size": 0,
        }
        resolved = await index.resolve(entry) if entry["dir_fid"] and entry["fid"] else None
        if resolved is None:
            # 索引里的目录已失效：重建后再查一次
            index.invalidate()
            hits = await index.lookup(filename)
            if not hits:
                return None
            resolved = await index.resolve(hits[0])
        return resolved
    except Exception:  # noqa: BLE001 - 兜底交给引擎自行查库
        return None


def _quark_client_module():
    try:
        if str(Path(__file__).resolve().parent) not in sys.path:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
        import quark_client_fetch as qcf
    except ImportError as error:
        raise web.HTTPBadGateway(text=f"夸克客户端下载引擎加载失败: {error}") from error
    # 把插件已验证的客户端 UA 与模型库配置交给引擎，避免引擎再反向 import 本模块
    qcf.QUARK_USER_AGENT_OVERRIDE = QUARK_USER_AGENT
    qcf.LIBRARIES_OVERRIDE = [dict(library) for library in _quark_libraries()]
    return qcf


@PromptServer.instance.routes.post("/findmodels/quark-client/restart")
async def restart_quark_client(request: web.Request) -> web.Response:
    """用户明确点击后：请夸克客户端自行退出并带调试端口重启（不强杀；退不出会如实报错）。"""
    try:
        return web.json_response(await asyncio.to_thread(_quark_client_module().restart_client_with_cdp))
    except Exception as error:  # noqa: BLE001 - ClientError 与其他异常统一转成可读原因
        code = getattr(error, "code", "")
        message = getattr(error, "message", None) or str(error)
        raise web.HTTPBadGateway(text=f"夸克客户端重启失败[{code}]: {message}" if code else message) from error


def _quark_client_pipeline(
    quark: dict[str, Any],
    filename: str,
    category: str,
    expected_size: int | None,
    target_dir: Path,
    progress: dict[str, Any] | None,
    hit: dict[str, Any] | None = None,
    cancel_event: threading.Event | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """夸克来源下载统一经官方夸克 PC 客户端完成：

    分享解析 → 转存到自己网盘 → CDP 注入客户端下载任务 → 轮询状态 → 大小/魔数校验。
    不使用浏览器下载、HTTP 直链下载或第三方下载器；失败时给出可定位原因，不做直链降级。

    hit：由模型库索引解析并刷新过 token 的文件信息；传入后跳过逐层查库（省 1~2 分钟）。
    cancel_event / run_id：本次执行专属的取消事件与运行标识，由调用方在启动线程前捕获，
    避免“暂停后立刻继续”时旧线程读到新一轮的状态。
    """
    qcf = _quark_client_module()

    def still_current() -> bool:
        return progress is None or run_id is None or progress.get("_run_id") == run_id

    def on_progress(info: dict[str, Any]) -> None:
        if progress is not None and still_current():
            # 客户端字段在版本之间类型不稳定（数字 / 数字字符串）：一律先转数值，
            # 否则这里抛一次异常，前端就再也拿不到速度更新，表现为“速度卡住不动”。
            progress.update(
                downloaded=_size_value(info.get("downloaded")) or 0,
                total=_size_value(info.get("total")) or _size_value(progress.get("total")) or 0,
                # 客户端自报的实时速度（B/s）：前端直接用这个显示，比按累计字节算更贴近真实
                client_speed=int(_float_value(info.get("speed"))),
                client_speed_at=time.time(),
                updated_at=time.time(),
            )

    def cancel_check() -> bool:
        if progress is None:
            return False
        if cancel_event is not None and cancel_event.is_set():
            return True
        return bool(progress.get("cancel_requested")) and still_current()

    try:
        result = qcf.download_via_client(
            filename=filename,
            save_dir=str(target_dir),
            expected_size=expected_size,
            progress_cb=on_progress,
            hit=hit,
            cancel_check=cancel_check,
            cookie=_load_quark_cookie(),
        )
    except qcf.ClientError as error:
        raise web.HTTPBadGateway(text=f"夸克客户端下载失败[{error.code}]: {error.message}") from error
    except Exception as error:  # noqa: BLE001
        raise web.HTTPBadGateway(text=f"夸克客户端下载异常: {type(error).__name__}: {error}") from error
    if result.get("status") == "exists":
        # 客户端侧发现同名文件已存在：同样按“已完成”处理，不把已有文件报成下载失败
        size = _size_value(result.get("size")) or 0
        if progress is not None:
            progress.update(
                status="completed",
                phase="local_exists",
                provider="夸克客户端",
                downloaded=size,
                total=size or expected_size,
                error=None,
                updated_at=time.time(),
            )
        _clear_filename_cache(category)
        return {
            "downloaded": True,
            "local_existing": True,
            "filename": filename,
            "relative_name": filename,
            "category": category,
            "path": result.get("path"),
            "size": size,
            "client": True,
        }
    if progress is not None:
        progress.update(provider="夸克客户端", updated_at=time.time())
    _clear_filename_cache(category)
    return {
        "downloaded": True,
        "filename": filename,
        "relative_name": filename,
        "category": category,
        "path": result["path"],
        "size": result["size"],
        "client": True,
    }


async def _download_model_payload(payload: dict[str, Any], progress: dict[str, Any] | None = None) -> dict[str, Any]:
    url = str(payload.get("url", "")).strip()
    quark = payload.get("quark")
    category = str(payload.get("category", "")).strip()
    filename = _safe_filename(str(payload.get("filename", "")))
    expected_size = _size_value(payload.get("size"))
    if not quark and not _allowed_download_url(url):
        raise web.HTTPBadRequest(text="Only approved HTTPS model providers are allowed")

    target_dir = _target_directory(category)
    target = (target_dir / filename).resolve()
    if target.parent != target_dir:
        raise web.HTTPBadRequest(text="Invalid target path")
    if target.exists():
        existing_size = target.stat().st_size
        if _local_model_ready(target, expected_size):
            # 目标位置已有完整可用的模型（上一次下载已完成、或用户自己放进去的）：
            # 不再重复传输，按“已完成”返回，让前端把控件改指向它并把模型移出缺失列表。
            if progress is not None:
                progress.update(
                    status="completed",
                    phase="local_exists",
                    downloaded=existing_size,
                    total=existing_size or expected_size,
                    error=None,
                    updated_at=time.time(),
                )
            _clear_filename_cache(category)
            return {
                "downloaded": True,
                "local_existing": True,
                "filename": filename,
                "relative_name": filename,
                "category": category,
                "path": str(target),
                "size": existing_size,
            }
        # 存在但校验不通过（0 字节 / 残缺 / 网页错误页）：改名备份后重新下载，绝不删除用户文件
        backup = target.with_name(f"{target.name}.invalid-{int(time.time())}")
        try:
            target.replace(backup)
        except OSError as error:
            raise web.HTTPConflict(
                text=f"本地同名文件校验未通过，且无法备份（{error}）；已停止下载以免覆盖：{target}"
            ) from error
        if progress is not None:
            progress.update(phase="replacing_invalid", updated_at=time.time())


    temp_path: Path | None = None
    persistent_partial = progress is not None
    try:
        if progress is not None:
            temp_path = Path(progress.get("temp_path") or (target_dir / f".{filename}.{progress['id']}.part"))
            progress["temp_path"] = str(temp_path)
            downloaded = temp_path.stat().st_size if temp_path.exists() else 0
            progress.update(
                status="downloading",
                filename=filename,
                category=category,
                downloaded=downloaded,
                total=progress.get("total") or expected_size,
                error=None,
                updated_at=time.time(),
            )
        else:
            fd, temp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".part", dir=target_dir)
            os.close(fd)
            temp_path = Path(temp_name)
            downloaded = 0
        if isinstance(quark, dict):
            # 夸克来源统一经夸克 PC 客户端下载（不使用 HTTP 直链 / 浏览器 / 第三方下载）
            # 自动下载已在查库阶段刷新过 token，直接复用，不再重复回读目录
            hit = progress.get("quark_hit") if progress is not None else None
            if hit is None:
                hit = await _quark_verified_hit(quark)
            # 取消事件与运行标识必须在这里（启动线程前）捕获：线程一旦跑起来，
            # “继续”可能已经换成了新一份事件；worker_done 让“继续”知道旧线程是否真的收尾了。
            cancel_event = progress.get("_cancel_event") if progress is not None else None
            run_id = progress.get("_run_id") if progress is not None else None
            worker_done = threading.Event() if progress is not None else None
            if progress is not None:
                progress["_worker_done"] = worker_done

            def _run_client_pipeline() -> dict[str, Any]:
                try:
                    return _quark_client_pipeline(
                        quark, filename, category, expected_size, target_dir, progress,
                        hit, cancel_event, run_id,
                    )
                finally:
                    if worker_done is not None:
                        worker_done.set()

            return await asyncio.to_thread(_run_client_pipeline)
        async with aiohttp.ClientSession(timeout=DOWNLOAD_TIMEOUT, trust_env=True) as session:
            headers = {"User-Agent": "Mozilla/5.0 ComfyUI_FindModels/1.14.1", "Referer": url}
            if downloaded:
                headers["Range"] = f"bytes={downloaded}-"
            async with session.get(
                url,
                headers=headers,
                allow_redirects=True,
            ) as response:
                allowed = _allowed_download_url(str(response.url)) or _allowed_quark_download_url(str(response.url))
                if response.status not in {200, 206} or not allowed:
                    raise web.HTTPBadGateway(text=f"Download failed with HTTP {response.status}")
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type or "application/json" in content_type:
                    raise web.HTTPBadGateway(text="下载地址返回了网页或错误信息，而不是模型文件")
                if downloaded and response.status != 206:
                    downloaded = 0
                response_size = _size_value(
                    response.headers.get("X-Linked-Size")
                    or response.headers.get("X-File-Size")
                    or response.headers.get("Content-Length")
                )
                total = (
                    expected_size
                    or _content_range_total(response.headers.get("Content-Range"))
                    or ((downloaded + response_size) if downloaded and response_size else response_size)
                )
                if progress is not None:
                    progress.update(total=total, updated_at=time.time())
                with temp_path.open("ab" if downloaded else "wb") as output:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        output.write(chunk)
                        downloaded += len(chunk)
                        if progress is not None:
                            progress.update(downloaded=downloaded, total=total, updated_at=time.time())
        if not _is_model_payload(temp_path):
            raise web.HTTPBadGateway(text="下载结果不是有效模型文件，可能是登录页面、错误信息或 Git LFS 指针")
        temp_path.replace(target)
        tolerance = max(1024 * 1024, int(expected_size * 0.001)) if expected_size else 0
        if expected_size and abs(target.stat().st_size - expected_size) > tolerance:
            target.unlink()
            raise web.HTTPBadGateway(text="下载文件大小与来源不一致，已删除不完整文件")
        _clear_filename_cache(category)
    except web.HTTPException:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
        raise web.HTTPBadGateway(text=f"Download failed: {error}") from error
    finally:
        if temp_path and temp_path.exists() and not persistent_partial:
            temp_path.unlink()

    return {
        "downloaded": True,
        "filename": filename,
        "relative_name": filename,
        "category": category,
        "path": str(target),
        "size": target.stat().st_size,
    }


async def _auto_search_hit(name: str, progress: dict[str, Any]) -> dict[str, Any] | None:
    """自动下载第一步：按持久化模型库索引找完全同名文件（按配置顺序遍历全部模型库）。

    首次建索引约 40 秒，之后查询单次毫秒级；全部在任务内异步完成，接口立即返回，不再触发前端 60 秒超时。
    找不到返回 None；索引不可用 / 网络失败抛 LibraryIndexError（带真实原因）。
    """
    index = _quark_index()
    progress.update(phase="building_index", updated_at=time.time())
    await index.ensure()
    progress.update(phase="lookup", updated_at=time.time())
    hits = await index.lookup(name)
    for hit in hits:
        progress.update(
            phase="verify",
            provider=hit.get("provider"),
            total=_size_value(hit.get("size")),
            updated_at=time.time(),
        )
        resolved = await index.resolve(hit)
        if resolved and _exact_model_name(name, str(resolved.get("file_name") or "")):
            return resolved
    if hits:
        # 索引里有、但原目录里已经找不到：索引过期，下次查询重建（纯未命中不动索引）
        index.invalidate()
    return None


async def _run_download_job(job_id: str, payload: dict[str, Any]) -> None:
    """下载任务执行体：自动下载先走模型库索引查库（status=searching），命中后进入客户端下载。"""
    progress = DOWNLOAD_JOBS.get(job_id)
    if progress is None:
        # 任务可能已被“取消 → 列表刷新”移除：没有任务对象就没什么可写的，安静结束，
        # 不能让 KeyError 变成 “Task exception was never retrieved”。
        DOWNLOAD_TASKS.pop(job_id, None)
        return
    try:
        progress.setdefault("started_at", time.time())
        # 每次执行都换一份取消事件与运行标识：暂停/继续后，上一轮仍在客户端轮询的下载线程
        # 只认自己那份事件，不会被“继续”时的新一轮重置掉（否则同一个文件会被下两遍）。
        progress["_cancel_event"] = threading.Event()
        progress["_run_id"] = uuid.uuid4().hex
        payload = dict(payload)
        if payload.get("auto") and not payload.get("quark"):
            name = str(payload.get("original") or payload.get("filename") or "")
            progress.update(status="searching", error=None, phase="building_index", updated_at=time.time())
            hit = await _auto_search_hit(name, progress)
            if hit is None:
                libraries = _quark_libraries()
                if not libraries:
                    raise web.HTTPNotFound(
                        text="还没有配置任何夸克模型库链接：请到「设置 → 模型库链接」添加分享链接后再试"
                    )
                status = _quark_index().status()
                age = status.get("age_seconds")
                age_text = f"{int(age) // 60} 分钟前" if isinstance(age, (int, float)) else "未知时间"
                raise web.HTTPNotFound(
                    text=(
                        f"{len(libraries)} 个夸克模型库中均未找到文件名完全一致的模型，已停止自动下载"
                        f"（索引 {status.get('files', 0)} 个文件，建于 {age_text}）"
                    )
                )
            payload.update(
                size=_size_value(hit.get("size")),
                quark={
                    "share_id": hit.get("share_id"),
                    "fid": hit.get("fid"),
                    "fid_token": hit.get("fid_token"),
                    "filename": hit.get("file_name"),
                    "dir_fid": hit.get("dir_fid"),
                },
            )
            progress.update(
                payload=payload,
                provider=hit.get("provider"),
                total=_size_value(hit.get("size")),
                quark_hit=hit,
            )
        progress.update(status="queued", phase=None, updated_at=time.time())
        result = await _download_model_payload(payload, progress)
        progress.update(status="completed", result=result, downloaded=result["size"], total=result["size"])
    except asyncio.CancelledError:
        progress.update(phase=None)
        if progress.get("status") != "cancelled":
            progress.update(status="paused")
    except Exception as error:
        progress.update(status="failed", phase=None, error=getattr(error, "text", None) or str(error))
    finally:
        progress["updated_at"] = time.time()
        progress.pop("quark_hit", None)
        DOWNLOAD_TASKS.pop(job_id, None)


def _purge_download_jobs() -> None:
    cutoff = time.time() - 3600
    for job_id, job in list(DOWNLOAD_JOBS.items()):
        if job.get("status") in {"completed", "failed", "cancelled"} and _float_value(job.get("updated_at")) < cutoff:
            DOWNLOAD_JOBS.pop(job_id, None)


def _drop_cancelled_jobs() -> int:
    """把已取消的任务从任务表移除；返回移除的数量。

    用户取消一个任务，就代表不再关心它：任务列表（“刷新任务”与轮询都走同一个接口）不再显示它，
    计数徽章也不再把它算进去。任务对象本身仍被正在收尾的后台线程引用，移除不影响它停止下载。
    """
    dropped = [job_id for job_id, job in DOWNLOAD_JOBS.items() if job.get("status") == "cancelled"]
    for job_id in dropped:
        DOWNLOAD_JOBS.pop(job_id, None)
    return len(dropped)


ACTIVE_DOWNLOAD_STATUSES = {"queued", "searching", "downloading", "pausing", "paused", "failed"}


async def _cancel_download_task(job_id: str) -> None:
    job = DOWNLOAD_JOBS.get(job_id)
    if job is not None:
        # 客户端下载在工作线程里轮询，靠这个标记让引擎停止客户端任务；
        # 事件对象按“每次执行”独立，暂停后立刻继续也不会把旧线程的停止信号清掉。
        job["cancel_requested"] = True
        event = job.get("_cancel_event")
        if isinstance(event, threading.Event):
            event.set()
    task = DOWNLOAD_TASKS.get(job_id)
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _public_download_job(job: dict[str, Any]) -> dict[str, Any]:
    public = {key: value for key, value in job.items() if key not in {
        "payload", "temp_path", "quark_hit", "cancel_requested", "owner",
        # 客户端原始速度只用于换算，对外统一用 speed/speed_source 表达
        "client_speed", "client_speed_at",
    } and not key.startswith("_")}
    started_at = _float_value(job.get("started_at"))
    downloaded = _size_value(job.get("downloaded")) or 0
    total = _size_value(job.get("total"))
    if started_at:
        # 已结束的任务耗时定格在结束时刻，不随时间继续增长
        status = str(job.get("status") or "")
        finished = status in {"completed", "failed", "cancelled"}
        ended_at = _float_value(job.get("updated_at"), started_at)
        now = time.time()
        elapsed = max(0.0, (ended_at if finished else now) - started_at)
        average = downloaded / elapsed if elapsed > 0 and downloaded > 0 else 0
        speed = average
        source = "average"
        client_at = _float_value(job.get("client_speed_at"))
        if not finished:
            # 进行中优先用夸克客户端自报的实时速度（instSpeed/displaySpeed），
            # 客户端拿不到再退化为“本进程按字节差计算的瞬时速度”，
            # 两者都没有（查库/转存阶段字节不动）时保留平均值，避免显示成 0 让人以为卡住。
            client_speed = _size_value(job.get("client_speed")) or 0
            window = _instant_speed(job, downloaded, now=now)
            if client_speed > 0 and client_at and now - client_at <= 15:
                speed, source = client_speed, "client"
            elif window > 0:
                speed, source = window, "window"
        public["elapsed"] = round(elapsed, 1)
        public["speed"] = round(speed, 1)
        public["speed_source"] = source
        public["speed_at"] = round(client_at or now, 1)
        public["eta"] = round((total - downloaded) / speed, 1) if total and speed > 0 and total > downloaded else None
    return public


SPEED_MIN_INTERVAL = 1.0


def _instant_speed(job: dict[str, Any], downloaded: int, now: float | None = None) -> float:
    """按“距上次采样的字节差 / 时间差”计算瞬时速度，并做一次平滑；样本不足时返回 0。

    前端每 750 毫秒轮询一次，这里至少间隔 SPEED_MIN_INTERVAL 秒才采一个样本，
    避免把单次轮询间的抖动当成速度。状态只写在任务字典的私有键（下划线开头）里，不会对外输出。
    """
    now = time.time() if now is None else now
    last_at = job.get("_speed_at")
    last_bytes = job.get("_speed_bytes")
    speed = 0.0
    if last_at is not None and downloaded >= (last_bytes or 0) and now - last_at >= SPEED_MIN_INTERVAL:
        instant = (downloaded - (last_bytes or 0)) / (now - last_at)
        smoothed = job.get("_speed_now")
        speed = instant if not smoothed else smoothed * 0.5 + instant * 0.5
        job["_speed_now"] = speed
    if last_at is None or now - last_at >= SPEED_MIN_INTERVAL or (last_bytes is not None and downloaded < last_bytes):
        job["_speed_at"] = now
        job["_speed_bytes"] = downloaded
    return speed


@PromptServer.instance.routes.post("/findmodels/auto-fetch")
async def auto_fetch_model(request: web.Request) -> web.Response:
    """复制模型名后的一键补齐：立即创建任务并返回，查库在任务内异步完成。

    场景处理：
    - 目标文件已存在 → status=exists，不覆盖；
    - 同名任务正在查库 / 排队 / 下载中 / 已暂停 → status=duplicate，返回现有任务，不重复创建；
    - 同名任务上次已失败 → 丢弃旧失败记录，重新查库（允许重试）；
    - 全部已配置的库都没有精确同名 → 任务 status=failed，error 给出真实原因；
    - 命中后走既有 job 管道（夸克客户端下载、魔数校验、大小比对）。
    接口本身不再等待查库结果（旧实现同步查库 1~2 分钟，超过前端 60 秒超时，表现为“自动下载未启动：Fetch timeout”）。
    """
    payload = await _json_body(request)
    user_key = _bind_request_user(request)
    name = str(payload.get("name", "")).strip()
    category = str(payload.get("category", "")).strip() or "unknown"
    if not name:
        raise web.HTTPBadRequest(text="Missing model name")
    filename = basename(name)
    target_dir = _target_directory(category)
    target = (target_dir / _safe_filename(filename)).resolve()
    if target.parent != target_dir:
        raise web.HTTPBadRequest(text="Invalid target path")
    if target.exists():
        if _local_model_ready(target, None):
            return web.json_response({
                "status": "exists",
                "filename": filename,
                "category": category,
                "path": str(target),
                "message": f"本地已有完整文件，未重复下载：{target}",
            })
        # 存在但不是有效模型（残缺/占位/错误页）：改名备份后再下载，不静默阻断、也不删用户文件
        backup = target.with_name(f"{target.name}.invalid-{int(time.time())}")
        try:
            target.replace(backup)
        except OSError as error:
            raise web.HTTPConflict(text=f"本地同名文件校验未通过且无法备份：{error}") from error
        _clear_filename_cache(category)
    _purge_download_jobs()
    existing = next(
        (
            job
            for job in DOWNLOAD_JOBS.values()
            if job.get("filename", "").lower() == filename.lower()
            and job.get("category") == category
            and job.get("owner", LOCAL_USER_KEY) == user_key
            and job.get("status") in ACTIVE_DOWNLOAD_STATUSES
        ),
        None,
    )
    if existing:
        if existing.get("status") == "failed":
            # 上一次尝试已失败：不拿旧失败任务充数，移除后重新查库（否则用户永远无法重试）
            DOWNLOAD_JOBS.pop(str(existing.get("id")), None)
        else:
            return web.json_response({
                "status": "duplicate",
                "job": _public_download_job(existing),
                "message": f"同名下载任务已存在（状态：{existing.get('status')}），未重复创建",
            })
    job_id = uuid.uuid4().hex
    now = time.time()
    download_payload = {"filename": filename, "category": category, "original": name, "auto": True}
    DOWNLOAD_JOBS[job_id] = {
        "id": job_id,
        "status": "searching",
        "phase": "building_index",
        "filename": filename,
        "category": category,
        "original": name,
        "downloaded": 0,
        "total": 0,
        "created_at": now,
        "updated_at": now,
        "owner": user_key,
        "payload": download_payload,
    }
    DOWNLOAD_TASKS[job_id] = asyncio.create_task(_run_download_job(job_id, download_payload))
    return web.json_response({
        "status": "started",
        "job": _public_download_job(DOWNLOAD_JOBS[job_id]),
        "message": f"已开始在 {len(_quark_libraries()) or 0} 个夸克模型库中查找完全同名文件",
    })


@PromptServer.instance.routes.post("/findmodels/download/start")
async def start_download_model(request: web.Request) -> web.Response:
    user_key = _bind_request_user(request)
    payload = await _json_body(request)
    _safe_filename(str(payload.get("filename", "")))
    category = str(payload.get("category", "")).strip()
    _target_directory(category)
    if not payload.get("quark") and not _allowed_download_url(str(payload.get("url", "")).strip()):
        raise web.HTTPBadRequest(text="Only approved HTTPS model providers are allowed")
    _purge_download_jobs()
    filename = basename(str(payload.get("filename", "")))
    existing = next(
        (
            job
            for job in DOWNLOAD_JOBS.values()
            if job.get("filename", "").lower() == filename.lower()
            and job.get("category") == category
            and job.get("owner", LOCAL_USER_KEY) == user_key
            and job.get("status") in ACTIVE_DOWNLOAD_STATUSES
        ),
        None,
    )
    if existing:
        if existing.get("status") != "failed":
            return web.json_response(_public_download_job(existing))
        # 上一次已失败：不拿旧失败任务充数，移除后新建任务（否则点“下载”永远只拿回那条失败记录）
        DOWNLOAD_JOBS.pop(str(existing.get("id")), None)
    job_id = uuid.uuid4().hex
    DOWNLOAD_JOBS[job_id] = {
        "id": job_id,
        "status": "queued",
        "filename": filename,
        "category": category,
        "original": str(payload.get("original", "")),
        "node_id": payload.get("node_id"),
        "widget": payload.get("widget"),
        "downloaded": 0,
        "total": _size_value(payload.get("size")),
        "created_at": time.time(),
        "updated_at": time.time(),
        "owner": user_key,
        "payload": dict(payload),
    }
    DOWNLOAD_TASKS[job_id] = asyncio.create_task(_run_download_job(job_id, payload))
    return web.json_response(_public_download_job(DOWNLOAD_JOBS[job_id]))


def _job_for_request(request: web.Request, job_id: str) -> dict[str, Any]:
    """取当前访问者名下的任务；别人的任务一律按“不存在”处理，不泄露任务是否存在的差异。"""
    user_key = _bind_request_user(request)
    job = DOWNLOAD_JOBS.get(job_id)
    if not job or job.get("owner", LOCAL_USER_KEY) != user_key:
        raise web.HTTPNotFound(text="Download task not found")
    return job


@PromptServer.instance.routes.get("/findmodels/download/jobs")
async def download_model_jobs(request: web.Request) -> web.Response:
    """任务列表：“刷新任务”按钮与前端轮询都调用它。

    - 已取消的任务在这里被移除，不再返回；
    - 只返回当前访问者名下的任务（多用户隔离：看不到别人的下载内容）。
    """
    user_key = _bind_request_user(request)
    _purge_download_jobs()
    _drop_cancelled_jobs()
    jobs = sorted(DOWNLOAD_JOBS.values(), key=lambda job: _float_value(job.get("created_at")), reverse=True)
    mine = [job for job in jobs if job.get("owner", LOCAL_USER_KEY) == user_key]
    return web.json_response({"jobs": [_public_download_job(job) for job in mine]})


@PromptServer.instance.routes.post("/findmodels/download/pause")
async def pause_download_model(request: web.Request) -> web.Response:
    job_id = str((await _json_body(request)).get("job_id", "")).strip()
    job = _job_for_request(request, job_id)
    if job.get("status") not in {"queued", "searching", "downloading"}:
        raise web.HTTPConflict(text="Only an active download can be paused")
    job.update(status="pausing", updated_at=time.time())
    await _cancel_download_task(job_id)
    # 等待任务停下的这段时间里，用户可能已经点了“取消”：这时保持“已取消”，不能被改回“已暂停”
    if job.get("status") == "pausing":
        job.update(status="paused", updated_at=time.time())
    return web.json_response(_public_download_job(job))


@PromptServer.instance.routes.post("/findmodels/download/resume")
async def resume_download_model(request: web.Request) -> web.Response:
    job_id = str((await _json_body(request)).get("job_id", "")).strip()
    job = _job_for_request(request, job_id)
    if job.get("status") not in {"paused", "failed"}:
        raise web.HTTPConflict(text="Only a paused or failed download can be resumed")
    payload = job.get("payload")
    if not isinstance(payload, dict):
        raise web.HTTPConflict(text="Download task cannot be resumed")
    # 上一轮的夸克下载线程可能还在客户端轮询里（最长一个 3 秒的轮询周期才看到取消标记）。
    # 先等它真正退出，再清掉取消标记、启动新一轮；否则同一个 fid 会出现两个客户端任务，
    # 旧的还会把新任务从客户端里删掉，表现为“继续之后进度不动”。
    worker_done = job.get("_worker_done")
    if isinstance(worker_done, threading.Event) and not worker_done.is_set():
        await asyncio.to_thread(worker_done.wait, 8)
    # 自动下载任务在查库阶段被暂停时 payload 里还没有 quark：重试会重新走索引查库
    job.update(status="queued", error=None, cancel_requested=False, updated_at=time.time())
    DOWNLOAD_TASKS[job_id] = asyncio.create_task(_run_download_job(job_id, payload))
    return web.json_response(_public_download_job(job))


@PromptServer.instance.routes.get("/findmodels/quark-index")
async def quark_index_status(request: web.Request) -> web.Response:
    """夸克模型库索引状态（文件数、构建时间、是否正在构建、最近一次失败原因）。"""
    return web.json_response(_quark_index().status())


@PromptServer.instance.routes.post("/findmodels/quark-index/refresh")
async def quark_index_refresh(request: web.Request) -> web.Response:
    """强制重建夸克模型库索引（约 40 秒；期间查库请求会等待同一次重建完成）。"""
    _bind_request_user(request)
    try:
        return web.json_response(await asyncio.wait_for(_quark_index().refresh(), timeout=300))
    except LibraryIndexError as error:
        raise web.HTTPBadGateway(text=f"夸克模型库索引重建失败：{error.message}") from error
    except asyncio.TimeoutError:
        raise web.HTTPGatewayTimeout(text="夸克模型库索引重建超时（300 秒），请稍后查看状态") from None


@PromptServer.instance.routes.post("/findmodels/download/cancel")
async def cancel_download_model(request: web.Request) -> web.Response:
    job_id = str((await _json_body(request)).get("job_id", "")).strip()
    job = _job_for_request(request, job_id)
    if job.get("status") == "completed":
        raise web.HTTPConflict(text="A completed download cannot be cancelled")
    job.update(status="cancelled", updated_at=time.time())
    await _cancel_download_task(job_id)
    temp_value = str(job.get("temp_path", "")).strip()
    if temp_value:
        temp_path = Path(temp_value)
        if temp_path.is_file():
            temp_path.unlink()
    job.update(downloaded=0, updated_at=time.time())
    return web.json_response(_public_download_job(job))

# 启动自动检测：ComfyUI 起来后逐个确认所有已添加模型库的分享链接是否还可达。
# 走独立线程 + 独立事件循环，失败只记在状态里，绝不影响插件加载或工作流运行。
_start_library_check_thread()
