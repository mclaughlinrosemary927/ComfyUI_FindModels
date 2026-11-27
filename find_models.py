from __future__ import annotations

import asyncio
import contextvars
import hashlib
import inspect
import json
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

from .model_finder import MODEL_EXTENSIONS, analyze, basename, is_model_name, normalize_path, normalized_stem
from .node_installer import (
    COMFY_MANAGER_NODE_MAP_URL,
    allowed_repo_url,
    github_fallback_candidates,
    install_plugin,
    missing_workflow_node_packages,
    missing_workflow_node_types,
)
from .quark_library_index import LibraryIndexError, QuarkLibraryIndex
from . import quark_auth_crypto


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
QUARK_MODEL_LIBRARIES = (
    {"name": "夸克模型库 1", "share_id": "fb913d649b18", "url": "https://pan.quark.cn/s/fb913d649b18"},
    {"name": "夸克模型库 2", "share_id": "4680ac866516", "url": "https://pan.quark.cn/s/4680ac866516"},
)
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
EXTERNAL_FOLDER_CONFIG = Path(__file__).with_name("external_model_folder.json")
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
# 模型库分享链接（用户可增删）：落盘文件不存在时使用 QUARK_MODEL_LIBRARIES 作为默认值
QUARK_LIBRARIES_CONFIG = Path(__file__).with_name("quark_libraries.json")
EXTERNAL_INDEX_CACHE: dict[str, list[dict[str, Any]]] = {}
EXTERNAL_INDEX_ROOT: str | None = None
EXTERNAL_INDEX_TASK: asyncio.Task[Any] | None = None
EXTERNAL_INDEX_BUILT_AT = 0.0
EXTERNAL_INDEX_MAX_AGE = 120.0
LOCAL_SCAN_CACHE: dict[str, Any] = {"key": None, "index": {}, "built_at": 0.0, "seconds": 0.0}
LOCAL_SCAN_TTL_SECONDS = 5.0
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


def _resolve_node_registered_categories(node_type: Any, widget_name: Any, widget_value: Any = None) -> tuple[str | None, list[str]]:
    """Resolve model categories from the installed node's actual INPUT_TYPES registration."""
    candidates: list[str] = []
    try:
        import nodes

        node_class = nodes.NODE_CLASS_MAPPINGS.get(str(node_type or ""))
        input_types = node_class.INPUT_TYPES()
    except Exception:
        return None, []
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
    values = spec[0] if isinstance(spec, (tuple, list)) and spec else None
    if isinstance(values, (tuple, list)):
        normalized = {normalize_path(str(item)).lower() for item in values if isinstance(item, str)}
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
    try:
        source = inspect.getsource(node_class.INPUT_TYPES)
    except (OSError, TypeError):
        return None, candidates
    categories = {
        category
        for raw in re.findall(r"get_filename_list\(\s*['\"]([^'\"]+)['\"]", source)
        if (category := _registered_category(raw))
    }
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


def _external_category_hint(path: Path, root: Path) -> str | None:
    official_names: dict[str, str] = {
        category.lower(): category for category in DOWNLOAD_CATEGORY_ALIASES
    }
    registered = getattr(folder_paths, "folder_names_and_paths", None)
    if isinstance(registered, dict):
        official_names.update({str(category).lower(): str(category) for category in registered})
    for category, official_root in _registered_category_roots():
        official_names.setdefault(official_root.name.lower(), category)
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


def _load_external_folder() -> Path | None:
    try:
        data = json.loads(EXTERNAL_FOLDER_CONFIG.read_text(encoding="utf-8"))
        path = Path(str(data.get("path", ""))).expanduser().resolve()
        return path if path.is_dir() else None
    except (OSError, ValueError, TypeError):
        return None


