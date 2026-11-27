"""夸克登录 Cookie 的静态加密存储。

设计目标
--------
1. **磁盘上不出现明文**：Cookie 及其附带信息整体序列化后加密，文件里只有
   ``version/scheme/nonce/ciphertext`` 等字段。
2. **密钥与机器/用户绑定**：随机 32 字节主密钥存 ``quark_auth/.key``，
   Windows 上用 DPAPI（当前用户作用域）包裹；被拷到别的账户或机器上解不开。
3. **无第三方依赖也能工作**：优先用 ``cryptography`` 的 AES-256-GCM；
   该库不可用时退回 HMAC-SHA256-CTR 流加密 + HMAC 认证（纯标准库）。
   两种方案都有完整性校验，密文被篡改会解密失败而不是返回半截明文。
4. **失败不静默**：密钥丢失、密文损坏、认证失败都抛 :class:`AuthCryptoError`，
   由调用方决定提示文案 —— 绝不返回空字符串冒充“未配置”。

文件格式（v2）::

    {
      "version": 2,
      "scheme": "aesgcm/dpapi/v1",     # 算法/密钥保护方式/格式版本
      "nonce": "<base64>",
      "ciphertext": "<base64>",
      "tag": "<base64>",               # 仅 HMAC-CTR 方案使用
      "updated_at": 1732670000.0
    }
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
from pathlib import Path
from typing import Any

try:  # 首选：经过广泛审计的 AES-GCM 实现
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM as _AESGCM
except Exception:  # pragma: no cover - 取决于运行环境
    _AESGCM = None

VERSION = 2
FORMAT_AAD = b"findmodels/quark-auth/v2"
NONCE_SIZE = 12
KEY_SIZE = 32
TAG_SIZE = 16
KEY_MAGIC_DPAPI = b"FMKEYDPA1"
KEY_MAGIC_RAW = b"FMKEYRAW1"
KEY_FILE_NAME = ".key"

# 同一路径只解一次密钥：下载创建任务时会反复读取登录态
_KEY_CACHE: dict[str, bytes] = {}
_KEY_SCHEME: dict[str, str] = {}
# 首次生成密钥必须串行：两个线程各生成一份会互相覆盖，导致刚写入的密文解不开
_KEY_LOCK = threading.Lock()


class AuthCryptoError(RuntimeError):
    """加解密失败（密钥缺失、密文被篡改、算法不可用）。"""


# --------------------------------------------------------------------------
# DPAPI：用当前 Windows 用户的凭据包裹小段密钥
# --------------------------------------------------------------------------
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_available() -> bool:
    return sys.platform.startswith("win")


def _blob_from_bytes(data: bytes) -> tuple[_DataBlob, Any]:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    return blob, buffer  # 返回 buffer 防止被 GC 回收


def _dpapi_call(func_name: str, data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = getattr(crypt32, func_name)
    func.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_DataBlob),
    ]
    func.restype = ctypes.c_bool
    blob_in, _keep = _blob_from_bytes(data)
    blob_out = _DataBlob()
    if not func(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_protect(data: bytes) -> bytes:
    return _dpapi_call("CryptProtectData", data)


def _dpapi_unprotect(data: bytes) -> bytes:
    return _dpapi_call("CryptUnprotectData", data)


# --------------------------------------------------------------------------
# 主密钥
# --------------------------------------------------------------------------
def _key_path(key_dir: Path) -> Path:
    return Path(key_dir) / KEY_FILE_NAME


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.chmod(temp, 0o600)
    except OSError:  # Windows 上 chmod 只影响只读位
        pass
    temp.replace(path)


def _wrap_key(master: bytes) -> tuple[bytes, str]:
    """返回（落盘字节, 密钥保护方式）。DPAPI 失败时退回明文密钥文件（仍 0600）。"""
    if _dpapi_available():
        try:
            return KEY_MAGIC_DPAPI + _dpapi_protect(master), "dpapi"
        except Exception:
            pass
    return KEY_MAGIC_RAW + master, "raw"


def _unwrap_key(blob: bytes) -> tuple[bytes, str]:
    if blob.startswith(KEY_MAGIC_DPAPI):
        if not _dpapi_available():
            raise AuthCryptoError("该密钥由 Windows DPAPI 保护，只能在原机器的同一账户下解密")
        try:
            master = _dpapi_unprotect(blob[len(KEY_MAGIC_DPAPI):])
        except OSError as error:
            raise AuthCryptoError(f"密钥解包失败（DPAPI）：{error}") from error
        scheme = "dpapi"
    elif blob.startswith(KEY_MAGIC_RAW):
        master = blob[len(KEY_MAGIC_RAW):]
        scheme = "raw"
    else:
        master = blob  # 兼容早期的裸密钥文件
        scheme = "raw"
    if len(master) != KEY_SIZE:
        raise AuthCryptoError("密钥长度异常，无法解密已保存的登录态")
    return master, scheme


def load_master_key(key_dir: Path) -> tuple[bytes, str]:
    """读取主密钥；不存在则生成。返回（密钥, 保护方式）。"""
    path = _key_path(key_dir)
    cache_key = str(path)
    with _KEY_LOCK:
        cached = _KEY_CACHE.get(cache_key)
        if cached is not None:
            return cached, _KEY_SCHEME.get(cache_key, "raw")
        if path.is_file():
            try:
                blob = path.read_bytes()
            except OSError as error:
                raise AuthCryptoError(f"读取密钥文件失败：{error}") from error
            master, scheme = _unwrap_key(blob)
            _KEY_CACHE[cache_key] = master
            _KEY_SCHEME[cache_key] = scheme
            return master, scheme
        master = secrets.token_bytes(KEY_SIZE)
        blob, scheme = _wrap_key(master)
        try:
            _write_private(path, blob)
        except OSError as error:
            raise AuthCryptoError(f"写入密钥文件失败：{error}") from error
        _KEY_CACHE[cache_key] = master
        _KEY_SCHEME[cache_key] = scheme
        return master, scheme


def reset_key_cache() -> None:
    """测试或密钥文件被替换后清缓存。"""
    _KEY_CACHE.clear()
    _KEY_SCHEME.clear()


# --------------------------------------------------------------------------
# 加解密
# --------------------------------------------------------------------------
def _derive(master: bytes, label: bytes) -> bytes:
    return hmac.new(master, label, hashlib.sha256).digest()


def _xor(left: bytes, right: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(left, right))


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    produced = 0
    counter = 0
    while produced < length:
        chunks.append(hmac.new(key, b"KS" + nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        produced += 32
        counter += 1
    return b"".join(chunks)[:length]


def _encrypt_stream(master: bytes, plaintext: bytes) -> tuple[bytes, bytes, bytes]:
    nonce = secrets.token_bytes(NONCE_SIZE)
    enc_key = _derive(master, b"findmodels/enc/v1")
    mac_key = _derive(master, b"findmodels/mac/v1")
    ciphertext = _xor(plaintext, _keystream(enc_key, nonce, len(plaintext)))
    tag = hmac.new(mac_key, b"TAG" + FORMAT_AAD + nonce + ciphertext, hashlib.sha256).digest()[:TAG_SIZE]
    return nonce, ciphertext, tag


def _decrypt_stream(master: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> bytes:
    enc_key = _derive(master, b"findmodels/enc/v1")
    mac_key = _derive(master, b"findmodels/mac/v1")
    expected = hmac.new(mac_key, b"TAG" + FORMAT_AAD + nonce + ciphertext, hashlib.sha256).digest()[:TAG_SIZE]
    if not hmac.compare_digest(expected, tag):
        raise AuthCryptoError("密文完整性校验失败（文件被修改或密钥不匹配）")
    return _xor(ciphertext, _keystream(enc_key, nonce, len(ciphertext)))


def available_algorithm() -> str:
    return "aesgcm" if _AESGCM is not None else "hmacctr"


def encrypt_payload(payload: dict[str, Any], key_dir: Path) -> dict[str, Any]:
    """把载荷加密成可落盘的字典（不含任何明文字段）。"""
    master, key_scheme = load_master_key(key_dir)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if _AESGCM is not None:
        nonce = secrets.token_bytes(NONCE_SIZE)
        ciphertext = _AESGCM(master).encrypt(nonce, plaintext, FORMAT_AAD)
        return {
            "version": VERSION,
            "scheme": f"aesgcm/{key_scheme}/v1",
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            "updated_at": payload.get("saved_at") or 0,
        }
    nonce, ciphertext, tag = _encrypt_stream(master, plaintext)
    return {
        "version": VERSION,
        "scheme": f"hmacctr/{key_scheme}/v1",
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
        "updated_at": payload.get("saved_at") or 0,
    }


def _b64(value: Any) -> bytes:
    try:
        return base64.b64decode(str(value or ""), validate=True)
    except (ValueError, TypeError) as error:
        raise AuthCryptoError("密文字段不是合法的 base64") from error


def decrypt_payload(blob: dict[str, Any], key_dir: Path) -> dict[str, Any]:
    """解密落盘字典，返回原始载荷。任何异常都抛 AuthCryptoError。"""
    scheme = str(blob.get("scheme") or "")
    algorithm = scheme.split("/", 1)[0]
    master, _key_scheme = load_master_key(key_dir)
    nonce = _b64(blob.get("nonce"))
    ciphertext = _b64(blob.get("ciphertext"))
    if algorithm == "aesgcm":
        if _AESGCM is None:
            raise AuthCryptoError("当前环境缺少 AES-GCM 支持，无法解密已保存的登录态")
        try:
            plaintext = _AESGCM(master).decrypt(nonce, ciphertext, FORMAT_AAD)
        except Exception as error:  # InvalidTag 等
            raise AuthCryptoError("密文完整性校验失败（文件被修改或密钥不匹配）") from error
    elif algorithm == "hmacctr":
        plaintext = _decrypt_stream(master, nonce, ciphertext, _b64(blob.get("tag")))
    else:
        raise AuthCryptoError(f"不支持的加密方案：{scheme or '未知'}")
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise AuthCryptoError("解密后的内容不是合法 JSON") from error
    if not isinstance(payload, dict):
        raise AuthCryptoError("解密后的内容结构异常")
    return payload


def is_encrypted(blob: Any) -> bool:
    return isinstance(blob, dict) and int(_as_int(blob.get("version"))) >= VERSION and "scheme" in blob


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def describe_scheme(scheme: str) -> str:
    """给界面用的人话描述，例如「AES-256-GCM · Windows DPAPI 保护密钥」。"""
    parts = str(scheme or "").split("/")
    algorithm = parts[0] if parts else ""
    key_scheme = parts[1] if len(parts) > 1 else ""
    alg_text = {
        "aesgcm": "AES-256-GCM",
        "hmacctr": "HMAC-SHA256-CTR",
    }.get(algorithm, algorithm or "未知算法")
    key_text = {
        "dpapi": "Windows DPAPI 保护密钥",
        "raw": "本地密钥文件（权限 600）",
    }.get(key_scheme, "")
    return f"{alg_text} · {key_text}" if key_text else alg_text
