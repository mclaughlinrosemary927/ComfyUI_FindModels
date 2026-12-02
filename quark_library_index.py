"""夸克模型库文件索引（quark_library_index）。

作用：把“每找一个模型都要逐层遍历分享目录”改成一次 O(1) 查表。

旧流程的问题：第一个库找不到同名文件时要把所有库的全部目录逐个翻一遍，
单次要 1~2 分钟，超过 ComfyUI 前端 60 秒的请求超时，前端只看到 ``Fetch timeout``，
而实际上下载根本没有启动。

新流程：

1. 首次使用（或索引过期）时，把配置里全部模型库的目录分页读一遍，建立
   ``{文件名(小写): [文件信息]}`` 索引，并落盘到 ``quark_library_index.json``。
2. 之后按文件名直接命中，ComfyUI 重启后索引仍然可用。
3. 真正下载前只回读文件所在的那一个目录，刷新 ``fid_token`` / ``stoken``，
   保证转存使用的 token 始终是最新的。

本模块只依赖 aiohttp，不依赖 ComfyUI，可单独运行测试。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from typing import Any, Callable

import aiohttp

INDEX_VERSION = 1
PAGE_SIZE = 200
MAX_PAGES_PER_DIR = 100
MAX_DIRECTORIES = 5000
LIST_CONCURRENCY = 6
FRESH_SECONDS = 6 * 3600
MISS_REFRESH_SECONDS = 10 * 60
FAILED_RETRY_SECONDS = 60
TOKEN_TTL_SECONDS = 10 * 60
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=40, connect=15, sock_read=30)
DEFAULT_API_BASE = "https://drive-pc.quark.cn/1/clouddrive"
DEFAULT_EXTENSIONS = (".bin", ".ckpt", ".gguf", ".onnx", ".pt", ".pt2", ".pth", ".pkl", ".safetensors", ".sft")


class LibraryIndexError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def default_stem(value: str) -> str:
    stem = PurePosixPath(str(value).replace("\\", "/")).stem.lower()
    tokens = re.split(r"[^a-z0-9]+", stem)
    ignored = re.compile(r"^(fp8|fp16|fp32|bf16|pruned|ema|final|v\d+)$")
    return "".join(token for token in tokens if token and not ignored.match(token))


def _reason(error: BaseException) -> str:
    if isinstance(error, LibraryIndexError):
        return error.message
    return f"{type(error).__name__}: {error}"


class QuarkLibraryIndex:
    """夸克分享模型库的文件名索引（异步）。

    ``lookup`` 返回完全同名文件；``similar`` 返回高置信相似文件；
    ``resolve`` 在下载前刷新单个文件 fid_token / stoken。
    """

    def __init__(
        self,
        cache_path: Path,
        libraries: list[dict[str, str]],
        *,
        user_agent: str,
        cookie: Callable[[], str],
        passcode: Callable[[str], str] | None = None,
        api_base: str = DEFAULT_API_BASE,
        extensions: tuple[str, ...] = DEFAULT_EXTENSIONS,
        stem_func: Callable[[str], str] | None = None,
    ) -> None:
        self._cache_path = Path(cache_path)
        self._libraries = [dict(library) for library in libraries if library.get("share_id")]
        self._library_by_id = {str(library["share_id"]): library for library in self._libraries}
        self._user_agent = user_agent
        self._cookie = cookie
        # 提取码：带码分享必须带码取 token，否则整库读不出目录
        self._passcode = passcode or (lambda _share_id: "")
        self._api_base = api_base.rstrip("/")
        self._extensions = tuple(extension.lower() for extension in extensions)
        self._stem = stem_func or default_stem
        self._data: dict[str, Any] | None = None
        self._loaded = False
        self._building: asyncio.Task[Any] | None = None
        self._last_failure: tuple[float, str, str] | None = None
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}

    # ── 对外接口 ────────────────────────────────────────────────────────────

    async def lookup(self, filename: str) -> list[dict[str, Any]]:
        """完全同名的文件（忽略大小写），按配置里的库顺序排序；找不到返回 []。"""
        key = _file_key(filename)
        if not key:
            return []
        data = await self.ensure()
        hits = self._hits(key, data)
        age = time.time() - float(data.get("built_at") or 0)
        if hits:
            if age > FRESH_SECONDS:
                self._refresh_in_background()
            return hits
        incomplete_for_a_while = not data.get("complete") and age > FAILED_RETRY_SECONDS
        if incomplete_for_a_while or age > MISS_REFRESH_SECONDS:
            data = await self.ensure(force=True)
            hits = self._hits(key, data)
        self._raise_if_unreadable(data)
        return hits

    async def similar(self, name: str, threshold: float = 0.62, limit: int = 40) -> list[dict[str, Any]]:
        """高置信相似文件（非完全同名），按相似度降序。"""
        key = _file_key(name)
        wanted = self._stem(PurePosixPath(str(name).replace("\\", "/")).name)
        if not key or not wanted:
            return []
        data = await self.ensure()
        ranked = []
        for candidate_key, entries in data["files"].items():
            if candidate_key == key:
                continue
            entries = [entry for entry in entries if str(entry.get("share_id")) in self._library_by_id]
            if not entries:
                continue
            stem = self._stem(entries[0]["file_name"])
            if abs(len(stem) - len(wanted)) > max(4, len(wanted) // 2):
                continue
            ratio = SequenceMatcher(None, wanted, stem).ratio()
            if ratio >= threshold:
                ranked.append((round(ratio, 3), self._library_order(entries[0]["share_id"]), entries[0]))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [{**self._decorate(entry, data), "confidence": ratio} for ratio, _, entry in ranked[:limit]]

    async def resolve(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """回读文件所在目录，刷新 fid_token / stoken；文件已不存在返回 None（索引过期）。"""
        share_id = str(entry.get("share_id") or "")
        dir_fid = str(entry.get("dir_fid") or "0")
        try:
            async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, trust_env=True) as session:
                stoken = await self._share_token(session, share_id)
                items = await self._list_directory(session, share_id, stoken, dir_fid)
        except LibraryIndexError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as error:
            raise LibraryIndexError("network", f"连接夸克网盘失败: {_reason(error)}") from error
        wanted_fid = str(entry.get("fid") or "")
        wanted_key = _file_key(str(entry.get("file_name") or ""))
        for item in items:
            if item["dir"]:
                continue
            if str(item["fid"]) == wanted_fid or _file_key(item["file_name"]) == wanted_key:
                refreshed = self._decorate(dict(entry), {})
                refreshed.update(
                    fid=str(item["fid"]),
                    fid_token=item["fid_token"],
                    size=int(item["size"] or entry.get("size") or 0),
                    dir_fid=dir_fid,
                    stoken=stoken,
                )
                return refreshed
        return None

    async def refresh(self) -> dict[str, Any]:
        """强制重建索引（设置页“重建索引”按钮）。"""
        return await self.ensure(force=True)

    async def ensure(self, *, force: bool = False) -> dict[str, Any]:
        """返回可用索引；没有索引或 force=True 时重建。并发的调用方共享同一次重建。"""
        data = self._current()
        if data is not None and not force:
            return data
        if self._building is not None and not self._building.done():
            return await asyncio.shield(self._building)
        if self._last_failure and time.time() - self._last_failure[0] < FAILED_RETRY_SECONDS:
            _, code, message = self._last_failure
            raise LibraryIndexError(code, message)
        self._building = asyncio.create_task(self._build())
        self._building.add_done_callback(_consume_task_result)
        return await asyncio.shield(self._building)

    def _refresh_in_background(self) -> None:
        """索引命中但已过期：后台刷新，不阻塞当前查询。"""
        if self._building is not None and not self._building.done():
            return
        if self._last_failure and time.time() - self._last_failure[0] < FAILED_RETRY_SECONDS:
            return
        self._building = asyncio.create_task(self._build())
        self._building.add_done_callback(_consume_task_result)

    def invalidate(self) -> None:
        """标记索引不可信（例如下载前发现文件已不存在），下次查询会重建。"""
        self._data = None
        self._loaded = True

    def status(self) -> dict[str, Any]:
        data = self._current()
        built_at = float((data or {}).get("built_at") or 0)
        return {
            "available": bool(data and data.get("files")),
            "files": len((data or {}).get("files") or {}),
            "directories": (data or {}).get("dirs", 0),
            "built_at": built_at,
            "age_seconds": round(time.time() - built_at) if built_at else None,
            "complete": bool((data or {}).get("complete")),
            "build_seconds": (data or {}).get("seconds"),
            "building": bool(self._building and not self._building.done()),
            "libraries": (data or {}).get("libraries", {}),
            "failed": ((data or {}).get("failed") or [])[:5],
            "error": self._last_failure[2] if self._last_failure else "",
        }

    # ── 索引构建 ────────────────────────────────────────────────────────────

    async def _build(self) -> dict[str, Any]:
        started = time.time()
        data: dict[str, Any] = {
            "version": INDEX_VERSION,
            "built_at": 0.0,
            "complete": True,
            "files": {},
            "libraries": {},
            # 记录本次建索引时的库集合：用户增删库后磁盘索引立即作废，按需重建
            "share_ids": [str(library.get("share_id") or "") for library in self._libraries],
            "dirs": 0,
            "failed": [],
            "seconds": 0.0,
        }
        try:
            async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT, trust_env=True) as session:
                for library in self._libraries:
                    await self._index_library(session, library, data)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 转成带错误码的可定位错误
            self._last_failure = (time.time(), "build_failed", _reason(error))
            raise LibraryIndexError("build_failed", f"夸克模型库索引建立失败: {_reason(error)}") from error
        data["built_at"] = time.time()
        data["seconds"] = round(time.time() - started, 1)
        self._data = data
        self._loaded = True
        self._last_failure = None
        self._write_disk(data)
        return data

    async def _index_library(self, session: aiohttp.ClientSession, library: dict[str, Any], data: dict[str, Any]) -> None:
        share_id = str(library.get("share_id") or "")
        try:
            stoken = await self._share_token(session, share_id)
        except LibraryIndexError as error:
            data["complete"] = False
            data["failed"].append({"library": library.get("name", share_id), "reason": error.message})
            return
        pending = {"0"}
        queued = {"0"}
        listed = 0
        while pending:
            batch = sorted(pending)[:LIST_CONCURRENCY]
            pending.difference_update(batch)
            results = await asyncio.gather(
                *(self._list_directory(session, share_id, stoken, fid) for fid in batch),
                return_exceptions=True,
            )
            for fid, result in zip(batch, results):
                if isinstance(result, BaseException):
                    data["complete"] = False
                    if len(data["failed"]) < 50:
                        data["failed"].append({"library": library.get("name", share_id), "dir": fid, "reason": _reason(result)})
                    continue
                listed += 1
                for item in result:
                    if item["dir"]:
                        if item["fid"] not in queued and len(queued) < MAX_DIRECTORIES:
                            queued.add(item["fid"])
                            pending.add(item["fid"])
                        continue
                    if PurePosixPath(item["file_name"]).suffix.lower() not in self._extensions:
                        continue
                    entry = {
                        "file_name": item["file_name"],
                        "fid": item["fid"],
                        "fid_token": item["fid_token"],
                        "size": item["size"],
                        "dir_fid": fid,
                        "share_id": share_id,
                    }
                    data["files"].setdefault(_file_key(item["file_name"]), []).append(entry)
        data["libraries"][share_id] = {
            "name": library.get("name", ""),
            "url": library.get("url", ""),
            "directories": listed,
        }
        data["dirs"] += listed

    # ── 夸克接口 ────────────────────────────────────────────────────────────

    def _headers(self, share_id: str) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "Origin": "https://pan.quark.cn",
            "Referer": f"https://pan.quark.cn/s/{share_id}",
            "User-Agent": self._user_agent,
        }
        cookie = self._cookie() if self._cookie else ""
        if cookie:
            headers["Cookie"] = cookie
        return headers

    async def _request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        share_id: str,
        *,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] | None = None
        for attempt in range(3):
            async with session.request(method, f"{self._api_base}{path}", json=data, params=params, headers=self._headers(share_id)) as response:
                try:
                    payload = await response.json(content_type=None)
                except (ValueError, json.JSONDecodeError):
                    if response.status == 429 or attempt < 2:
                        await asyncio.sleep(2 ** (attempt + 1))
                        continue
                    raise LibraryIndexError("bad_response", f"夸克接口返回 HTTP {response.status}（非 JSON）")
            if not isinstance(payload, dict):
                raise LibraryIndexError("bad_response", "夸克接口返回格式异常")
            message = str(payload.get("message") or "")
            throttled = response.status == 429 or str(payload.get("code")) == "429" or "频繁" in message
            if throttled:
                await asyncio.sleep(2 ** (attempt + 1))
                continue
            return payload
        return payload or {}

    async def _share_token(self, session: aiohttp.ClientSession, share_id: str) -> str:
        # 缓存键带上提取码：换了码之后必须重新取 token，否则会拿着旧 stoken 一直失败
        passcode = str(self._passcode(share_id) or "")
        cache_key = (share_id, passcode)
        cached = self._tokens.get(cache_key)
        if cached and time.time() - cached[1] < TOKEN_TTL_SECONDS:
            return cached[0]
        if not share_id:
            raise LibraryIndexError("share_missing", "未配置分享 ID")
        payload = await self._request(
            session,
            "POST",
            "/share/sharepage/token",
            share_id,
            data={"pwd_id": share_id, "passcode": passcode},
        )
        stoken = str((payload.get("data") or {}).get("stoken") or "")
        if not stoken:
            raise LibraryIndexError(
                "share_token_failed",
                f"分享令牌获取失败 code={payload.get('code')} {payload.get('message', '')}".strip(),
            )
        self._tokens[cache_key] = (stoken, time.time())
        return stoken

    async def _list_directory(self, session: aiohttp.ClientSession, share_id: str, stoken: str, dir_fid: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES_PER_DIR + 1):
            payload = await self._request(
                session,
                "GET",
                "/share/sharepage/detail",
                share_id,
                params={
                    "pwd_id": share_id,
                    "stoken": stoken,
                    "pdir_fid": dir_fid,
                    "force": "0",
                    "_page": page,
                    "_size": PAGE_SIZE,
                    "_sort": "file_type:asc,file_name:asc",
                },
            )
            code = payload.get("code")
            if code not in (0, "0", None):
                raise LibraryIndexError(
                    f"detail_{code}",
                    f"分享目录读取失败 code={code} {payload.get('message', '')}".strip(),
                )
            batch = (payload.get("data") or {}).get("list") or []
            for item in batch:
                if not isinstance(item, dict) or not item.get("fid"):
                    continue
                items.append(
                    {
                        "fid": str(item["fid"]),
                        "file_name": str(item.get("file_name") or ""),
                        "dir": bool(item.get("dir")),
                        "size": int(item.get("size") or 0),
                        "fid_token": str(item.get("share_fid_token") or item.get("fid_token") or ""),
                    }
                )
            if len(batch) < PAGE_SIZE:
                break
        return items

    # ── 内部工具 ────────────────────────────────────────────────────────────

    def _library_order(self, share_id: str) -> int:
        for order, library in enumerate(self._libraries):
            if str(library.get("share_id")) == str(share_id):
                return order
        return len(self._libraries)

    def _decorate(self, entry: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        library = self._library_by_id.get(str(entry.get("share_id")), {})
        return {**entry, "provider": library.get("name", ""), "url": library.get("url", "")}

    def _hits(self, key: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        # 只认当前配置里的库：删掉的库即便还留在索引里也不能再被选中下载
        entries = [
            entry
            for entry in data["files"].get(key, [])
            if str(entry.get("share_id")) in self._library_by_id
        ]
        entries.sort(key=lambda entry: self._library_order(str(entry.get("share_id"))))
        return [self._decorate(entry, data) for entry in entries]

    @staticmethod
    def _raise_if_unreadable(data: dict[str, Any]) -> None:
        if data.get("complete") or data.get("dirs"):
            return
        reason = (data.get("failed") or [{}])[0].get("reason", "未知原因")
        raise LibraryIndexError("unreadable", f"夸克模型库目录读取失败: {reason}")

    def _current(self) -> dict[str, Any] | None:
        """内存中的索引；首次使用时从磁盘加载（ComfyUI 重启后不用重建）。"""
        if not self._loaded:
            self._read_disk()
        return self._data

    def _read_disk(self) -> dict[str, Any] | None:
        self._loaded = True
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict) or data.get("version") != INDEX_VERSION or not isinstance(data.get("files"), dict):
            return None
        configured = {str(library.get("share_id") or "") for library in self._libraries}
        if set(data.get("share_ids") or []) != configured:
            # 用户增删过模型库（或索引来自旧版本、没记录库集合）：不能复用这份索引
            return None
        self._data = data
        return data

    def _write_disk(self, data: dict[str, Any]) -> None:
        temp = self._cache_path.with_suffix(".json.tmp")
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            temp.replace(self._cache_path)
        except OSError:
            # 索引落盘失败不影响使用：内存索引仍然有效，下次启动再重建
            try:
                temp.unlink()
            except OSError:
                pass


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """后台重建失败时取走异常，避免 asyncio 报 “Task exception was never retrieved”。"""
    if not task.cancelled():
        task.exception()


def _file_key(value: str) -> str:
    return PurePosixPath(str(value or "").replace("\\", "/")).name.casefold()
