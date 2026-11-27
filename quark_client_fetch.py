#!/usr/bin/env python3
"""夸克网盘客户端下载引擎（quark_client_fetch）。

所有夸克模型库下载统一经由官方夸克 PC 客户端完成：
  分享解析 → 转存到自己网盘 → CDP 注入客户端下载任务（createNormalTasks）
  → 轮询客户端任务状态 + 本地文件增长 → 大小校验。

不使用浏览器下载 / 普通 HTTP 直链下载 / 第三方下载器。

输入（CLI 或函数调用均支持）:
  --names "文件名|分类"      与插件 auto-fetch 相同语义
  --root                     模型根目录（默认 E:\\Project\\AIGC\\ComfyUI\\models）
  --save-dir                 显式覆盖落盘目录
  --drive-folder             网盘转存目录名（默认 ComfyUI模型转存）
  --cdp-port                 客户端调试端口（默认 9224）
  --timeout                  单文件下载超时秒（默认 7200）
  --delete-cloud             成功后删除网盘转存副本（默认保留）
  --dry-run                  只做预检与查库，不转存不下载
  --restart-client           先请夸克客户端自行退出并带调试端口重启（不强杀）
  --json                     以 JSON 输出结果（供插件/上层调用解析）

退出状态: 0 成功；2 已存在跳过；3 查库未命中；4 客户端不可用；5 转存失败；6 下载失败；7 校验失败。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import aiohttp

DEFAULT_ROOT = r"E:\Project\AIGC\ComfyUI\models"
PLUGIN_DIR = Path(__file__).resolve().parent
QUARK_EXE = Path(r"C:\Program Files\Quark\quark.exe")
LOCAL_API = "http://127.0.0.1:9128"
DRIVE_API = "https://drive-pc.quark.cn/1/clouddrive"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 quark/7.5.2"
CDP_PORT_DEFAULT = 9224
# 插件进程内调用时由 find_models 注入：已验证的客户端 UA 与模型库配置（引擎不再反向 import 插件模块）
QUARK_USER_AGENT_OVERRIDE = ""
LIBRARIES_OVERRIDE: list[dict] = []

EXIT_OK, EXIT_EXISTS, EXIT_NOT_FOUND, EXIT_CLIENT, EXIT_SAVE, EXIT_DOWNLOAD, EXIT_VERIFY = 0, 2, 3, 4, 5, 6, 7


class ClientError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _num(value, default: int = 0) -> int:
    """客户端 store 的数值字段在不同版本里可能是数字或数字字符串，统一安全转换。"""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


# ── 环境预检 ──────────────────────────────────────────────────────────────

def http_get_json(url: str, timeout: float = 5) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def desktop_info() -> dict | None:
    """客户端本地 API 预检；未运行返回 None。"""
    try:
        return http_get_json(f"{LOCAL_API}/desktop_info")
    except Exception:
        return None


def cdp_ready(port: int) -> bool:
    try:
        http_get_json(f"http://127.0.0.1:{port}/json/version", timeout=3)
        return True
    except Exception:
        return False


def quark_pids() -> set[int]:
    """当前运行中的夸克客户端进程 PID（为空表示客户端未运行）。"""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq quark.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15, errors="replace",
        )
    except Exception:
        return set()
    pids: set[int] = set()
    for line in out.stdout.splitlines():
        parts = [part.strip('" ') for part in line.split('","')]
        if len(parts) >= 2 and parts[0].lower() == "quark.exe" and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def _wait_client_exit(pids: set[int], seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not (pids & quark_pids()):
            return True
        time.sleep(1)
    return not (pids & quark_pids())


def _client_windows(pids: set[int]) -> list[int]:
    """夸克客户端进程自己的全部顶层窗口句柄（含隐藏窗口）。"""
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        user32.EnumWindows.argtypes = [callback_type, wt.LPARAM]
        user32.EnumWindows.restype = wt.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        hwnds: list[int] = []

        @callback_type
        def collect(hwnd, _lparam):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids:
                hwnds.append(hwnd)
            return True

        user32.EnumWindows(collect, 0)
        return hwnds
    except Exception as error:
        log(f"枚举夸克客户端窗口时出错: {error}")
        return []


def _post_to_windows(hwnds: list[int], message: int, wparam: int, lparam: int) -> None:
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for hwnd in hwnds:
            user32.PostMessageW(hwnd, message, wparam, lparam)
    except Exception as error:
        log(f"向夸克客户端窗口发送消息时出错: {error}")


def _client_windows(pids: set[int]) -> list[int]:
    """夸克客户端进程自己的全部顶层窗口句柄（含隐藏窗口）。"""
    try:
        import ctypes
        import ctypes.wintypes as wt

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        user32.EnumWindows.argtypes = [callback_type, wt.LPARAM]
        user32.EnumWindows.restype = wt.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        hwnds: list[int] = []

        @callback_type
        def collect(hwnd, _lparam):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids:
                hwnds.append(hwnd)
            return True

        user32.EnumWindows(collect, 0)
        return hwnds
    except Exception as error:
        log(f"枚举夸克客户端窗口时出错: {error}")
        return []


def _post_to_windows(hwnds: list[int], message: int, wparam: int, lparam: int) -> None:
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        for hwnd in hwnds:
            user32.PostMessageW(hwnd, message, wparam, lparam)
    except Exception as error:
        log(f"向夸克客户端窗口发送消息时出错: {error}")


def close_client_gracefully(timeout: float = 12.0) -> bool:
    """请求夸克客户端自行退出，绝不强杀（保护网盘数据与登录态）。返回是否已全部退出。

    只发 WM_CLOSE（与用户点关闭按钮相同）：客户端若设置为“关闭后退出”，会走它自己的
    “退出前清理 → app.quit()”流程；默认设置下它只隐藏到托盘，此时返回 False，
    由调用方给出真实步骤（托盘菜单“退出”）。不做任何强制结束。
    """
    pids = quark_pids()
    if not pids:
        return True
    _post_to_windows(_client_windows(pids), 0x0010, 0, 0)  # WM_CLOSE
    return _wait_client_exit(pids, timeout)


def _launch_client(cdp_port: int, timeout: float = 60.0) -> dict | None:
    """启动客户端（带调试端口），等到本地接口与调试端口都可用；超时返回 None。"""
    if not QUARK_EXE.exists():
        raise ClientError("client_not_installed", f"未找到夸克客户端: {QUARK_EXE}")
    subprocess.Popen(
        [str(QUARK_EXE), f"--remote-debugging-port={cdp_port}"],
        cwd=str(QUARK_EXE.parent),
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
    )
    deadline = time.time() + timeout
    info = None
    while time.time() < deadline:
        info = desktop_info()
        if info and cdp_ready(cdp_port):
            return info
        time.sleep(1.5)
    return None


CLIENT_RESTART_HINT = (
    "夸克客户端正在运行，但不是以可下载的方式启动的（未开启调试端口），无法向它下达下载任务。"
    "处理方法：在系统托盘右键夸克图标 → 退出（点窗口的 × 只是最小化到托盘，不算退出），"
    "然后回到“下载任务”点“重试”，插件会自动重新启动夸克并开始下载，账号登录状态不受影响。"
)


def ensure_client(cdp_port: int) -> dict:
    """确保客户端运行且 CDP 可用。未运行时自动启动；已在运行但没有调试端口时不会擅自关闭（见 restart_client_with_cdp）。"""
    info = desktop_info()
    reason = None
    if info is None:
        reason = "客户端未运行，已自动启动"
        info = _launch_client(cdp_port)
        if info is None:
            raise ClientError("client_start_timeout", "夸克客户端 60 秒内未能启动到可用状态（本地接口或调试端口未就绪）")
    elif not cdp_ready(cdp_port):
        raise ClientError("client_restart_required", CLIENT_RESTART_HINT)
    data = (info or {}).get("data") or {}
    if not data.get("isLogin"):
        raise ClientError("client_not_login", "夸克客户端已运行但未登录，请先在客户端登录网盘账号")
    return {
        "version": data.get("quarkVersion"),
        "bridge": data.get("version"),
        "reason": reason,
    }


def restart_client_with_cdp(cdp_port: int = CDP_PORT_DEFAULT) -> dict:
    """用户明确点击后调用：客户端未运行时直接带调试端口启动；正在运行时先请求它自行退出。

    客户端默认“关闭后驻留托盘”，收到关闭请求只会隐藏窗口，这时如实报告并给出托盘退出的步骤，绝不强杀。
    用户从托盘退出后再点一次本按钮，就会以可下载的方式启动。
    """
    if desktop_info() is not None or quark_pids():
        if not close_client_gracefully():
            raise ClientError("client_restart_required", CLIENT_RESTART_HINT)
    info = _launch_client(cdp_port)
    if info is None:
        raise ClientError("client_start_timeout", "夸克客户端重启后 60 秒内未能进入可用状态（本地接口或调试端口未就绪）")
    data = (info or {}).get("data") or {}
    return {
        "version": data.get("quarkVersion"),
        "bridge": data.get("version"),
        "reason": "已重启夸克客户端并开启下载任务注入",
        "cdp_port": cdp_port,
    }


# ── CDP 桥 ────────────────────────────────────────────────────────────────

def cdp_main_page_ws(port: int) -> str:
    targets = http_get_json(f"http://127.0.0.1:{port}/json/list", timeout=5)
    for target in targets:
        if target.get("type") == "page" and "index.html?name=main" in target.get("url", ""):
            return target["webSocketDebuggerUrl"]
    raise ClientError("client_page_missing", "未找到夸克客户端主网盘页面（客户端可能未完成初始化）")


async def _cdp_eval_async(ws_url: str, expression: str, timeout: float) -> dict:
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(ws_url, timeout=timeout) as ws:
            await ws.send_json({"id": 1, "method": "Runtime.enable"})
            await ws.send_json({
                "id": 2,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True, "awaitPromise": True, "userGesture": True},
            })

            async def read():
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    data = json.loads(msg.data)
                    if data.get("id") == 2:
                        return data

            return await asyncio.wait_for(read(), timeout=timeout)


def cdp_eval(port: int, expression: str, timeout: float = 15) -> str:
    ws_url = cdp_main_page_ws(port)
    result = asyncio.run(_cdp_eval_async(ws_url, expression, timeout))
    r = ((result.get("result") or {}).get("result") or {})
    if r.get("type") == "string":
        return str(r.get("value", ""))
    if "exceptionDetails" in (result.get("result") or {}):
        raise ClientError("client_eval_error", f"客户端页面脚本执行异常: {result['result']['exceptionDetails'].get('exception', {}).get('description', '')[:300]}")
    return json.dumps(r, ensure_ascii=False)


# ── 夸克 OpenAPI（转存用） ────────────────────────────────────────────────

def _auth_crypto():
    """拿到加解密模块：包内相对导入优先，独立 CLI 运行时退回同目录导入。"""
    try:
        from . import quark_auth_crypto as crypto  # type: ignore[import-not-found]
        return crypto
    except ImportError:
        try:
            import quark_auth_crypto as crypto  # noqa: PLC0415
            return crypto
        except ImportError:
            return None


def _cookie_from_encrypted_store() -> str:
    """从 ``quark_auth/`` 加密记录读登录态：本机默认身份优先，其次唯一用户记录。"""
    crypto = _auth_crypto()
    if crypto is None:
        return ""
    auth_dir = PLUGIN_DIR / "quark_auth"
    if not auth_dir.is_dir():
        return ""
    candidates = [auth_dir / "local.json"]
    try:
        candidates.extend(sorted(auth_dir.glob("u_*.json")))
    except OSError:
        pass
    for path in candidates:
        try:
            if not path.is_file():
                continue
            blob = json.loads(path.read_text(encoding="utf-8"))
            payload = crypto.decrypt_payload(blob, auth_dir)
        except Exception:
            # 单个记录损坏/解密失败不应影响其他记录，也不能把空串当成“已配置”
            continue
        value = str(payload.get("cookie") or "").strip()
        if value:
            return value
    return ""


def load_cookie() -> str:
    """读取登录态：加密存储优先，兼容尚未迁移的旧明文 ``quark_auth.json``。"""
    cookie = _cookie_from_encrypted_store()
    if cookie:
        return cookie
    try:
        data = json.loads((PLUGIN_DIR / "quark_auth.json").read_text(encoding="utf-8"))
        return str(data.get("cookie", "")).strip()
    except Exception:
        return ""


def plugin_user_agent() -> str:
    """优先复用插件已验证的客户端 UA；独立命令行运行时用内置 UA。"""
    return QUARK_USER_AGENT_OVERRIDE or UA


def api_headers(cookie: str, referer: str = "https://pan.quark.cn/") -> dict:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://pan.quark.cn",
        "Referer": referer,
        "User-Agent": plugin_user_agent(),
        "Cookie": cookie,
    }


def drive_api(method: str, path: str, cookie: str, body: dict | None = None, params: dict | None = None, timeout: float = 30) -> dict:
    query = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
    query.update(params or {})
    url = f"{DRIVE_API}{path}?{urllib.parse.urlencode(query)}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=api_headers(cookie), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def share_token(cookie: str, pwd_id: str, passcode: str = "") -> dict:
    resp = drive_api("POST", "/share/sharepage/token", cookie, body={"pwd_id": pwd_id, "passcode": passcode})
    if resp.get("code") != 0:
        raise ClientError("share_token_failed", f"分享令牌获取失败 code={resp.get('code')}: {resp.get('message')}")
    return resp.get("data") or {}


def share_file_list(cookie: str, pwd_id: str, stoken: str, pdir_fid: str = "0", size: int = 200) -> list[dict]:
    params = {
        "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir_fid,
        "force": "0", "_page": "1", "_size": str(size),
        "_sort": "file_type:asc,updated_at:desc",
    }
    resp = drive_api("GET", "/share/sharepage/detail", cookie, params=params)
    if resp.get("code") != 0:
        raise ClientError("share_detail_failed", f"分享目录读取失败 code={resp.get('code')}: {resp.get('message')}")
    return (resp.get("data") or {}).get("list") or []


def ensure_drive_folder(cookie: str, folder_name: str) -> str:
    """返回网盘转存目录 fid（不存在则创建）。"""
    resp = drive_api("GET", "/file/sort", cookie, params={"pdir_fid": "0", "_page": "1", "_size": "100", "_fetch_total": "1", "_sort": "file_type:asc,updated_at:desc"})
    for item in (resp.get("data") or {}).get("list") or []:
        if item.get("file_name") == folder_name and item.get("dir"):
            return str(item.get("fid"))
    created = drive_api("POST", "/file", cookie, body={"pdir_fid": "0", "file_name": folder_name, "dir_path": "", "dir_init_lock": False})
    if created.get("code") != 0:
        raise ClientError("mkdir_failed", f"创建网盘目录失败 code={created.get('code')}: {created.get('message')}")
    fid = ((created.get("data") or {}).get("fid"))
    if not fid:
        raise ClientError("mkdir_failed", "创建网盘目录成功但未返回 fid")
    return str(fid)


def save_share_file(cookie: str, hit: dict, to_folder_fid: str) -> dict:
    """分享文件转存到自己网盘；返回转存后的文件信息（fid/size）。"""
    body = {
        "fid_list": [hit["fid"]],
        "fid_token_list": [hit["fid_token"]],
        "to_pdir_fid_id": to_folder_fid,
        "pwd_id": hit["share_id"],
        "stoken": hit["stoken"],
        "pdir_fid": "0",
        "scene": "link",
    }
    resp = drive_api("POST", "/share/sharepage/save", cookie, body=body)
    if resp.get("code") != 0:
        code = str(resp.get("code"))
        msg = resp.get("message", "")
        if code.startswith("31001"):
            raise ClientError("save_need_login", "夸克要求登录（Cookie 失效），请更新登录 Cookie 后重试")
        raise ClientError("save_rejected", f"转存被拒绝 code={code}: {msg}")
    data = resp.get("data") or {}
    task_id = data.get("task_id")
    saved_fids: list[str] = []
    actual_dir_fid = ""
    if task_id:
        for retry in range(30):
            time.sleep(1)
            task = drive_api("GET", "/task", cookie, params={"task_id": task_id, "retry_index": str(retry)})
            tdata = task.get("data") or {}
            status = tdata.get("status")
            save_as = tdata.get("save_as") or {}
            if save_as.get("save_as_top_fids"):
                saved_fids = [str(x) for x in save_as["save_as_top_fids"]]
                actual_dir_fid = str(save_as.get("to_pdir_fid") or "")
            if status == 2:
                break
            if status not in (0, 1):
                raise ClientError("save_task_failed", f"转存任务异常 status={status}: {tdata}")
    # 优先用响应给出的实际保存位置（服务端可能改存默认目录或加重名后缀）
    if not saved_fids:
        raise ClientError("save_verify_failed", "转存响应未返回保存文件 fid")
    listing = drive_api("GET", "/file/sort", cookie, params={"pdir_fid": actual_dir_fid or to_folder_fid, "_page": "1", "_size": "100", "_sort": "updated_at:desc"})
    for item in (listing.get("data") or {}).get("list") or []:
        if str(item.get("fid")) in saved_fids and not item.get("dir"):
            return {
                "fid": str(item.get("fid")),
                "size": int(item.get("size") or 0),
                "dir_fid": str(item.get("dir_fid") or actual_dir_fid or to_folder_fid),
                "file_name": str(item.get("file_name")),
                "cloud_dir_fid": actual_dir_fid or to_folder_fid,
            }
    raise ClientError("save_verify_failed", "转存完成但未在保存目录中找到文件")


def delete_drive_file(cookie: str, fid: str, pdir_fid: str) -> None:
    try:
        drive_api("POST", "/file/delete", cookie, body={"action": "delete", "filelist": [fid], "exclude_fids": [], "pdir_fid": pdir_fid})
    except Exception as error:
        log(f"清理网盘副本失败（忽略）: {error}")


# ── 客户端任务注入与监控 ──────────────────────────────────────────────────

JS_CREATE = """(function(){
  try {
    const d = window.store && window.store.dispatch;
    if (!d || !d.downloadTask || !d.downloadTask.createNormalTasks) return JSON.stringify({ok:false, error:"store.downloadTask 不可用"});
    d.downloadTask.createNormalTasks({savePath: %(save)s, infos: %(infos)s, source: "ComfyUI_FindModels", extraParams: {}});
    return JSON.stringify({ok:true});
  } catch(e) { return JSON.stringify({ok:false, error:String(e && e.message || e)}); }
})()"""

JS_STATE = """(function(){
  try {
    const s = window.store.getState().downloadTask;
    // 实测字段：size=总大小；progress=百分比(0-100)；finishSize 只在完成后才写；
    // instSpeed/displaySpeed 是实时速度（B/s）。downloadSize/downloadedSize 在本版本不存在。
    const percentToBytes = (t) => {
      const progress = Number(t.progress), size = Number(t.size);
      if (Number.isFinite(progress) && Number.isFinite(size) && size > 0) {
        return Math.round(size * Math.max(0, Math.min(100, progress)) / 100);
      }
      return 0;
    };
    const num = (v) => { const n = Number(v); return Number.isFinite(n) ? n : 0; };
    const dump = (list) => (list || []).slice(0, 40).map(t => ({
      id: t.id, fid: t.fid, name: (t.name || t.file_name || "") + "", status: t.status,
      speed: num(t.instSpeed ?? t.displaySpeed ?? t.speed),
      downloaded: num(
        t.downloadSize !== undefined ? t.downloadSize
        : t.downloadedSize !== undefined ? t.downloadedSize
        : (t.finishSize || 0) || percentToBytes(t)
      ),
      total: (t.totalSize !== undefined ? num(t.totalSize) : (t.size !== undefined ? num(t.size) : null)),
      progress: t.progress, err: (t.errorMsg || t.err_msg || t.error || (t.lastErrorMsg ?? "")) + ""
    }));
    return JSON.stringify({
      running: s.runningTasksCount, working: s.workingTasksCount,
      speed: s.totalDisplaySpeed ?? s.totalSpeed,
      transport: dump(s.transportTasks), completeCount: (s.completeTasks || []).length,
      complete: dump(s.completeTasks)
    });
  } catch(e) { return JSON.stringify({error: String(e && e.message || e)}); }
})()"""

JS_CANCEL_BY_FID = """(function(fid){
  try {
    const s = window.store.getState().downloadTask;
    const list = s.transportTasks || [];
    const task = list.find(t => t.fid === fid);
    if (!task || !task.id) return JSON.stringify({ok:false, error:"task not found"});
    const d = window.store.dispatch.downloadTask;
    if (d.removeOne) { d.removeOne(task.id); return JSON.stringify({ok:true, removed: task.id}); }
    if (d.pauseOne) { d.pauseOne(task.id); return JSON.stringify({ok:true, paused: task.id}); }
    return JSON.stringify({ok:false, error:"no removeOne"});
  } catch(e) { return JSON.stringify({ok:false, error:String(e && e.message || e)}); }
})('%(fid)s')"""


def create_client_task(cdp_port: int, save_path: str, info: dict, local_name: str | None = None) -> None:
    """注入客户端下载任务。local_name 可指定本地落盘名（默认用网盘文件名）。"""
    infos = [{
        "fid": info["fid"], "file_name": local_name or info["file_name"], "dir_fid": info["dir_fid"],
        "size": info["size"], "thumbnail": "", "file": True,
    }]
    expr = JS_CREATE % {"save": json.dumps(save_path), "infos": json.dumps(infos)}
    raw = cdp_eval(cdp_port, expr, timeout=20)
    result = json.loads(raw)
    if not result.get("ok"):
        raise ClientError("task_create_failed", f"客户端创建下载任务失败: {result.get('error')}")


def client_state(cdp_port: int) -> dict:
    try:
        return json.loads(cdp_eval(cdp_port, JS_STATE, timeout=15))
    except ClientError:
        raise
    except Exception as error:
        return {"error": str(error)}


def cancel_client_task(cdp_port: int, fid: str) -> None:
    try:
        cdp_eval(cdp_port, JS_CANCEL_BY_FID % {"fid": fid}, timeout=15)
    except Exception as error:
        log(f"取消客户端任务异常（忽略）: {error}")


def wait_for_download(cdp_port: int, info: dict, target: Path, save_path: str, timeout: float, poll: float = 3.0, on_progress=None, cancel_check=None) -> dict:
    """轮询客户端任务状态 + 本地文件增长，直到完成/失败/超时/被取消。

    cancel_check：返回 True 时停止客户端任务并以 ClientError("cancelled") 结束。

    客户端落盘形态：<save_path>/<file_name>.qkdownloading（传输中）→ 完成后改名为正式文件。
    """
    fid = info["fid"]
    expected = _num(info.get("size"))
    started = time.time()
    last_report = 0.0
    # save_path 由调用方以字符串传入（注入客户端任务时也必须用字符串），
    # 这里先转成 Path，否则下面 .glob() 会抛 AttributeError 直接中断整次下载。
    save_dir = Path(save_path)

    def temp_files() -> list[Path]:
        try:
            # 客户端临时文件名形如 <name>.qkdownloading，前缀可能被改写，这里按目标名包含匹配
            return [path for path in save_dir.glob("*.qkdownloading") if target.stem in path.name]
        except OSError:
            return []
    while True:
        state = client_state(cdp_port)
        local_size = target.stat().st_size if target.exists() else 0
        temps = temp_files()
        temp_size = sum((t.stat().st_size for t in temps if t.exists()), start=0)
        tasks = state.get("transport") or []
        mine = [t for t in tasks if t.get("fid") == fid]
        entry = mine[0] if mine else None
        status = (entry or {}).get("status")
        speed = _num((entry or {}).get("speed")) or _num(state.get("speed"))
        progress_downloaded = _num((entry or {}).get("downloaded")) or temp_size
        done_local = expected and local_size >= expected
        completed_task = any(t.get("fid") == fid for t in (state.get("complete") or []))
        elapsed = time.time() - started
        # 上报频率 1.5 秒：前端 750ms 轮询一次，太快没意义、太慢看不到实时速度
        if on_progress and (time.time() - last_report > 1.5 or done_local or completed_task):
            last_report = time.time()
            on_progress({
                "downloaded": max(local_size, progress_downloaded),
                "total": expected, "speed": speed, "elapsed": round(elapsed, 1),
                "client_status": status or ("done" if completed_task else "?"),
            })
        if done_local or completed_task:
            if not done_local and completed_task and not mine:
                # 客户端报完成但正式文件还没就位 → 短暂等待改名
                for _ in range(10):
                    time.sleep(1)
                    if target.exists() and target.stat().st_size >= (expected or 1):
                        done_local = True
                        break
            if not done_local and not temps:
                if expected and local_size and local_size < expected:
                    raise ClientError("size_mismatch", f"客户端报告完成但本地文件不完整: {local_size}/{expected}")
            if done_local or (target.exists() and expected and target.stat().st_size >= expected):
                return {"elapsed": round(elapsed, 1), "speed": speed}
        if mine and entry.get("err"):
            raise ClientError("client_task_failed", f"客户端任务失败: {entry.get('err')}")
        if cancel_check is not None and cancel_check():
            cancel_client_task(cdp_port, fid)
            raise ClientError("cancelled", "下载已被用户取消，已停止客户端任务")
        if elapsed > timeout:
            cancel_client_task(cdp_port, fid)
            raise ClientError("download_timeout", f"下载超时（{int(timeout)} 秒），最后速度 {speed} B/s，已停止客户端任务")
        time.sleep(poll)


# ── 主流程 ────────────────────────────────────────────────────────────────

def find_share_hit(cookie: str, libraries: list[dict], filename: str, max_depth: int = 4) -> dict | None:
    """库1 优先、库2 兜底，递归遍历分享目录寻找精确同名文件。"""
    for library in libraries:
        share_id = str(library.get("share_id") or "").strip()
        if not share_id:
            continue
        try:
            token = share_token(cookie, share_id)
            stoken = token.get("stoken") or ""
            queue: list[tuple[str, int]] = [("0", 0)]
            while queue:
                pdir_fid, depth = queue.pop(0)
                try:
                    items = share_file_list(cookie, share_id, stoken, pdir_fid=pdir_fid)
                except ClientError as error:
                    log(f"[{library.get('name')}] 目录 {pdir_fid[:12]}… 读取失败: {error.message}")
                    continue
                for item in items:
                    if item.get("dir"):
                        if depth < max_depth:
                            queue.append((str(item.get("fid")), depth + 1))
                        continue
                    if str(item.get("file_name", "")).strip().lower() == filename.lower():
                        fid_token = str(item.get("share_fid_token") or item.get("fid_token") or "")
                        if not fid_token:
                            log(f"[{library.get('name')}] 命中但缺少 share_fid_token，跳过")
                            continue
                        return {
                            "file_name": item["file_name"],
                            "fid": str(item.get("fid")),
                            "fid_token": fid_token,
                            "size": int(item.get("size") or 0),
                            "share_id": share_id,
                            "stoken": stoken,
                            "provider": library.get("name"),
                            "url": library.get("url"),
                        }
        except ClientError as error:
            log(f"[{library.get('name')}] 查库失败: {error.message}")
            continue
    return None


def verify_file(target: Path, expected_size: int) -> tuple[bool, str]:
    try:
        actual = target.stat().st_size
    except OSError as error:
        return False, f"文件不可读: {error}"
    if expected_size and actual != expected_size:
        return False, f"大小不一致: 本地 {actual} / 网盘 {expected_size}"
    with target.open("rb") as fh:
        head = fh.read(8)
    if head[:4] == b"\x00\x00\x00\x00":
        return False, "文件头全零（空文件）"
    if target.suffix.lower() == ".gguf" and head[:4] != b"GGUF":
        return False, "GGUF 魔数校验失败"
    if target.suffix.lower() == ".safetensors":
        # safetensors 开头是 8 字节小端整数（JSON 头长度），不是 "{"
        if len(head) < 8:
            return False, "safetensors 文件头不足 8 字节"
        header = int.from_bytes(head, "little")
        if not 0 < header < 100_000_000 or header + 8 > actual:
            return False, f"safetensors 头长度非法（{header}），不是有效模型文件"
    return True, "OK"


def download_via_client(
    filename: str,
    save_dir: str,
    expected_size: int | None = None,
    progress_cb=None,
    hit: dict | None = None,
    drive_folder: str = "ComfyUI模型转存",
    cdp_port: int = CDP_PORT_DEFAULT,
    timeout: float = 7200,
    delete_cloud: bool = False,
    cancel_check=None,
    cookie: str | None = None,
) -> dict:
    """程序化入口：夸克客户端完成单个模型的下载（查库→转存→客户端任务→校验）。

    hit：模型库索引解析并刷新过 token 的文件信息；传入后不再逐层查库（省 1~2 分钟）。
    cancel_check：返回 True 时停止客户端下载任务并以 ClientError("cancelled") 结束。
    cookie：调用方（插件）按访问者隔离取到的登录态；不传则回退读本机单用户文件。
    返回 {"status", "path", "size", "provider"}；失败抛 ClientError（code/message 可定位）。
    """
    filename = os.path.basename(str(filename or "").strip())
    if not filename:
        raise ClientError("bad_name", "模型文件名为空")
    save_path = Path(save_dir)
    save_path.mkdir(parents=True, exist_ok=True)
    target = save_path / filename

    if target.exists():
        # 目标位置已有同名文件：只有校验通过才能报“已存在”。
        # 否则（残缺 / 伪文件 / 上一个任务的半成品）必须如实报错让用户处理，
        # 不能把坏文件当成“下载完成”返回给上层。
        ready, detail = verify_file(target, expected_size or 0)
        if not ready:
            raise ClientError(
                "existing_incomplete",
                f"目标位置已有同名文件但不可用（{detail}）：{target}；请删除或改名后重试",
            )
        return {"status": "exists", "path": str(target), "size": target.stat().st_size,
                "message": f"文件已存在且校验通过，未重复下载: {target}", "provider": "夸克客户端"}

    cookie = str(cookie or "").strip() or load_cookie()
    if not cookie:
        raise ClientError("no_cookie", "当前访问者尚未配置夸克登录 Cookie，无法访问模型库")

    client = ensure_client(cdp_port)
    log(f"[1/5] 客户端就绪: {client}")

    if hit is None:
        hit = find_share_hit(cookie, load_libraries(), filename)
    if not hit:
        raise ClientError("not_found", "夸克模型库 1/2 中均未找到文件名完全一致的模型")
    if expected_size and hit["size"] and expected_size != hit["size"]:
        raise ClientError("size_mismatch", f"模型库文件大小与预期不一致：模型库 {hit['size']} 字节 / 预期 {expected_size} 字节，已停止下载")
    for key in ("share_id", "fid", "fid_token", "stoken"):
        if not hit.get(key):
            raise ClientError("bad_hit", f"模型库文件信息缺少 {key}，无法转存下载")
    log(f"[2/5] {hit.get('provider') or '夸克模型库'} 命中: {hit['file_name']} ({hit['size']} B)")

    folder_fid = ensure_drive_folder(cookie, drive_folder)
    saved = save_share_file(cookie, hit, folder_fid)
    log(f"[3/5] 已转存: fid={saved['fid']} ({saved['size']} B)")

    create_client_task(cdp_port, str(save_path), saved, local_name=filename)
    log(f"[4/5] 已注入客户端下载任务 → {save_path}")

    def report(p):
        if progress_cb:
            try:
                progress_cb(p)
            except Exception:
                pass
        log(f"      进度 {p['downloaded']}/{p['total']} ({p['downloaded']*100//max(1, p['total'])}%) 速度 {p['speed']/1048576:.1f} MiB/s")

    try:
        timing = wait_for_download(
            cdp_port, saved, target, str(save_path), timeout, on_progress=report, cancel_check=cancel_check
        )
        ok, detail = verify_file(target, expected_size or saved["size"])
    except ClientError:
        if cancel_check is not None and cancel_check():
            cancel_client_task(cdp_port, saved["fid"])
        raise
    log(f"[4/5] 下载完成: 用时 {timing['elapsed']}s")
    if not ok:
        raise ClientError("verify_failed", f"{detail}（文件保留在 {target}，请人工检查）")
    log(f"[5/5] 校验通过: {detail}")

    if delete_cloud:
        delete_drive_file(cookie, saved["fid"], saved.get("cloud_dir_fid") or saved["dir_fid"])

    return {"status": "completed", "path": str(target), "size": saved["size"],
            "provider": "夸克客户端", "elapsed": timing["elapsed"]}


def run_pipeline(args: argparse.Namespace, progress_cb=None) -> dict:
    result: dict = {"status": None, "steps": {}, "errors": []}
    filename = args.name
    save_dir = Path(args.save_dir) if args.save_dir else Path(args.root) / args.category
    save_dir.mkdir(parents=True, exist_ok=True)
    target = save_dir / filename
    result["target"] = str(target)

    if target.exists():
        result["status"] = "exists"
        result["message"] = f"文件已存在，未覆盖: {target}"
        return result

    cookie = load_cookie()
    if not cookie:
        raise ClientError("no_cookie", "未找到夸克登录 Cookie（quark_auth/ 加密存储），无法访问模型库")

    # 1. 客户端预检/启动
    client = ensure_client(args.cdp_port)
    result["steps"]["client"] = client
    log(f"[1/5] 客户端就绪: {client}")

    # 2. 查库
    hit = find_share_hit(cookie, load_libraries(), filename)
    if not hit:
        result["status"] = "not_found"
        result["message"] = "夸克模型库 1/2 中均未找到文件名完全一致的模型"
        return result
    result["steps"]["hit"] = {k: hit[k] for k in ("provider", "size", "share_id")}
    log(f"[2/5] {hit['provider']} 命中: {hit['file_name']} ({hit['size']} B)")

    if args.dry_run:
        result["status"] = "dry_run_ok"
        result["message"] = "预检通过（客户端可用 + 模型库命中），未实际下载"
        return result

    # 3. 转存
    folder_fid = ensure_drive_folder(cookie, args.drive_folder)
    saved = save_share_file(cookie, hit, folder_fid)
    result["steps"]["saved"] = {k: saved[k] for k in ("fid", "size")}
    log(f"[3/5] 已转存到网盘「{args.drive_folder}」: fid={saved['fid']} ({saved['size']} B)")

    # 4. 客户端下载（本地名用期望模型名，忽略云端重名后缀）
    create_client_task(args.cdp_port, str(save_dir), saved, local_name=filename)
    log(f"[4/5] 已注入客户端下载任务 → {save_dir}")

    def report(p):
        if progress_cb:
            try:
                progress_cb(p)
            except Exception:
                pass
        log(f"      进度 {p['downloaded']}/{p['total']} ({p['downloaded']*100//max(1,p['total'])}%) 速度 {p['speed']/1048576:.1f} MiB/s")

    try:
        timing = wait_for_download(args.cdp_port, saved, target, str(save_dir), args.timeout, on_progress=report)
    except ClientError:
        raise
    result["steps"]["download"] = timing
    log(f"[4/5] 下载完成: 用时 {timing['elapsed']}s")

    # 5. 校验
    ok, detail = verify_file(target, saved["size"])
    result["steps"]["verify"] = detail
    if not ok:
        raise ClientError("verify_failed", f"校验失败: {detail}")
    log(f"[5/5] 校验通过: {detail}")

    if args.delete_cloud:
        delete_drive_file(cookie, saved["fid"], saved.get("cloud_dir_fid") or saved["dir_fid"])

    result["status"] = "completed"
    result["message"] = f"夸克客户端下载完成: {target} ({saved['size']} B)"
    result["path"] = str(target)
    result["size"] = saved["size"]
    return result


def load_libraries() -> list[dict]:
    """读取插件配置的模型库列表（库1/库2）。"""
    candidates = [
        {"name": "夸克模型库 1", "share_id": "fb913d649b18", "url": "https://pan.quark.cn/s/fb913d649b18"},
        {"name": "夸克模型库 2", "share_id": "4680ac866516", "url": "https://pan.quark.cn/s/4680ac866516"},
    ]
    # 插件进程内调用时由 find_models 注入；独立命令行运行用上面的内置配置
    if LIBRARIES_OVERRIDE:
        candidates = [
            {"name": lib.get("name"), "share_id": lib.get("share_id"), "url": lib.get("url")}
            for lib in LIBRARIES_OVERRIDE
        ]
    return candidates


def main() -> None:
    ap = argparse.ArgumentParser(description="夸克客户端下载引擎")
    ap.add_argument("--names", required=True, help="模型文件名|分类  例如 \"Qwen3.8-27B-UD-Q3_K_XL.gguf|LLM\"")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--save-dir", default=None, help="覆盖落盘目录")
    ap.add_argument("--drive-folder", default="ComfyUI模型转存")
    ap.add_argument("--cdp-port", type=int, default=CDP_PORT_DEFAULT)
    ap.add_argument("--timeout", type=float, default=7200)
    ap.add_argument("--delete-cloud", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restart-client", action="store_true", help="先请夸克客户端自行退出并带调试端口重启（不强杀）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    name_raw, _, category_raw = args.names.partition("|")
    name = os.path.basename(name_raw.strip())
    args.name = name
    args.category = category_raw.strip() or "unknown"

    code = EXIT_OK
    try:
        if args.restart_client:
            log(f"[0/5] {restart_client_with_cdp(args.cdp_port)['reason']}")
        result = run_pipeline(args)
    except ClientError as error:
        result = {"status": "failed", "code": error.code, "message": error.message}
        code = {
            "client_no_cdp": EXIT_CLIENT, "client_not_login": EXIT_CLIENT,
            "client_restart_required": EXIT_CLIENT, "client_restart_failed": EXIT_CLIENT,
            "client_not_installed": EXIT_CLIENT, "client_start_timeout": EXIT_CLIENT,
            "client_page_missing": EXIT_CLIENT, "client_eval_error": EXIT_CLIENT,
            "no_cookie": EXIT_CLIENT,
            "save_need_login": EXIT_SAVE, "save_rejected": EXIT_SAVE,
            "save_task_failed": EXIT_SAVE, "save_verify_failed": EXIT_SAVE, "mkdir_failed": EXIT_SAVE,
            "task_create_failed": EXIT_DOWNLOAD, "client_task_failed": EXIT_DOWNLOAD,
            "download_timeout": EXIT_DOWNLOAD, "size_mismatch": EXIT_VERIFY,
            "verify_failed": EXIT_VERIFY,
        }.get(error.code, EXIT_DOWNLOAD)
    except Exception as error:  # noqa: BLE001
        result = {"status": "failed", "code": "unexpected", "message": f"{type(error).__name__}: {error}"}
        code = EXIT_DOWNLOAD
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.exit(code)


if __name__ == "__main__":
    main()