def _save_external_folder(path: Path) -> None:
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_ROOT
    EXTERNAL_FOLDER_CONFIG.write_text(
        json.dumps({"path": str(path)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    EXTERNAL_INDEX_CACHE = {}
    EXTERNAL_INDEX_ROOT = None


def _choose_external_folder() -> Path | None:
    if os.name != "nt":
        raise RuntimeError("Native folder selection is currently supported on Windows only")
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
        "$dialog.Description = '选择外部模型库文件夹'; "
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


def _external_model_index(root: Path | None) -> dict[str, list[dict[str, Any]]]:
    index: dict[str, list[dict[str, Any]]] = {}
    if root is None or not root.is_dir():
        return index
    extensions = _registered_model_extensions()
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
                    "category_hint": _external_category_hint(path, root),
                }
            )
    return index


def _external_model_index_for_names(
    root: Path | None,
    wanted_names: set[str],
    category_hints: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Quickly find only the exact model filenames required by the current workflow."""
    index: dict[str, list[dict[str, Any]]] = {}
    wanted = {basename(name).lower() for name in wanted_names if basename(name)}
    if root is None or not root.is_dir() or not wanted:
        return index
    extensions = _registered_model_extensions()
    remaining = set(wanted)

    def scan(search_root: Path, names: set[str]) -> None:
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
                        "category_hint": _external_category_hint(path, root),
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
        category_roots = []
        for alias in DOWNLOAD_CATEGORY_ALIASES[category]:
            category_roots.extend((root / alias, root / "models" / alias, root / "ComfyUI" / "models" / alias))
        for category_root in dict.fromkeys(category_roots):
            if category_root.is_dir() and category_names:
                scan(category_root, category_names)
                category_names.difference_update(index)
                remaining.difference_update(index)
        if not remaining:
            return index

    if remaining:
        scan(root, remaining)
    return index


async def _refresh_external_index(root: Path) -> None:
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_ROOT, EXTERNAL_INDEX_TASK, EXTERNAL_INDEX_BUILT_AT
    try:
        fresh_index = await asyncio.to_thread(_external_model_index, root)
        EXTERNAL_INDEX_CACHE = fresh_index
        EXTERNAL_INDEX_ROOT = str(root)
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
    """迭代 root 下（跳过隐藏目录）的全部文件：yield (绝对路径, 文件名, 大小)。"""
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
                        if not entry.name.startswith("."):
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


def _loadable_exact_files(category: str, wanted: str, expected: int) -> list[tuple[str, str, int]]:
    """在该节点模型分类的注册目录下（含任意层级嵌套子目录）找出文件名完全一致、且真实有效的文件。

    以 ComfyUI 自己的 get_filename_list 为准：能被列出来，节点就一定能加载。
    返回 [(相对模型目录的路径, 绝对路径, 大小)]。
    """
    try:
        listing = folder_paths.get_filename_list(category)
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
                found[entry.casefold()] = (entry, str(path), size)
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
                for relative_name, path, size in _loadable_exact_files(category, wanted, expected):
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
                "needs_relink": not _value_already_targets(current, relative_name),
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


def _local_elsewhere(index: dict[str, list[dict[str, Any]]], model: dict[str, Any], limit: int = 5) -> list[dict[str, Any]]:
    """同名文件存在于扫描根目录的其他位置（节点读不到），只作提示，不自动处理。"""
    wanted = basename(str(model.get("name") or "")).casefold()
    items = []
    for candidate in index.get(wanted, [])[:limit]:
        path = Path(candidate["path"])
        items.append({
            "path": candidate["path"],
            "relative": candidate.get("rel", candidate["path"]),
            "size": candidate.get("size"),
            "valid": _model_payload_ok(path),
        })
    return items


async def _external_candidates_index(
    root: Path | None,
    wanted_names: set[str],
    category_hints: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return exact external matches immediately, while refreshing the complete cache in the background."""
    global EXTERNAL_INDEX_TASK
    if root is None:
        return {}
    if EXTERNAL_INDEX_ROOT == str(root):
        # 已有完整索引：直接返回。超过 120 秒在后台刷新一次，新下载进外部库的文件不用重启也能被发现。
        if (
            time.time() - EXTERNAL_INDEX_BUILT_AT > EXTERNAL_INDEX_MAX_AGE
            and (EXTERNAL_INDEX_TASK is None or EXTERNAL_INDEX_TASK.done())
        ):
            EXTERNAL_INDEX_TASK = asyncio.create_task(_refresh_external_index(root))
        return EXTERNAL_INDEX_CACHE
    exact_index = await asyncio.to_thread(_external_model_index_for_names, root, wanted_names, category_hints)
    if EXTERNAL_INDEX_TASK is None and EXTERNAL_INDEX_ROOT != str(root):
        EXTERNAL_INDEX_TASK = asyncio.create_task(_refresh_external_index(root))
    return exact_index


def _move_external_model(source_value: str, wanted_name: str, category: str, root: Path | None) -> dict[str, Any]:
    global EXTERNAL_INDEX_CACHE, EXTERNAL_INDEX_ROOT
    if root is None or not root.is_dir():
        raise web.HTTPBadRequest(text="External model folder is not configured")
    source = Path(source_value).expanduser().resolve()
    try:
        source.relative_to(root)
    except ValueError as error:
        raise web.HTTPBadRequest(text="Source file is outside the configured external model folder") from error
    if not source.is_file() or basename(wanted_name).casefold() != source.name.casefold():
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
    shutil.move(str(source), str(target))
    EXTERNAL_INDEX_CACHE = {}
    EXTERNAL_INDEX_ROOT = None
    _clear_filename_cache(category)
    return {
        "moved": True,
        "filename": target.name,
        "relative_name": relative_name.as_posix(),
        "category": category,
        "path": str(target),
        "size": size,
    }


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
        data={"pwd_id": share_id, "passcode": ""},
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
    """当前生效的模型库列表：用户配置优先，无配置文件时用内置默认库。"""
    global _QUARK_LIB_CACHE
    try:
        mtime = QUARK_LIBRARIES_CONFIG.stat().st_mtime
    except OSError:
        return [dict(item) for item in QUARK_MODEL_LIBRARIES]
    cached = _QUARK_LIB_CACHE
    if cached is not None and cached[0] == mtime:
        return [dict(item) for item in cached[1]]
    try:
        raw = json.loads(QUARK_LIBRARIES_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 文件读不出来不等于“用户清空了库”：退回默认值，别让下载能力整体失效
        return [dict(item) for item in QUARK_MODEL_LIBRARIES]
    items = raw.get("libraries") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return [dict(item) for item in QUARK_MODEL_LIBRARIES]
    libraries: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        normalized = _normalize_quark_library(item, index)
        if normalized and normalized["share_id"] not in seen:
            seen.add(normalized["share_id"])
            libraries.append(normalized)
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


def _quark_library_payload(libraries: list[dict[str, str]] | None = None) -> dict[str, Any]:
    current = libraries if libraries is not None else _quark_libraries()
    defaults = {str(item["share_id"]) for item in QUARK_MODEL_LIBRARIES}
    return {
        "libraries": [
            {**item, "custom": str(item["share_id"]) not in defaults} for item in current
        ],
        "defaults": [dict(item) for item in QUARK_MODEL_LIBRARIES],
        "max": 12,
    }


def _quark_index() -> QuarkLibraryIndex:
    """夸克模型库文件索引（进程内单例，落盘在 quark_library_index.json）。"""
    global _QUARK_INDEX
    if _QUARK_INDEX is None:
        _QUARK_INDEX = QuarkLibraryIndex(
            QUARK_INDEX_CONFIG,
            _quark_libraries(),
            user_agent=QUARK_USER_AGENT,
            cookie=_load_quark_cookie,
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
    """夸克模型库候选：完全同名 + 高置信相似文件，按库 1 → 库 2 排序。

    走持久化文件索引，单次查询毫秒级。旧的逐层遍历在库 1 找不到时要把两个库翻一遍，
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


def _memoized_filename_list(ttl: float = 2.0):
    """短时间内复用各模型目录列表（快速扫描 + 完整扫描相隔约 180ms，不必重复读盘）。"""
    cache: dict[str, list[str]] = {}
    state = {"deadline": time.perf_counter() + ttl}

    def get(category: str) -> list[str]:
        if time.perf_counter() > state["deadline"]:
            cache.clear()
            state["deadline"] = time.perf_counter() + ttl
        if category not in cache:
            cache[category] = folder_paths.get_filename_list(category)
        return cache[category]

    return get


@PromptServer.instance.routes.post("/findmodels/scan")
async def scan_models(request: web.Request) -> web.Response:
    started = time.perf_counter()
    _bind_request_user(request)
    _new_listing_generation()
    payload = _annotate_registered_widget_categories(await request.json())
    timings: dict[str, float] = {"annotate": round(time.perf_counter() - started, 3)}
    quick = bool(payload.get("quick"))
    if payload.get("fresh"):
        # 手动“重新扫描”：本地文件索引强制重读，刚下载完成的文件立即参与匹配
        _reset_local_scan_cache()
    registered_categories = getattr(folder_paths, "folder_names_and_paths", {})
    result = analyze(
        payload,
        _memoized_filename_list(),
        registered_categories.keys() if isinstance(registered_categories, dict) else (),
    )
    timings["analyze"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    external_root = _load_external_folder()
    external_index = await _external_candidates_index(
        external_root,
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
    local = await asyncio.to_thread(_match_local_models, payload, result["models"], local_roots)
    if local["ready"]:
        # 按引用名精确移出（不能用 basename：不同目录下同名但未确认的引用要留在列表里）
        ready_keys = {str(item.get("name") or "").replace("\\", "/").casefold() for item in local["ready"]}
        result["models"] = [
            model
            for model in result["models"]
            if str(model.get("name") or "").replace("\\", "/").casefold() not in ready_keys
        ]
        result["summary"] = {**result.get("summary", {}), "unresolved": len(result["models"])}
    if result["models"] and local_roots:
        # 同名文件存在于扫描目录的其他位置（该节点读不到）：只提示位置，不自动处理
        elsewhere_index = await asyncio.to_thread(_local_scan_index, local_roots)
        for model in result["models"]:
            hints = await asyncio.to_thread(_local_elsewhere, elsewhere_index, model)
            if hints:
                model["local_elsewhere"] = hints
    timings["local_match"] = round(time.perf_counter() - started - sum(timings.values()), 3)
    result["local_ready"] = local["ready"]
    result["local_relink"] = local["relink"]
    result["local_roots"] = [str(root) for root in local_roots]
    result["external_folder"] = str(external_root) if external_root else ""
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
    result["missing_node_candidates"] = {}
    result["quick"] = quick
    timings["total"] = round(time.perf_counter() - started, 3)
    result["timings"] = timings
    if timings["total"] > 5:
        print(f"[ComfyUI_FindModels] 扫描耗时 {timings['total']}s（阶段耗时 {timings}）", flush=True)
    return web.json_response(result)


@PromptServer.instance.routes.get("/findmodels/local-roots")
async def get_local_roots(request: web.Request) -> web.Response:
    return web.json_response({"roots": [str(path) for path in _load_local_scan_roots()]})


@PromptServer.instance.routes.post("/findmodels/local-roots")
async def set_local_roots(request: web.Request) -> web.Response:
    payload = await request.json()
    raw = payload.get("roots", [])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise web.HTTPBadRequest(text="roots 必须是目录列表")
    roots = await asyncio.to_thread(_save_local_scan_roots, [str(item) for item in raw])
    return web.json_response({"roots": [str(path) for path in roots], "saved": True})


@PromptServer.instance.routes.post("/findmodels/external-folder/select")
async def select_external_folder(request: web.Request) -> web.Response:
    try:
        path = await asyncio.to_thread(_choose_external_folder)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    if path is None:
        return web.json_response({"path": "", "cancelled": True})
    await asyncio.to_thread(_save_external_folder, path)
    return web.json_response({"path": str(path), "cancelled": False})


QUARK_COOKIE_PAGE = "https://pan.quark.cn/"


def _auth_payload(state: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """接口响应体：状态 + 分享库 + 获取 Cookie 的入口，永不含 Cookie 原文。"""
    body = dict(state)
    body["quark_login_url"] = QUARK_COOKIE_PAGE
    body["encryption_available"] = quark_auth_crypto.available_algorithm()
    body["libraries"] = _quark_library_payload()["libraries"]
    body.update(extra)  # 允许调用方覆盖 libraries（如“检测分享链接”的实测结果）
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
    """增删模型库链接。

    op=add：`url` 支持完整分享链接或裸 share_id，`name` 可省略（自动编号）；
    op=remove：按 `share_id` 删除；op=reset：恢复内置默认库。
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
        await asyncio.to_thread(_save_quark_libraries, remaining)
        message = "已删除该链接；索引已失效，下次查询会按当前列表重建。"
        if not remaining:
            message = "已删除全部链接：夸克模型库自动查源已停用，可随时点「恢复默认」加回来。"
        return web.json_response({"ok": True, "message": message, **_quark_library_payload()})

    if op == "reset":
        await asyncio.to_thread(_save_quark_libraries, [dict(item) for item in QUARK_MODEL_LIBRARIES])
        return web.json_response({"ok": True, "message": "已恢复内置默认模型库。", **_quark_library_payload()})

    return web.json_response({"ok": False, "message": f"不支持的操作：{op}", **_quark_library_payload(current)})


@PromptServer.instance.routes.post("/findmodels/quark-libraries/check")
async def check_quark_libraries(request: web.Request) -> web.Response:
    user_key = _bind_request_user(request)
    results = []
    libraries = _quark_libraries()
    default_ids = {str(item["share_id"]) for item in QUARK_MODEL_LIBRARIES}
    async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
        for library in libraries:
            token_data = await _quark_json(
                session,
                "POST",
                "/share/sharepage/token?pr=ucpro&fr=pc&uc_param_str=",
                share_id=library["share_id"],
                data={"pwd_id": library["share_id"], "passcode": ""},
            )
            results.append({
                "name": library["name"],
                "share_id": library["share_id"],
                "url": library["url"],
                "custom": str(library["share_id"]) not in default_ids,
                "reachable": bool(((token_data or {}).get("data") or {}).get("stoken")),
            })
    cookie = _load_quark_cookie(user_key)
    if cookie:
        # 顺手刷新一次登录态并回写，让“检测分享链接”和 Cookie 状态卡保持一致
        try:
            await _verify_and_store(user_key, cookie)
        except (OSError, quark_auth_crypto.AuthCryptoError):
            pass
    return web.json_response(_auth_payload(_quark_auth_state(user_key), libraries=results))


@PromptServer.instance.routes.post("/findmodels/external-move")
async def move_external_model(request: web.Request) -> web.Response:
    payload = await request.json()
    result = await asyncio.to_thread(
        _move_external_model,
        str(payload.get("source", "")),
        str(payload.get("name", "")),
        str(payload.get("category", "")),
        _load_external_folder(),
    )
    return web.json_response(result)


async def _official_node_map(session: aiohttp.ClientSession) -> dict[str, Any]:
    data = await _get_json(session, COMFY_MANAGER_NODE_MAP_URL)
    return data if isinstance(data, dict) else {}


@PromptServer.instance.routes.post("/findnodes/candidates")
async def find_node_candidates(request: web.Request) -> web.Response:
    payload = await request.json()
    node_type = str(payload.get("node_type", "")).strip()
    package_id = str(payload.get("package_id", "")).strip()
    if not node_type and not package_id:
        raise web.HTTPBadRequest(text="Missing node type or package id")
    async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
        node_map = await _official_node_map(session)
        candidates = github_fallback_candidates(package_id, node_type, node_map)
    search_term = package_id or node_type
    return web.json_response(
        {
            "node_type": node_type,
            "package_id": package_id,
            "candidates": candidates[:8],
            "github_search_url": f"https://github.com/search?q={quote(f'{search_term} ComfyUI')}&type=repositories",
        }
    )


@PromptServer.instance.routes.post("/findnodes/install")
async def install_node_plugin(request: web.Request) -> web.Response:
    payload = await request.json()
    node_type = str(payload.get("node_type", "")).strip()
    package_id = str(payload.get("package_id", "")).strip()
    plugin_id = str(payload.get("plugin_id", "")).strip()
    custom_url = str(payload.get("repo_url", "")).strip().rstrip("/")
    install_dependencies = bool(payload.get("install_dependencies", True))
    if (not node_type and not package_id) or (not plugin_id and not custom_url):
        raise web.HTTPBadRequest(text="Missing node type, package id, or plugin id")
    if custom_url:
        if not allowed_repo_url(custom_url):
            raise web.HTTPBadRequest(text="自定义地址必须是完整的 GitHub 仓库 HTTPS 链接")
        repo_id = "/".join(urlparse(custom_url).path.strip("/").split("/")[:2])
        candidate = {
            "id": repo_id,
            "title": repo_id,
            "repo_url": custom_url,
            "installable": True,
            "pip": [],
            "apt_dependency": [],
        }
    else:
        async with aiohttp.ClientSession(timeout=SOURCE_TIMEOUT, trust_env=True) as session:
            node_map = await _official_node_map(session)
            candidates = github_fallback_candidates(package_id, node_type, node_map)
        candidate = next((item for item in candidates if item["id"] == plugin_id), None)
    if not candidate:
        raise web.HTTPBadRequest(text="插件不在工作流 aux_id 或 ComfyUI-Manager 官方映射的可信结果中")
    try:
        result = await asyncio.to_thread(
            install_plugin, folder_paths, candidate, install_dependencies
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    return web.json_response(result)


SOURCE_PROVIDER_RANK = {"Hugging Face": 0, "Civitai": 1, "夸克模型库 1": 2, "夸克模型库 2": 3}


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
        SOURCE_PROVIDER_RANK.get(provider, 9),
    )


def _similarity_sort_key(candidate: dict[str, Any]) -> tuple:
    provider = str(candidate.get("provider") or "")
    return (-float(candidate.get("confidence") or 0), SOURCE_PROVIDER_RANK.get(provider, 9))


@PromptServer.instance.routes.post("/findmodels/sources")
async def find_sources(request: web.Request) -> web.Response:
    payload = await request.json()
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
        data={"pwd_id": share_id, "passcode": ""},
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
    """自动下载第一步：按持久化模型库索引找完全同名文件（库 1 → 库 2），刷新 token 后返回可下载的文件信息。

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
                status = _quark_index().status()
                age = status.get("age_seconds")
                age_text = f"{int(age) // 60} 分钟前" if isinstance(age, (int, float)) else "未知时间"
                raise web.HTTPNotFound(
                    text=(
                        f"夸克模型库 1/2 中均未找到文件名完全一致的模型，已停止自动下载"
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
    - 两库均无精确同名 → 任务 status=failed，error 给出真实原因；
    - 命中后走既有 job 管道（夸克客户端下载、魔数校验、大小比对）。
    接口本身不再等待查库结果（旧实现同步查库 1~2 分钟，超过前端 60 秒超时，表现为“自动下载未启动：Fetch timeout”）。
    """
    payload = await request.json()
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
        "message": "已开始在夸克模型库 1/2 中查找完全同名文件",
    })


@PromptServer.instance.routes.post("/findmodels/download/start")
async def start_download_model(request: web.Request) -> web.Response:
    user_key = _bind_request_user(request)
    payload = await request.json()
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
    job_id = str((await request.json()).get("job_id", "")).strip()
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
    job_id = str((await request.json()).get("job_id", "")).strip()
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
    job_id = str((await request.json()).get("job_id", "")).strip()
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
